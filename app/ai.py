"""Sterling Trade Bot — "Ask this filing" AI Q&A.

Answers questions about ONE Form 4 filing, grounded strictly in that
filing's parsed content. Provider is env-gated, first match wins:

1. OpenRouter — ``OPENROUTER_API_KEY`` (model: ``OPENROUTER_MODEL``,
   default a free-tier model)
2. Google Gemini — ``GEMINI_API_KEY`` (model: ``GEMINI_MODEL``)

With neither key configured the feature is honestly OFF: the endpoint
reports ``configured: false`` and the UI says so — no answer is ever
fabricated locally.
"""
from __future__ import annotations

import os

import httpx

OPENROUTER_KEY = os.environ.get("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "openai/gpt-oss-120b:free")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
# Tried in order when the configured model 404s (retired/renamed by Google)
# or is capacity-limited. Google's own 404 body (2026-12-10) directs new
# keys to gemini-3.8-flash; 2.x names are retired for new users.
GEMINI_FALLBACK_MODELS = [
    # Alias first: it fails fast (503) under load, while the pinned model
    # queues. 3.7 is the previous Flash generation.
    "gemini-flash-latest",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
]
_gemini_working_model: str | None = None

SYSTEM = (
    "You answer questions about a single SEC Form 4 insider-trading filing. "
    "Use ONLY the filing data provided below — never outside knowledge about "
    "the company, the person, or the stock. Cite the exact figures from the "
    "filing in your answer (shares, prices, values, dates, codes). If the "
    "filing does not contain the answer, say plainly that it is not in this "
    "filing. Keep answers short and factual. Never give financial advice or "
    "comment on whether a trade is a good or bad signal."
)


def provider() -> dict | None:
    if OPENROUTER_KEY:
        return {"name": "openrouter", "model": OPENROUTER_MODEL}
    if GEMINI_KEY:
        return {"name": "gemini", "model": GEMINI_MODEL}
    return None


def filing_context(parsed: dict) -> str:
    lines = [
        f"Issuer: {parsed.get('issuer_name')} ({parsed.get('issuer_ticker')}), CIK {parsed.get('issuer_cik')}",
        f"Insider: {parsed.get('insider_name')} — {parsed.get('insider_role')}",
        f"Form {parsed.get('form')}, period of report {parsed.get('period_of_report')}, filed {parsed.get('filed_date')}",
        f"Accession: {parsed.get('accession')}",
        "",
        "Transactions (date | security | code | meaning | acquired/disposed | shares | price/share | total value | shares owned after | table):",
    ]
    for t in parsed.get("transactions", []):
        lines.append(
            " | ".join(
                str(x) for x in [
                    t.get("txn_date"), t.get("security_title"), t.get("code"),
                    t.get("code_label"), t.get("acquired_disposed"),
                    t.get("shares"), t.get("price"), t.get("value"),
                    t.get("owned_after"), t.get("table"),
                ]
            )
        )
    fns = parsed.get("footnotes") or {}
    if fns:
        lines.append("")
        lines.append("Footnotes as reported:")
        for k, v in fns.items():
            lines.append(f"{k}: {v}")
    return "\n".join(lines)


async def ask(parsed: dict, question: str) -> dict:
    prov = provider()
    if prov is None:
        return {"configured": False}
    prompt = filing_context(parsed) + "\n\nQuestion: " + question
    if prov["name"] == "openrouter":
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
            resp = await client.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {OPENROUTER_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": prov["model"],
                    "messages": [
                        {"role": "system", "content": SYSTEM},
                        {"role": "user", "content": prompt},
                    ],
                },
            )
        if resp.status_code != 200:
            raise RuntimeError(
                f"OpenRouter returned HTTP {resp.status_code} for model {prov['model']}"
            )
        answer = resp.json()["choices"][0]["message"]["content"]
    else:
        # Google retires/renames Flash models regularly and a retired name
        # 404s for newer keys, so walk a fallback chain on 404 and cache
        # whichever model answers. GEMINI_MODEL (if set) is tried first.
        if os.environ.get("GEMINI_MODEL"):
            candidates = [prov["model"]] + [
                m for m in GEMINI_FALLBACK_MODELS if m != prov["model"]
            ]
        else:
            candidates = list(GEMINI_FALLBACK_MODELS)
        if _gemini_working_model in candidates:
            candidates.remove(_gemini_working_model)
            candidates.insert(0, _gemini_working_model)
        attempts: list[str] = []
        async with httpx.AsyncClient(timeout=httpx.Timeout(100.0)) as client:
            for model in candidates:
                try:
                    resp = await client.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        headers={"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"},
                        json={
                            "systemInstruction": {"parts": [{"text": SYSTEM}]},
                            "contents": [{"parts": [{"text": prompt}]}],
                            # Filing Q&A needs speed, not deep reasoning:
                            # low thinking avoids free-tier timeouts.
                            "generationConfig": {
                                "temperature": 0.2,
                                "maxOutputTokens": 1024,
                                "thinkingConfig": {"thinkingLevel": "low"},
                            },
                        },
                    )
                except httpx.TransportError as exc:
                    # Timeouts carry an empty message; name the type so the
                    # failure is diagnosable, then try the next model.
                    attempts.append(f"{model}: {type(exc).__name__}")
                    continue
                if resp.status_code == 200:
                    parts = resp.json()["candidates"][0]["content"]["parts"]
                    answer = "".join(p.get("text", "") for p in parts)
                    globals()["_gemini_working_model"] = model
                    return {
                        "configured": True,
                        "provider": prov["name"],
                        "model": model,
                        "answer": (answer or "").strip(),
                    }
                attempts.append(
                    f"{model}: HTTP {resp.status_code} {resp.text[:160]}"
                )
                # 404 = retired name; 429/500/503 = capacity — either way
                # the next model in the chain may answer. Auth/config
                # errors (400/401/403) would fail identically, so stop.
                if resp.status_code not in (404, 429, 500, 503):
                    break
        raise RuntimeError("Gemini chain exhausted — " + " | ".join(attempts))
    return {
        "configured": True,
        "provider": prov["name"],
        "model": prov["model"],
        "answer": (answer or "").strip(),
    }

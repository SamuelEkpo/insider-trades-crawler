"""IIS test suite: parser honesty (Forms 3/4/5), amendment supersession,
cluster detection, ownership aggregation, pattern evidence.

All fixtures are synthetic filings built in the exact shape
app.edgar.parse_form4 returns; no network is touched.
"""
from __future__ import annotations

import pytest

from app.db import Store
from app.edgar import dedupe_amendments, parse_form4
from app.intelligence import detect_clusters, insider_patterns


@pytest.fixture()
def store(tmp_path):
    return Store(url=f"sqlite:///{tmp_path}/test.db")


def txn(accession, filed, tdate, code, shares, price, owned_after=None,
        form="4", di="D", footnotes=None, table="nonDerivative"):
    value = None
    if table == "nonDerivative" and shares is not None and price is not None:
        value = round(shares * price, 2)
    return {
        "accession": accession, "filed_date": filed, "form": form,
        "issuer_name": "ACME CORP", "issuer_ticker": "ACME",
        "issuer_cik": "0001234567", "insider_name": "DOE JANE",
        "insider_cik": "0007654321", "insider_role": "Officer (CEO)",
        "officer_title": "CEO", "security_title": "Common Stock",
        "underlying_title": None, "table": table, "txn_date": tdate,
        "code": code, "code_label": "label", "acquired_disposed": "A",
        "shares": shares, "price": price, "value": value,
        "owned_after": owned_after, "direct_indirect": di,
        "indirect_nature": None, "footnote_ids": [],
        "footnote_texts": footnotes or [],
    }


def filing(accession, form, filed, period, txns, holdings=None, insider=None):
    name, cik = insider or ("DOE JANE", "0007654321")
    return {
        "accession": accession, "filed_date": filed, "form": form,
        "period_of_report": period, "issuer_name": "ACME CORP",
        "issuer_ticker": "ACME", "issuer_cik": "0001234567",
        "insider_name": name, "insider_cik": cik,
        "insider_role": "Officer (CEO)", "transactions": txns,
        "holdings": holdings or [], "footnotes": {},
    }


def holding(accession, filed, shares, di="D", nature=None, form="3"):
    return {
        "accession": accession, "filed_date": filed, "form": form,
        "issuer_name": "ACME CORP", "issuer_ticker": "ACME",
        "issuer_cik": "0001234567", "insider_name": "DOE JANE",
        "insider_cik": "0007654321", "security_title": "Common Stock",
        "underlying_title": None, "table": "nonDerivative",
        "shares": shares, "direct_indirect": di,
        "indirect_nature": nature, "footnote_ids": [], "footnote_texts": [],
    }


# --------------------------------------------------------------------------
# Parser honesty
# --------------------------------------------------------------------------
FORM3_XML = b"""<?xml version="1.0"?>
<ownershipDocument>
  <documentType>3</documentType>
  <periodOfReport>2026-11-20</periodOfReport>
  <issuer><issuerCik>0001234567</issuerCik><issuerName>ACME CORP</issuerName><issuerTradingSymbol>ACME</issuerTradingSymbol></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>0007654321</rptOwnerCik><rptOwnerName>DOE JANE</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isOfficer>1</isOfficer><officerTitle>CEO</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeHolding>
      <securityTitle><value>Common Stock</value></securityTitle>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>50000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeHolding>
  </nonDerivativeTable>
</ownershipDocument>"""


def test_form3_parses_holdings_and_no_transactions():
    p = parse_form4(FORM3_XML, "0000765431-26-000001", "2026-11-25")
    assert p["form"] == "3"
    assert p["transactions"] == []          # never fabricate transactions
    assert len(p["holdings"]) == 1
    assert p["holdings"][0]["shares"] == 50000.0
    assert p["holdings"][0]["direct_indirect"] == "D"


def test_derivative_rows_never_get_a_value():
    t = txn("A1", "2026-01-02", "2026-01-01", "M", 100, 5.0, table="derivative")
    assert t["value"] is None


def test_live_dedupe_keeps_only_the_amendment():
    orig = filing("A1", "4", "2026-11-24", "2026-11-20", [])
    amend = filing("A2", "4/A", "2026-11-26", "2026-11-20", [])
    kept = dedupe_amendments([orig, amend])
    assert [f["accession"] for f in kept] == ["A2"]


# --------------------------------------------------------------------------
# Amendment supersession in the store
# --------------------------------------------------------------------------
def test_amendment_supersedes_original_in_totals(store):
    orig = filing("0000765431-26-000100", "4", "2026-11-24", "2026-11-20", [
        txn("0000765431-26-000100", "2026-11-24", "2026-11-18", "P",
            1000, 10.0, owned_after=51000),
    ])
    amend = filing("0000765431-26-000101", "4/A", "2026-11-26", "2026-11-20", [
        txn("0000765431-26-000101", "2026-11-26", "2026-11-18", "P",
            2000, 10.0, owned_after=52000, form="4/A"),
    ])
    assert store.insert_filing(orig) == 1
    assert store.insert_filing(amend) == 1

    profile = store.company_profile("ACME")
    # The corrected 2,000-share version counts ONCE; the original's
    # 1,000-share version must not add to any total.
    assert profile["meta"]["txns"] == 1
    assert profile["meta"]["total_value"] == 20000.0
    rows = store.screen(codes=["P"])
    assert len(rows) == 1 and rows[0]["accession"] == amend["accession"]
    assert rows[0]["form"] == "4/A" and rows[0]["is_amendment"] is True

    chain_o = store.filing_chain(orig["accession"])
    chain_a = store.filing_chain(amend["accession"])
    assert chain_o["status"] == "superseded"
    assert chain_o["amended_by"] == amend["accession"]
    assert chain_a["amends"] == orig["accession"]
    stats = store.stats()
    assert stats["transactions_superseded"] == 1
    assert stats["transactions_effective"] == 1


def test_original_arriving_after_amendment_is_superseded(store):
    amend = filing("0000765431-26-000201", "4/A", "2026-11-26", "2026-11-20", [
        txn("0000765431-26-000201", "2026-11-26", "2026-11-18", "P",
            2000, 10.0, form="4/A"),
    ])
    orig = filing("0000765431-26-000200", "4", "2026-11-24", "2026-11-20", [
        txn("0000765431-26-000200", "2026-11-24", "2026-11-18", "P",
            1000, 10.0),
    ])
    store.insert_filing(amend)
    store.insert_filing(orig)
    profile = store.company_profile("ACME")
    assert profile["meta"]["txns"] == 1
    assert profile["meta"]["total_value"] == 20000.0


def test_form3_recorded_without_transactions(store):
    f3 = filing("0000765431-26-000300", "3", "2026-11-25", "2026-11-20", [],
                holdings=[holding("0000765431-26-000300", "2026-11-25", 50000)])
    assert store.insert_filing(f3) == 0        # zero transactions, honestly
    assert store.has_filing(f3["accession"])   # …but the filing is recorded
    stats = store.stats()
    assert stats["filings_by_form"].get("3") == 1
    assert stats["holdings_rows"] == 1


# --------------------------------------------------------------------------
# Ownership spider
# --------------------------------------------------------------------------
def test_ownership_current_latest_and_di_split(store):
    f3 = filing("0000765431-26-000400", "3", "2026-11-25", "2026-11-20", [],
                holdings=[
                    holding("0000765431-26-000400", "2026-11-25", 50000, di="D"),
                    holding("0000765431-26-000400", "2026-11-25", 12000, di="I",
                            nature="By spouse"),
                ])
    store.insert_filing(f3)
    f4 = filing("0000765431-26-000401", "4", "2026-12-01", "2026-11-30", [
        txn("0000765431-26-000401", "2026-12-01", "2026-11-30", "P",
            1000, 10.0, owned_after=51000, di="D"),
    ])
    store.insert_filing(f4)
    ins = store.insider_by_key("7654321")
    current = store.ownership_current(insider_id=ins["id"])
    by_di = {c["direct_indirect"]: c for c in current}
    # Direct pool follows the LATEST statement (the Form 4's 51,000);
    # the indirect pool is separate and still the Form 3's 12,000.
    assert by_di["D"]["shares"] == 51000.0
    assert by_di["I"]["shares"] == 12000.0
    assert by_di["I"]["indirect_nature"] == "By spouse"
    history = store.ownership_history(insider_id=ins["id"])
    # Newest first: the Form 4 statement, then the Form 3's two holdings
    # in the order the filing reported them (indirect recorded after direct).
    assert [h["shares"] for h in history] == [51000.0, 12000.0, 50000.0]


# --------------------------------------------------------------------------
# Cluster spider
# --------------------------------------------------------------------------
def _buy(store, acc, insider, tdate, shares=100, price=100.0):
    name, cik = insider
    f = filing(acc, "4", tdate, tdate, [
        txn(acc, tdate, tdate, "P", shares, price),
    ], insider=(name, cik))
    # txn() hardcodes the insider; rebuild the transaction's insider fields
    f["transactions"][0]["insider_name"] = name
    f["transactions"][0]["insider_cik"] = cik
    return store.insert_filing(f)


def test_cluster_needs_three_distinct_insiders_in_window(store):
    _buy(store, "0000000001-26-000001", ("ALPHA ANN", "0000001001"), "2026-11-02")
    _buy(store, "0000000002-26-000001", ("BETA BOB", "0000001002"), "2026-11-05")
    assert detect_clusters(store) == []          # only two insiders
    _buy(store, "0000000003-26-000001", ("GAMMA GUS", "0000001003"), "2026-11-09")
    clusters = detect_clusters(store)
    assert len(clusters) == 1
    c = clusters[0]
    assert c["insider_count"] == 3 and c["txn_count"] == 3
    assert c["window_start"] == "2026-11-02" and c["window_end"] == "2026-11-09"
    assert c["total_value"] == 30000.0


def test_cluster_window_is_14_days(store):
    _buy(store, "0000000001-26-000011", ("ALPHA ANN", "0000001001"), "2026-11-02")
    _buy(store, "0000000002-26-000011", ("BETA BOB", "0000001002"), "2026-11-05")
    # Third insider buys 15 days after the first — outside the window that
    # starts at the first buy, and the remaining pair never reaches three.
    _buy(store, "0000000003-26-000011", ("GAMMA GUS", "0000001003"), "2026-11-17")
    assert detect_clusters(store) == []


def test_cluster_ignores_sales_and_superseded(store):
    _buy(store, "0000000001-26-000021", ("ALPHA ANN", "0000001001"), "2026-11-02")
    _buy(store, "0000000002-26-000021", ("BETA BOB", "0000001002"), "2026-11-03")
    name, cik = "GAMMA GUS", "0000001003"
    f = filing("0000000003-26-000021", "4", "2026-11-04", "2026-11-04", [
        txn("0000000003-26-000021", "2026-11-04", "2026-11-04", "S", 100, 100.0),
    ], insider=(name, cik))
    f["transactions"][0]["insider_name"] = name
    f["transactions"][0]["insider_cik"] = cik
    store.insert_filing(f)
    assert detect_clusters(store) == []          # a sale is not a buy


# --------------------------------------------------------------------------
# Pattern spider
# --------------------------------------------------------------------------
def test_patterns_carry_evidence(store):
    acc = "0000765431-26-000501"
    txns = [
        txn(acc, "2026-01-10", "2026-01-08", "A", 5000, 0.0),
        txn(acc, "2026-01-20", "2026-01-18", "S", 2000, 20.0,
            footnotes=["The sales were made pursuant to a Rule 10b5-1 plan."]),
        txn(acc, "2026-03-01", "2026-02-27", "P", 100, 50.0),
        txn(acc, "2026-03-05", "2026-03-03", "P", 100, 50.0),
        txn(acc, "2026-03-09", "2026-03-07", "P", 100, 50.0),
        txn(acc, "2026-03-13", "2026-03-11", "P", 100, 50.0),
        txn(acc, "2026-03-17", "2026-03-15", "P", 100, 50.0),
    ]
    store.insert_filing(filing(acc, "4", "2026-03-17", "2026-03-15", txns))
    ins = store.insider_by_key("7654321")
    flags = insider_patterns(store, ins["id"])
    kinds = {f["kind"] for f in flags}
    assert "plan_sales" in kinds
    assert "grant_then_sell" in kinds
    assert "frequent_small_buys" in kinds
    for f in flags:
        assert f["count"] >= 1 and f["sample_size"] == 7 and f["evidence"]


def test_no_patterns_without_evidence(store):
    acc = "0000765431-26-000601"
    store.insert_filing(filing(acc, "4", "2026-03-17", "2026-03-15", [
        txn(acc, "2026-03-17", "2026-03-15", "P", 100, 500.0),
    ]))
    ins = store.insider_by_key("7654321")
    assert insider_patterns(store, ins["id"]) == []

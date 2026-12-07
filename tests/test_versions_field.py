"""The structured `versions` field of search_docs (detect_versions): the real watchlist policies v1/v2 of
data/corpus/synthetic/ -> the version in force on the session date and the rule changes, without a verdict about
any company. No network, no index: the hits are built from agent.synthetic.load_synthetic."""
import json

import pytest
from pydantic import ValidationError

from agent.search_tool import (SearchArgs, RuleChange, SearchResult, VersionGroup, VersionRef, detect_versions, label_hits,
                               parse_rules, rule_changes)
from agent.tools import make_tool
from agent.loop import execute
from agent.session import Session
from agent.synthetic import load_synthetic

HIT_KEYS = ("doc_id", "chunk_id", "ticker", "kind", "period", "title", "section", "url", "text")


def raw(doc_id):
    c = next(c for c in load_synthetic() if c["doc_id"] == doc_id)
    return {**{k: c[k] for k in HIT_KEYS}, "section": c["section"] or "", "truncated": False}


def labelled(doc_id, label):
    return {"label": label, **raw(doc_id)}


V1, V2 = "POLICY_watchlist_v1", "POLICY_watchlist_v2"


def check(r):
    return SearchResult.model_validate(r).model_dump(mode="json")


def test_real_policies_on_today():
    [g] = detect_versions([labelled(V2, "S7"), labelled(V1, "S8")], "2026-11-22")
    assert g.in_force == VersionRef(label="S7", doc_id=V2, title="Watchlist policy, version 2", effective="2026-06-01")
    assert [v.doc_id for v in g.superseded] == [V1] and g.not_yet_in_force == []
    assert g.changes_parsed
    # Growth, Scope, Opinions, Evidence, Size, Filings first differ only in rule numbers or references: no change
    assert g.changes == [RuleChange(rule="Gross margin", change="threshold", old="65%", new="72%"),
                         RuleChange(rule="Profit", change="added",
                                    new="Net income for the latest full fiscal year is positive.")]
    dumped = g.model_dump(mode="json")
    assert "71.1" not in str(dumped) and "NVDA" not in str(dumped)       # no company numbers, no verdict


def test_before_v2_is_effective():
    [g] = detect_versions([labelled(V2, "S1"), labelled(V1, "S2")], "2026-05-31")
    assert g.in_force.label == "S2" and g.superseded == [] and [v.label for v in g.not_yet_in_force] == ["S1"]
    assert [c.change for c in g.changes] == ["threshold", "added"]       # still older -> newer


def test_none_in_force_yet():
    [g] = detect_versions([labelled(V2, "S1"), labelled(V1, "S2")], "2024-01-01")
    assert g.in_force is None and len(g.not_yet_in_force) == 2 and g.changes_parsed


def test_single_version_other_kinds_and_plain_ids_are_ignored():
    assert detect_versions([labelled(V2, "S1")], "2026-11-22") is None
    assert detect_versions([labelled(V2, "S1"), {**labelled(V1, "S2"), "kind": "annual"}], "2026-11-22") is None
    plain = {**labelled(V1, "S2"), "doc_id": "POLICY_watchlist"}
    assert detect_versions([labelled(V2, "S1"), plain], "2026-11-22") is None
    assert detect_versions([], "2026-11-22") is None


def test_one_entry_per_document_first_label_wins():
    [g] = detect_versions([labelled(V2, "S1"), labelled(V2, "S5"), labelled(V1, "S2")], "2026-11-22")
    assert g.in_force.label == "S1" and len(g.superseded) == 1


@pytest.mark.parametrize("change", [{"text": "Version 1. No rules here."}, {"truncated": True}])
def test_unparseable_or_truncated_text(change):
    [g] = detect_versions([labelled(V2, "S1"), {**labelled(V1, "S2"), **change}], "2026-11-22")
    assert g.in_force.label == "S1" and not g.changes_parsed and g.changes == []


def test_rule_changes_text_and_removed():
    old = "## Rules\n\n1. Scope. Banks are out of scope.\n2. Size. At most 10 tickers, see rules 1 and 2."
    new = "## Rules\n\n1. Scope. Banks and insurers are out of scope.\n2. Size. At most 10 tickers, see rules 1 to 3."
    assert rule_changes(old, new) == [RuleChange(rule="Scope", change="text", old="Banks are out of scope.",
                                                 new="Banks and insurers are out of scope.")]
    assert rule_changes(old, "## Rules\n\n1. Scope. Banks are out of scope.") == [
        RuleChange(rule="Size", change="removed", old="At most 10 tickers, see rules 1 and 2.")]
    assert rule_changes("1. Scope. Outside the section.", new) is None


def test_extra_keys_are_rejected():
    ref = {"label": "S1", "doc_id": V2, "title": "t", "effective": "2026-06-01"}
    with pytest.raises(ValidationError):
        VersionRef.model_validate({**ref, "x": 1})
    with pytest.raises(ValidationError):
        RuleChange.model_validate({"rule": "r", "change": "threshold", "verdict": "fails"})
    with pytest.raises(ValidationError):
        RuleChange.model_validate({"rule": "r", "change": "passes"})
    group = {"family": "F", "in_force": ref, "superseded": [], "not_yet_in_force": [], "changes": [],
             "changes_parsed": True}
    VersionGroup.model_validate(group)
    with pytest.raises(ValidationError):
        VersionGroup.model_validate({**group, "applies_to": "NVDA"})
    result = {"query_en": "q", "filters": {}, "hits": [], "note": None, "versions": [group]}
    assert check(result)["versions"][0]["family"] == "F"
    with pytest.raises(ValidationError):
        check({**result, "versions": [{**group, "x": 1}]})


def test_label_hits_puts_versions_and_leaves_the_note():
    session = Session(today="2026-11-22")
    out = label_hits({"query_en": "watchlist policy", "filters": {"kind": "policy"}, "hits": [raw(V2), raw(V1)],
                      "note": None}, session, check)
    assert out["note"] is None
    [g] = out["versions"]
    assert g["in_force"]["label"] == out["hits"][0]["label"] and g["superseded"][0]["doc_id"] == V1
    assert g["changes"][0] == {"rule": "Gross margin", "change": "threshold", "old": "65%", "new": "72%"}
    noted = label_hits({"query_en": "q", "filters": {}, "hits": [raw(V2), raw(V1)], "note": "kept"}, session, check)
    assert noted["note"] == "kept"


def test_versions_precede_hits_in_the_tool_message():
    """The real execute path (output check + label_hits finalize + json.dumps): the model reads `versions` before
    the long `hits` list, whatever the key order of the dict label_hits returns."""
    session = Session(today="2026-11-22")
    fn = lambda a: {"hits": [raw(V2), raw(V1)], "note": None, "filters": {}, "query_en": a.query_en}
    tool = make_tool(SearchArgs, SearchResult, fn, safe=True, side_effect=False,
                     finalize=lambda r, c: label_hits(r, session, c))
    r = execute("search_docs", '{"query_en": "watchlist policy"}', {"search_docs": tool})
    assert r["status"] == "ok"
    msg = r["result"]
    assert msg.index('"versions"') < msg.index('"hits"') < msg.index('"note"')
    assert msg.index('"in_force"') < msg.index('"text"')


# The exact `versions` JSON the model read in the v7 eval (task versions_nvda_policy, session date 2026-11-22,
# hits S6 = v1 and S7 = v2): the review fixes of detect_versions must leave it byte-identical.
SEEN = ('[{"family": "POLICY_watchlist", "in_force": {"label": "S7", "doc_id": "POLICY_watchlist_v2", "title": '
        '"Watchlist policy, version 2", "effective": "2026-06-01"}, "superseded": [{"label": "S6", "doc_id": '
        '"POLICY_watchlist_v1", "title": "Watchlist policy, version 1", "effective": "2025-03-01"}], '
        '"not_yet_in_force": [], "changes": [{"rule": "Gross margin", "change": "threshold", "old": "65%", "new": '
        '"72%"}, {"rule": "Profit", "change": "added", "old": null, "new": "Net income for the latest full fiscal year '
        'is positive."}], "changes_parsed": true}]')


def test_real_data_output_is_what_the_model_saw():
    for hits in ([labelled(V1, "S6"), labelled(V2, "S7")], [labelled(V2, "S7"), labelled(V1, "S6")]):
        groups = detect_versions(hits, "2026-11-22")
        assert json.dumps([g.model_dump(mode="json") for g in groups]) == SEEN


def doc(family, n, period, rules, label=None):
    text = "## Rules\n\n" + "\n".join(f"{i}. {r}" for i, r in enumerate(rules, 1))
    return {"label": label or f"S{n}", "doc_id": f"{family}_v{n}", "chunk_id": f"{family}_v{n}#0", "kind": "policy",
            "period": period, "title": f"v{n}", "text": text, "truncated": False}


R1, R2, R3 = ["Margin. At least 60%."], ["Margin. At least 65%."], ["Margin. At least 70%."]


def test_three_versions_compare_superseded_with_in_force():
    [g] = detect_versions([doc("P", 3, "2027-01-01", R3), doc("P", 1, "2025-01-01", R1),
                           doc("P", 2, "2026-01-01", R2)], "2026-06-01")
    assert (g.in_force.doc_id, [v.doc_id for v in g.superseded], [v.doc_id for v in g.not_yet_in_force]) == \
        ("P_v2", ["P_v1"], ["P_v3"])
    assert g.changes == [RuleChange(rule="Margin", change="threshold", old="60%", new="65%")]


def test_in_force_without_superseded_compares_with_earliest_future():
    [g] = detect_versions([doc("P", 4, "2028-01-01", ["Margin. At least 80%."]), doc("P", 3, "2027-01-01", R3),
                           doc("P", 2, "2026-01-01", R2)], "2026-06-01")
    assert g.in_force.doc_id == "P_v2" and g.superseded == []
    assert [v.doc_id for v in g.not_yet_in_force] == ["P_v3", "P_v4"]
    assert g.changes == [RuleChange(rule="Margin", change="threshold", old="65%", new="70%")]


def test_none_in_force_compares_the_two_earliest_future():
    [g] = detect_versions([doc("P", 3, "2028-01-01", ["Margin. At least 80%."]), doc("P", 2, "2027-01-01", R3),
                           doc("P", 1, "2026-01-01", R2)], "2025-01-01")
    assert g.in_force is None
    assert g.changes == [RuleChange(rule="Margin", change="threshold", old="65%", new="70%")]


def test_same_period_orders_by_version_number_not_text():
    [g] = detect_versions([doc("P", 10, "2026-01-01", R2), doc("P", 9, "2026-01-01", R1)], "2026-06-01")
    assert g.in_force.doc_id == "P_v10" and [v.doc_id for v in g.superseded] == ["P_v9"]
    assert g.changes == [RuleChange(rule="Margin", change="threshold", old="60%", new="65%")]


@pytest.mark.parametrize("period", [None, "", "  "])
def test_hit_without_period_is_ignored(period):
    hits = [doc("P", 1, "2025-01-01", R1), doc("P", 2, "2026-01-01", R2), doc("P", 3, period, R3)]
    [g] = detect_versions(hits, "2027-06-01")
    ids = [g.in_force.doc_id] + [v.doc_id for v in g.superseded + g.not_yet_in_force]
    assert ids == ["P_v2", "P_v1"] and g.changes[0].new == "65%"
    assert detect_versions([doc("P", 1, "2025-01-01", R1), doc("P", 3, period, R3)], "2027-06-01") is None


def test_rule_title_keeps_a_decimal_point():
    rules = parse_rules("## Rules\n\n1. Revenue above $1.5 billion. Revenue is at least $1.5 billion.\n2. Scope.")
    assert rules == {"revenue above $1.5 billion": ("Revenue above $1.5 billion", "Revenue is at least $1.5 billion."),
                     "scope": ("Scope", "")}


def test_long_rule_title_is_capped():
    title = "A" * 300
    [c] = rule_changes("## Rules\n\n1. Scope. Banks.", f"## Rules\n\n1. Scope. Banks.\n2. {title}. New rule.")
    assert c.change == "added" and c.rule == "A" * 80


def test_duplicate_titles_make_the_version_unparseable():
    dup = ["Margin. At least 65%.", "Margin. At least 70%."]
    assert parse_rules("## Rules\n\n1. Margin. At least 65%.\n2. margin. At least 70%.") is None
    [g] = detect_versions([doc("P", 1, "2025-01-01", R1), doc("P", 2, "2026-01-01", dup)], "2026-06-01")
    assert g.in_force.doc_id == "P_v2" and not g.changes_parsed and g.changes == []

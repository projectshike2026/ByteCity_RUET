from __future__ import annotations

import unicodedata
from typing import Any

from app.facts import MISSING, get_event_field

_DECISION_RANK = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def _is_strict_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _same_json_type(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if isinstance(a, int) or isinstance(b, int):
        return isinstance(a, int) and isinstance(b, int)
    if isinstance(a, str) or isinstance(b, str):
        return isinstance(a, str) and isinstance(b, str)
    return type(a) is type(b)


def _nfc_lower(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(fact_val: Any, op: str, target: Any) -> bool:
    if op == "is_missing":
        return fact_val is MISSING

    if fact_val is MISSING or fact_val is None:
        return False

    if op == "eq":
        return _same_json_type(fact_val, target) and fact_val == target

    if op == "neq":
        return _same_json_type(fact_val, target) and fact_val != target

    if op in ("gt", "gte", "lt", "lte"):
        if not (_is_strict_int(fact_val) and _is_strict_int(target)):
            return False
        if op == "gt":
            return fact_val > target
        if op == "gte":
            return fact_val >= target
        if op == "lt":
            return fact_val < target
        return fact_val <= target

    if op == "in":
        if not isinstance(target, list):
            return False
        return any(_same_json_type(fact_val, elem) and fact_val == elem for elem in target)

    if op == "not_in":
        if not isinstance(target, list):
            return False
        return not any(_same_json_type(fact_val, elem) and fact_val == elem for elem in target)

    if op == "contains_any":
        if not isinstance(fact_val, str) or not isinstance(target, list):
            return False
        hay = _nfc_lower(fact_val)
        for elem in target:
            if isinstance(elem, str) and _nfc_lower(elem) in hay:
                return True
        return False

    return False


def eval_condition(
    cond: dict[str, Any],
    facts_lookup: dict[str, Any],
    event: dict[str, Any] | None = None,
) -> bool:
    if "all" in cond:
        return all(eval_condition(c, facts_lookup, event) for c in cond["all"])
    if "any" in cond:
        return any(eval_condition(c, facts_lookup, event) for c in cond["any"])
    if "not" in cond:
        return not eval_condition(cond["not"], facts_lookup, event)
    fact_name = cond["fact"]
    if fact_name in facts_lookup:
        fact_val = facts_lookup[fact_name]
    elif event is not None and fact_name.startswith("event."):
        fact_val = get_event_field(event, fact_name)
    else:
        fact_val = MISSING
    return eval_leaf(fact_val, cond["op"], cond.get("value"))


def evaluate_ruleset(
    ruleset: dict[str, Any],
    facts_lookup: dict[str, Any],
    event: dict[str, Any] | None = None,
) -> tuple[str, list[str], list[str], bool]:
    """Evaluate sorted enabled rules.

    Returns (decision, reason_codes, matched_rules, freeze).
    """
    enabled_rules = [r for r in ruleset.get("rules", []) if r.get("enabled", True)]
    enabled_rules.sort(key=lambda r: (r["priority"], r["id"]))

    matched_rules: list[str] = []
    matched_thens: list[dict[str, Any]] = []

    for rule in enabled_rules:
        if eval_condition(rule["when"], facts_lookup, event):
            matched_rules.append(rule["id"])
            matched_thens.append(rule["then"])
            if rule.get("stop"):
                break

    if not matched_thens:
        default = ruleset["default"]
        return default["decision"], [default["reason"]], [], False

    best_decision = max(matched_thens, key=lambda t: _DECISION_RANK[t["decision"]])["decision"]
    reasons: list[str] = []
    seen_reasons: set[str] = set()
    for t in matched_thens:
        r = t["reason"]
        if r != "NONE" and r not in seen_reasons:
            seen_reasons.add(r)
            reasons.append(r)
    if not reasons:
        reasons = ["NONE"]

    freeze = best_decision == "DECLINE" and any(
        t["decision"] == "DECLINE" and bool(t.get("freeze", False))
        for t in matched_thens
    )
    return best_decision, reasons, matched_rules, freeze

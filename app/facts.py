from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from app.constants import (
    BUILTIN_FACTS,
    DHAKA_TZ,
    FEATURES,
    MONEY_OUT_TYPES,
)


class _MissingType:
    def __repr__(self) -> str:
        return "MISSING"


MISSING = _MissingType()


@dataclass(slots=True)
class HistoryEntry:
    seq: int
    ts: datetime
    type: str
    event: dict[str, Any]
    decision: str


def _is_strict_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _cust_id(event: dict[str, Any]) -> Any:
    c = event.get("customer")
    if isinstance(c, dict):
        cid = c.get("id")
        if isinstance(cid, str):
            return cid
    return None


def _cp_account_id(event: dict[str, Any]) -> Any:
    cp = event.get("counterparty")
    if isinstance(cp, dict):
        aid = cp.get("account_id")
        if isinstance(aid, str):
            return aid
    return None


def _key_value(event: dict[str, Any], key_kind: str) -> Any:
    if key_kind == "account_id":
        return event.get("account_id")
    if key_kind == "customer_id":
        return _cust_id(event)
    if key_kind == "card_id":
        return event.get("card_id")
    if key_kind == "device_id":
        return event.get("device_id")
    if key_kind == "cp_account_id":
        return _cp_account_id(event)
    return None


class HistoryIndex:
    """Indexed per-key append-only history for fast O(1)/O(window) feature lookup."""

    __slots__ = ("all_entries", "by_account", "by_customer", "by_card", "by_device", "by_cp")

    def __init__(self) -> None:
        self.all_entries: list[HistoryEntry] = []
        self.by_account: dict[str, list[HistoryEntry]] = defaultdict(list)
        self.by_customer: dict[str, list[HistoryEntry]] = defaultdict(list)
        self.by_card: dict[str, list[HistoryEntry]] = defaultdict(list)
        self.by_device: dict[str, list[HistoryEntry]] = defaultdict(list)
        self.by_cp: dict[str, list[HistoryEntry]] = defaultdict(list)

    def add(self, entry: HistoryEntry) -> None:
        self.all_entries.append(entry)
        ev = entry.event
        aid = ev.get("account_id")
        if isinstance(aid, str):
            self.by_account[aid].append(entry)
        cid = _cust_id(ev)
        if isinstance(cid, str):
            self.by_customer[cid].append(entry)
        card = ev.get("card_id")
        if isinstance(card, str):
            self.by_card[card].append(entry)
        dev = ev.get("device_id")
        if isinstance(dev, str):
            self.by_device[dev].append(entry)
        cp = _cp_account_id(ev)
        if isinstance(cp, str):
            self.by_cp[cp].append(entry)

    def bucket_for(self, event: dict[str, Any], key_kind: str) -> tuple[bool, list[HistoryEntry]]:
        key = _key_value(event, key_kind)
        if key is None:
            return False, []
        if key_kind == "account_id":
            return True, self.by_account.get(key, ())  # type: ignore[return-value]
        if key_kind == "customer_id":
            return True, self.by_customer.get(key, ())  # type: ignore[return-value]
        if key_kind == "card_id":
            return True, self.by_card.get(key, ())  # type: ignore[return-value]
        if key_kind == "device_id":
            return True, self.by_device.get(key, ())  # type: ignore[return-value]
        if key_kind == "cp_account_id":
            return True, self.by_cp.get(key, ())  # type: ignore[return-value]
        return False, []


def get_event_field(event: dict[str, Any], fact: str) -> Any:
    if not fact.startswith("event."):
        return MISSING
    cur: Any = event
    for part in fact[6:].split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
        if cur is None:
            return MISSING
    if isinstance(cur, (dict, list)):
        return MISSING
    return cur


def compute_builtin_fact(
    fact: str,
    event: dict[str, Any],
    ts: datetime,
    balances: dict[str, int],
    confirmed_fraud_payees: set[str],
    beneficiary_adds: dict[tuple[str, str], datetime],
) -> Any:
    ev_type = event["type"]
    is_money_out = ev_type in MONEY_OUT_TYPES

    if fact == "account.balance":
        if not is_money_out:
            return MISSING
        return balances[event["account_id"]]

    if fact == "txn.hour":
        if not is_money_out:
            return MISSING
        return ts.astimezone(DHAKA_TZ).hour

    if fact == "txn.geo_is_home":
        if not is_money_out:
            return MISSING
        geo = event.get("geo")
        if geo is None:
            return MISSING
        return geo == event["customer"]["home_geo"]

    if fact == "txn.amount_pct_of_monthly_avg":
        if not is_money_out:
            return MISSING
        avg = max(1, event["customer"]["avg_monthly_out"])
        return (event["amount"] * 100) // avg

    if fact == "counterparty.is_new":
        if ev_type != "TRANSFER":
            return MISSING
        return event["counterparty"]["first_seen"] is None

    if fact == "counterparty.first_seen_days":
        if ev_type != "TRANSFER":
            return MISSING
        fs = event["counterparty"]["first_seen"]
        if fs is None:
            return MISSING
        return (ts.astimezone(DHAKA_TZ).date() - date.fromisoformat(fs)).days

    if fact == "counterparty.confirmed_fraud":
        if ev_type != "TRANSFER":
            return MISSING
        return event["counterparty"]["account_id"] in confirmed_fraud_payees

    if fact == "counterparty.mins_since_beneficiary_add":
        if ev_type != "TRANSFER":
            return MISSING
        cid = event["customer"]["id"]
        cp_id = event["counterparty"]["account_id"]
        add_ts = beneficiary_adds.get((cid, cp_id))
        if add_ts is None:
            return MISSING
        return int((ts - add_ts).total_seconds()) // 60

    return MISSING


def _iter_bucket_window(
    index: HistoryIndex | list[HistoryEntry],
    cur_event: dict[str, Any],
    cur_ts: datetime,
    *,
    types: frozenset[str],
    key_kind: str,
    window_min: int,
    include_current: bool = False,
    predicate=None,
) -> tuple[bool, list[dict[str, Any]]]:
    if isinstance(index, HistoryIndex):
        ok, bucket = index.bucket_for(cur_event, key_kind)
        if not ok:
            return False, []
    else:
        cur_key = _key_value(cur_event, key_kind)
        if cur_key is None:
            return False, []
        bucket = [e for e in index if _key_value(e.event, key_kind) == cur_key]

    max_diff = window_min * 60.0
    matches: list[dict[str, Any]] = []
    # Entries in bucket are strictly sorted by increasing ts; walk backwards and stop once past window
    for entry in reversed(bucket):
        diff = (cur_ts - entry.ts).total_seconds()
        if diff > max_diff:
            break
        if diff < 0.0:
            continue
        if entry.type not in types:
            continue
        if predicate is not None and not predicate(entry.event):
            continue
        matches.append(entry.event)

    if include_current:
        if cur_event.get("type") in types and (predicate is None or predicate(cur_event)):
            matches.append(cur_event)

    return True, matches


def _distinct_count(events: list[dict[str, Any]], extractor) -> int:
    seen: set[tuple[type, Any]] = set()
    for ev in events:
        val = extractor(ev)
        if val is not None:
            seen.add((type(val), val))
    return len(seen)


def _sum_amount(events: list[dict[str, Any]]) -> int:
    total = 0
    for ev in events:
        amt = ev.get("amount")
        if _is_strict_int(amt):
            total += amt
    return total


def _max_amount(events: list[dict[str, Any]]) -> Any:
    best: int | None = None
    for ev in events:
        amt = ev.get("amount")
        if _is_strict_int(amt):
            if best is None or amt > best:
                best = amt
    return MISSING if best is None else best


def _latest_field(
    index: HistoryIndex | list[HistoryEntry],
    cur_event: dict[str, Any],
    *,
    types: frozenset[str],
    key_kind: str,
    field: str,
    predicate=None,
) -> Any:
    if isinstance(index, HistoryIndex):
        ok, bucket = index.bucket_for(cur_event, key_kind)
        if not ok:
            return MISSING
    else:
        cur_key = _key_value(cur_event, key_kind)
        if cur_key is None:
            return MISSING
        bucket = [e for e in index if _key_value(e.event, key_kind) == cur_key]

    for entry in reversed(bucket):
        if entry.type not in types:
            continue
        if predicate is not None and not predicate(entry.event):
            continue
        val = entry.event.get(field)
        return MISSING if val is None else val
    return MISSING


def _mins_since(
    index: HistoryIndex | list[HistoryEntry],
    cur_event: dict[str, Any],
    cur_ts: datetime,
    *,
    types: frozenset[str],
    key_kind: str,
    predicate=None,
) -> Any:
    if isinstance(index, HistoryIndex):
        ok, bucket = index.bucket_for(cur_event, key_kind)
        if not ok:
            return MISSING
    else:
        cur_key = _key_value(cur_event, key_kind)
        if cur_key is None:
            return MISSING
        bucket = [e for e in index if _key_value(e.event, key_kind) == cur_key]

    for entry in reversed(bucket):
        if entry.type not in types:
            continue
        if predicate is not None and not predicate(entry.event):
            continue
        return int((cur_ts - entry.ts).total_seconds()) // 60
    return MISSING


_OUT_TYPES = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})
_OUT_COUNT_WINDOWS = {
    "f.out_cnt_60m": 60,
    "f.out_count_10m": 10,
    "f.out_count_15m": 15,
    "f.out_count_20m": 20,
    "f.out_count_25m": 25,
    "f.out_count_30m": 30,
}
_OUT_SUM_WINDOWS = {
    "f.out_sum_15m": 15,
    "f.out_sum_30m": 30,
    "f.out_sum_60m": 60,
    "f.out_sum_90m": 90,
}
_FAILED_LOGIN_WINDOWS = {
    "f.failed_25m": 25,
    "f.failed_logins_20m": 20,
    "f.failed_logins_30m": 30,
    "f.failed_logins_45m": 45,
    "f.failed_logins_60m": 60,
}
_CARD_COUNT_WINDOWS = {
    "f.card_cnt_5m": 5,
    "f.card_count_10m": 10,
    "f.card_txn_15m": 15,
    "f.card_30m": 30,
}


def compute_feature(
    name: str,
    event: dict[str, Any],
    ts: datetime,
    history: HistoryIndex | list[HistoryEntry],
) -> Any:
    if name not in FEATURES:
        return MISSING

    if name in _OUT_COUNT_WINDOWS:
        ok, evs = _iter_bucket_window(
            history, event, ts, types=_OUT_TYPES, key_kind="account_id",
            window_min=_OUT_COUNT_WINDOWS[name],
        )
        return len(evs) if ok else MISSING

    if name in _OUT_SUM_WINDOWS:
        ok, evs = _iter_bucket_window(
            history, event, ts, types=_OUT_TYPES, key_kind="account_id",
            window_min=_OUT_SUM_WINDOWS[name],
        )
        return _sum_amount(evs) if ok else MISSING

    if name == "f.out_sum_30m_inc":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=_OUT_TYPES, key_kind="account_id",
            window_min=30, include_current=True,
        )
        return _sum_amount(evs) if ok else MISSING

    if name == "f.out_new_sum_90m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"TRANSFER"}), key_kind="account_id",
            window_min=90,
            predicate=lambda e: isinstance(e.get("counterparty"), dict) and e["counterparty"].get("first_seen") is None,
        )
        return _sum_amount(evs) if ok else MISSING

    if name in _FAILED_LOGIN_WINDOWS:
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"LOGIN"}), key_kind="customer_id",
            window_min=_FAILED_LOGIN_WINDOWS[name],
            predicate=lambda e: e.get("success") is False,
        )
        return len(evs) if ok else MISSING

    if name in _CARD_COUNT_WINDOWS:
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"CARD_TXN"}), key_kind="card_id",
            window_min=_CARD_COUNT_WINDOWS[name],
        )
        return len(evs) if ok else MISSING

    if name == "f.card_max_120m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"CARD_TXN"}), key_kind="card_id",
            window_min=120, include_current=True,
        )
        return _max_amount(evs) if ok else MISSING

    if name == "f.card_max_30m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"CARD_TXN"}), key_kind="card_id",
            window_min=30,
        )
        return _max_amount(evs) if ok else MISSING

    if name == "f.small_card_10m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"CARD_TXN"}), key_kind="card_id",
            window_min=10,
            predicate=lambda e: _is_strict_int(e.get("amount")) and e["amount"] <= 100,
        )
        return len(evs) if ok else MISSING

    if name == "f.agents_90m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"MFS_CASHOUT"}), key_kind="account_id",
            window_min=90, include_current=True,
        )
        return _distinct_count(evs, lambda e: e.get("agent_id")) if ok else MISSING

    if name == "f.bills_20m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"BILL_PAY"}), key_kind="account_id",
            window_min=20,
        )
        return len(evs) if ok else MISSING

    if name == "f.cash_count_60m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"MFS_CASHOUT"}), key_kind="customer_id",
            window_min=60,
        )
        return len(evs) if ok else MISSING

    if name == "f.cash_max_45m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"MFS_CASHOUT"}), key_kind="account_id",
            window_min=45,
        )
        return _max_amount(evs) if ok else MISSING

    if name == "f.cashouts_10m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"MFS_CASHOUT"}), key_kind="account_id",
            window_min=10,
        )
        return len(evs) if ok else MISSING

    if name == "f.cp_senders_30m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"TRANSFER"}), key_kind="cp_account_id",
            window_min=30, include_current=True,
        )
        return _distinct_count(evs, lambda e: e.get("account_id")) if ok else MISSING

    if name == "f.payers_60m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"TRANSFER"}), key_kind="cp_account_id",
            window_min=60,
        )
        return _distinct_count(evs, lambda e: e.get("account_id")) if ok else MISSING

    if name == "f.senders_15m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"TRANSFER"}), key_kind="cp_account_id",
            window_min=15, include_current=True,
        )
        return _distinct_count(evs, lambda e: e.get("account_id")) if ok else MISSING

    if name == "f.senders_to_cp_60m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"TRANSFER"}), key_kind="cp_account_id",
            window_min=60, include_current=True,
        )
        return _distinct_count(evs, lambda e: e.get("account_id")) if ok else MISSING

    if name == "f.cust_amt_60m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"TRANSFER", "LOGIN"}), key_kind="customer_id",
            window_min=60,
        )
        return _sum_amount(evs) if ok else MISSING

    if name == "f.dev_big_60m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"TRANSFER", "MFS_CASHOUT"}), key_kind="device_id",
            window_min=60,
            predicate=lambda e: _is_strict_int(e.get("amount")) and e["amount"] >= 10000,
        )
        return len(evs) if ok else MISSING

    if name == "f.dev_fail_30m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"LOGIN"}), key_kind="device_id",
            window_min=30,
            predicate=lambda e: e.get("success") is False,
        )
        return len(evs) if ok else MISSING

    if name == "f.dev_people_60m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"LOGIN", "TRANSFER"}), key_kind="device_id",
            window_min=60,
        )
        return _distinct_count(evs, _cust_id) if ok else MISSING

    if name == "f.devices_60m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"LOGIN"}), key_kind="customer_id",
            window_min=60,
        )
        return _distinct_count(evs, lambda e: e.get("device_id")) if ok else MISSING

    if name == "f.last_memo":
        return _latest_field(history, event, types=frozenset({"TRANSFER"}), key_kind="account_id", field="memo")

    if name == "f.last_out_memo":
        return _latest_field(
            history, event, types=frozenset({"TRANSFER", "MFS_CASHOUT"}), key_kind="account_id", field="memo",
        )

    if name == "f.last_reset_method":
        return _latest_field(
            history, event, types=frozenset({"PASSWORD_RESET"}), key_kind="customer_id", field="method",
        )

    if name == "f.new_device":
        return _latest_field(
            history, event, types=frozenset({"DEVICE_CHANGE"}), key_kind="customer_id", field="new_device_id",
        )

    if name == "f.mins_since_device_change":
        return _mins_since(history, event, ts, types=frozenset({"DEVICE_CHANGE"}), key_kind="customer_id")

    if name == "f.mins_since_fail":
        return _mins_since(
            history, event, ts, types=frozenset({"LOGIN"}), key_kind="customer_id",
            predicate=lambda e: e.get("success") is False,
        )

    if name == "f.mins_since_login":
        return _mins_since(
            history, event, ts, types=frozenset({"LOGIN"}), key_kind="customer_id",
            predicate=lambda e: e.get("success") is True,
        )

    if name == "f.mins_since_out":
        return _mins_since(history, event, ts, types=_OUT_TYPES, key_kind="account_id")

    if name == "f.mins_since_reset":
        return _mins_since(history, event, ts, types=frozenset({"PASSWORD_RESET"}), key_kind="customer_id")

    if name == "f.mins_since_sim_swap":
        return _mins_since(history, event, ts, types=frozenset({"SIM_SWAP"}), key_kind="customer_id")

    if name == "f.tr_max_60m":
        ok, evs = _iter_bucket_window(
            history, event, ts, types=frozenset({"TRANSFER"}), key_kind="account_id",
            window_min=60,
        )
        return _max_amount(evs) if ok else MISSING

    return MISSING


def collect_referenced_facts(rules: list[dict[str, Any]]) -> list[str]:
    """Return unique BUILTIN_FACTS / FEATURES referenced by enabled rules, preserving order."""
    seen: set[str] = set()
    ordered: list[str] = []

    def walk(cond: dict[str, Any]) -> None:
        if "all" in cond:
            for c in cond["all"]:
                walk(c)
        elif "any" in cond:
            for c in cond["any"]:
                walk(c)
        elif "not" in cond:
            walk(cond["not"])
        elif "fact" in cond:
            f = cond["fact"]
            if (f in BUILTIN_FACTS or f in FEATURES) and f not in seen:
                seen.add(f)
                ordered.append(f)

    for rule in rules:
        if rule.get("enabled", True):
            walk(rule["when"])
    return ordered

from __future__ import annotations

from collections import deque
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.compiler import CompilationError, compile_ruleset
from app.constants import (
    BUILTIN_FACTS,
    DHAKA_TZ,
    FEATURES,
    MONEY_IN_TYPES,
    MONEY_TYPES,
)
from app.evaluator import evaluate_ruleset
from app.facts import (
    MISSING,
    HistoryEntry,
    HistoryIndex,
    collect_referenced_facts,
    compute_builtin_fact,
    compute_feature,
)


def _ack_body() -> dict[str, Any]:
    return {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }


def json_equal(a: Any, b: Any) -> bool:
    """Strict structural JSON equality where bool != int."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if a.keys() != b.keys():
            return False
        return all(json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        if len(a) != len(b):
            return False
        return all(json_equal(x, y) for x, y in zip(a, b))
    return a == b


@dataclass(slots=True)
class _PendingSlot:
    payload: dict[str, Any]
    ts: datetime
    arrived_at: float


class SessionState:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.cond = threading.Condition()
        self.initialized = False

        self.gap_timeout_ms = 1500
        self.hold_capacity_per_hour = 0
        self.accounts: dict[str, int] = {}
        self.frozen_accounts: set[str] = set()
        self.confirmed_fraud_payees: set[str] = set()
        self.transfer_payees: dict[int, str] = {}
        self.beneficiary_adds: dict[tuple[str, str], datetime] = {}
        self.holds_in_hour: dict[tuple[Any, int], int] = {}
        self.open_holds: dict[int, dict[str, Any]] = {}
        self.ruleset: dict[str, Any] = {
            "version": "",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [],
        }
        self._ref_facts: list[str] = []
        self.history = HistoryIndex()

        self.next_seq = 1
        self.completed: dict[int, tuple[dict[str, Any], int, dict[str, Any]]] = {}
        self.skipped: set[int] = set()
        self.pending: dict[int, _PendingSlot] = {}

    def _check_account_known(self, event: dict[str, Any]) -> bool:
        ev_type = event["type"]
        if ev_type not in MONEY_TYPES:
            return True
        if event["account_id"] not in self.accounts:
            return False
        if ev_type == "TRANSFER" and event["rail"] == "INTERNAL":
            if event["counterparty"]["account_id"] not in self.accounts:
                return False
        return True

    def _execute_in_order(self, event: dict[str, Any], ts: datetime) -> tuple[int, dict[str, Any]]:
        seq = event["seq"]
        ev_type = event["type"]

        if ev_type == "SESSION_START":
            cfg = event["config"]
            self.gap_timeout_ms = cfg["gap_timeout_ms"]
            self.hold_capacity_per_hour = cfg["hold_capacity_per_hour"]
            self.accounts = {acc["account_id"]: acc["balance"] for acc in cfg["accounts"]}
            raw_rules = cfg["rules"]
            self.initialized = True
            try:
                self.ruleset = compile_ruleset(raw_rules)
                self._ref_facts = collect_referenced_facts(self.ruleset["rules"])
            except CompilationError:
                self.ruleset = {
                    "version": raw_rules.get("version", ""),
                    "default": {
                        "decision": raw_rules["default"]["decision"],
                        "reason": raw_rules["default"]["reason"],
                    },
                    "rules": [],
                }
                self._ref_facts = []
                res = (422, {"error": "COMPILATION_FAILED"})
                self.completed[seq] = (event, res[0], res[1])
                self.next_seq = seq + 1
                return res
            res = (200, _ack_body())
            self.completed[seq] = (event, res[0], res[1])
            self.next_seq = seq + 1
            return res

        if ev_type == "RULES_UPDATE":
            try:
                new_ruleset = compile_ruleset(event["rules"])
                self.ruleset = new_ruleset
                self._ref_facts = collect_referenced_facts(new_ruleset["rules"])
            except CompilationError:
                res = (422, {"error": "COMPILATION_FAILED"})
                self.completed[seq] = (event, res[0], res[1])
                self.next_seq = seq + 1
                return res
            res = (200, _ack_body())
            self.completed[seq] = (event, res[0], res[1])
            self.next_seq = seq + 1
            return res

        if ev_type == "SESSION_END":
            res = (200, _ack_body())
            self.completed[seq] = (event, res[0], res[1])
            self.next_seq = seq + 1
            return res

        if ev_type == "BENEFICIARY_ADD":
            cid = event["customer"]["id"]
            bid = event["beneficiary"]["account_id"]
            self.beneficiary_adds[(cid, bid)] = ts
            self.history.add(HistoryEntry(seq=seq, ts=ts, type=ev_type, event=event, decision="ACK"))
            res = (200, _ack_body())
            self.completed[seq] = (event, res[0], res[1])
            self.next_seq = seq + 1
            return res

        if ev_type == "ANALYST_VERDICT":
            ref_seq = event["ref_seq"]
            verdict = event["verdict"]
            if verdict == "FRAUD":
                cp_id = self.transfer_payees.get(ref_seq)
                if cp_id is not None:
                    self.confirmed_fraud_payees.add(cp_id)
            hold_info = self.open_holds.pop(ref_seq, None)
            if hold_info is not None:
                if verdict == "FRAUD":
                    self.accounts[hold_info["account_id"]] += hold_info["amount"]
                elif verdict == "LEGIT":
                    if hold_info["is_internal"] and hold_info["cp_account_id"] is not None:
                        self.accounts[hold_info["cp_account_id"]] += hold_info["amount"]
            self.history.add(HistoryEntry(seq=seq, ts=ts, type=ev_type, event=event, decision="ACK"))
            res = (200, _ack_body())
            self.completed[seq] = (event, res[0], res[1])
            self.next_seq = seq + 1
            return res

        if ev_type not in MONEY_TYPES:
            self.history.add(HistoryEntry(seq=seq, ts=ts, type=ev_type, event=event, decision="ACK"))
            res = (200, _ack_body())
            self.completed[seq] = (event, res[0], res[1])
            self.next_seq = seq + 1
            return res

        # ---- Money Events Pipeline (Section 10.2) -------------------------------------------------
        account_id = event["account_id"]
        amount = event["amount"]
        if ev_type == "TRANSFER":
            self.transfer_payees[seq] = event["counterparty"]["account_id"]

        # Step 1: Money coming in
        if ev_type in MONEY_IN_TYPES:
            self.accounts[account_id] += amount
            bal_after = self.accounts[account_id]
            body = {
                "decision": "APPROVE",
                "reason_codes": ["NONE"],
                "matched_rules": [],
                "actions": [],
                "balance_after": bal_after,
                "explanation": f"APPROVE incoming {ev_type} of {amount} Taka.",
            }
            self.history.add(HistoryEntry(seq=seq, ts=ts, type=ev_type, event=event, decision="APPROVE"))
            self.completed[seq] = (event, 200, body)
            self.next_seq = seq + 1
            return (200, body)

        # Step 2: Frozen account
        if account_id in self.frozen_accounts:
            bal_after = self.accounts[account_id]
            body = {
                "decision": "DECLINE",
                "reason_codes": ["ACCOUNT_FROZEN"],
                "matched_rules": [],
                "actions": [],
                "balance_after": bal_after,
                "explanation": f"DECLINE due to ACCOUNT_FROZEN on {account_id}.",
            }
            self.history.add(HistoryEntry(seq=seq, ts=ts, type=ev_type, event=event, decision="DECLINE"))
            self.completed[seq] = (event, 200, body)
            self.next_seq = seq + 1
            return (200, body)

        # Step 3: Insufficient funds
        if self.accounts[account_id] < amount:
            bal_after = self.accounts[account_id]
            body = {
                "decision": "DECLINE",
                "reason_codes": ["INSUFFICIENT_FUNDS"],
                "matched_rules": [],
                "actions": [],
                "balance_after": bal_after,
                "explanation": f"DECLINE due to INSUFFICIENT_FUNDS (available {bal_after} < {amount}).",
            }
            self.history.add(HistoryEntry(seq=seq, ts=ts, type=ev_type, event=event, decision="DECLINE"))
            self.completed[seq] = (event, 200, body)
            self.next_seq = seq + 1
            return (200, body)

        # Step 4: Rule engine
        eval_lookup: dict[str, Any] = {}
        response_facts: dict[str, Any] = {}

        for fname in self._ref_facts:
            if fname in BUILTIN_FACTS:
                val = compute_builtin_fact(
                    fname,
                    event,
                    ts,
                    self.accounts,
                    self.confirmed_fraud_payees,
                    self.beneficiary_adds,
                )
            elif fname in FEATURES:
                val = compute_feature(fname, event, ts, self.history)
            else:
                val = MISSING
            eval_lookup[fname] = val
            response_facts[fname] = None if val is MISSING else val

        decision, reason_codes, matched_rules, freeze = evaluate_ruleset(
            self.ruleset, eval_lookup, event=event
        )

        # Step 5: Hold capacity
        if decision == "HOLD":
            dt_dhaka = ts.astimezone(DHAKA_TZ)
            hour_key = (dt_dhaka.date(), dt_dhaka.hour)
            used = self.holds_in_hour.get(hour_key, 0)
            if used >= self.hold_capacity_per_hour:
                decision = "APPROVE"
                reason_codes = ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.holds_in_hour[hour_key] = used + 1

        # Step 6: Freeze
        actions: list[dict[str, str]] = []
        if decision == "DECLINE" and freeze:
            actions = [{"type": "FREEZE", "account_id": account_id}]
            self.frozen_accounts.add(account_id)

        # Step 7: Apply money effect and store
        if decision == "APPROVE":
            self.accounts[account_id] -= amount
            if ev_type == "TRANSFER" and event["rail"] == "INTERNAL":
                cp_acc = event["counterparty"]["account_id"]
                self.accounts[cp_acc] += amount
        elif decision == "HOLD":
            self.accounts[account_id] -= amount
            is_internal = ev_type == "TRANSFER" and event["rail"] == "INTERNAL"
            cp_acc = event["counterparty"]["account_id"] if is_internal else None
            self.open_holds[seq] = {
                "account_id": account_id,
                "amount": amount,
                "is_internal": is_internal,
                "cp_account_id": cp_acc,
            }

        bal_after = self.accounts[account_id]
        rules_str = ", ".join(matched_rules) if matched_rules else "default"
        reasons_str = ", ".join(reason_codes)
        explanation = f"{decision} by {rules_str} ({reasons_str})."

        body = {
            "decision": decision,
            "reason_codes": reason_codes,
            "matched_rules": matched_rules,
            "actions": actions,
            "balance_after": bal_after,
            "facts": response_facts,
            "explanation": explanation,
        }
        self.history.add(HistoryEntry(seq=seq, ts=ts, type=ev_type, event=event, decision=decision))
        self.completed[seq] = (event, 200, body)
        self.next_seq = seq + 1
        return (200, body)

    def _drain_pending(self) -> None:
        while self.next_seq in self.pending:
            slot = self.pending.pop(self.next_seq)
            self._execute_in_order(slot.payload, slot.ts)

    def handle_event(self, event: dict[str, Any], ts: datetime) -> tuple[int, dict[str, Any]]:
        seq = event["seq"]
        ev_type = event["type"]

        with self.cond:
            if ev_type != "SESSION_START" and not self.initialized:
                return (400, {"error": "UNKNOWN_SESSION"})

            if seq in self.completed:
                stored_payload, status, body = self.completed[seq]
                if json_equal(event, stored_payload):
                    return (status, body)
                return (409, {"error": "PAYLOAD_MISMATCH"})

            if seq in self.skipped or seq < self.next_seq:
                return (409, {"error": "STALE_SEQ"})

            if self.initialized and not self._check_account_known(event):
                return (400, {"error": "UNKNOWN_ACCOUNT"})

            if seq in self.pending:
                if not json_equal(event, self.pending[seq].payload):
                    return (409, {"error": "PAYLOAD_MISMATCH"})
                while seq not in self.completed:
                    if seq in self.skipped:
                        return (409, {"error": "STALE_SEQ"})
                    self.cond.wait(timeout=0.5)
                _, status, body = self.completed[seq]
                return (status, body)

            if seq == self.next_seq:
                status, body = self._execute_in_order(event, ts)
                self._drain_pending()
                self.cond.notify_all()
                return (status, body)

            # Out-of-order: seq > self.next_seq
            self.pending[seq] = _PendingSlot(payload=event, ts=ts, arrived_at=time.monotonic())
            gap_s = self.gap_timeout_ms / 1000.0
            while seq not in self.completed:
                if seq in self.skipped:
                    return (409, {"error": "STALE_SEQ"})
                gap_seq = self.next_seq
                earliest = min(
                    (slot.arrived_at for p_seq, slot in self.pending.items() if p_seq > gap_seq),
                    default=time.monotonic(),
                )
                remaining = (earliest + gap_s) - time.monotonic()
                if remaining <= 0:
                    self.skipped.add(gap_seq)
                    self.next_seq += 1
                    self._drain_pending()
                    self.cond.notify_all()
                else:
                    self.cond.wait(timeout=remaining)

            _, status, body = self.completed[seq]
            return (status, body)


class SessionManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, SessionState] = {}
        self._recent_requests: deque[dict[str, Any]] = deque(maxlen=150)
        self._issue_log: deque[dict[str, Any]] = deque(maxlen=200)
        self._stats: dict[str, Any] = {
            "total_requests": 0,
            "by_status": {},
            "by_decision": {},
            "by_error": {},
            "by_reason": {},
            "slow_over_5s": 0,
            "near_timeout_over_7_5s": 0,
            "max_latency_ms": 0.0,
            "sum_latency_ms": 0.0,
            "taka_approved_out": 0,
            "taka_held_or_declined_out": 0,
            "taka_credited_in": 0,
        }

    def get_or_create_for_start(self, session_id: str) -> SessionState:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                sess = SessionState(session_id)
                self._sessions[session_id] = sess
            return sess

    def get_existing(self, session_id: str) -> SessionState | None:
        with self._lock:
            return self._sessions.get(session_id)

    def handle_event(self, event: dict[str, Any], ts: datetime) -> tuple[int, dict[str, Any]]:
        sid = event["session_id"]
        if event["type"] == "SESSION_START":
            sess = self.get_or_create_for_start(sid)
        else:
            sess = self.get_existing(sid)
            if sess is None:
                return (400, {"error": "UNKNOWN_SESSION"})
        return sess.handle_event(event, ts)

    def record_telemetry(self, entry: dict[str, Any], event_obj: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._recent_requests.appendleft(entry)
            st = self._stats
            st["total_requests"] += 1
            http_code = str(entry["status"])
            st["by_status"][http_code] = st["by_status"].get(http_code, 0) + 1

            dt = float(entry["latency_ms"])
            st["sum_latency_ms"] += dt
            if dt > st["max_latency_ms"]:
                st["max_latency_ms"] = dt
            if dt >= 5000.0:
                st["slow_over_5s"] += 1
            if dt >= 7500.0:
                st["near_timeout_over_7_5s"] += 1

            dec = entry.get("decision")
            if dec:
                st["by_decision"][dec] = st["by_decision"].get(dec, 0) + 1
            err = entry.get("error")
            if err:
                st["by_error"][err] = st["by_error"].get(err, 0) + 1
            for r in entry.get("reason_codes") or []:
                st["by_reason"][r] = st["by_reason"].get(r, 0) + 1

            if isinstance(event_obj, dict) and entry["status"] == 200:
                ev_type = event_obj.get("type")
                amt = event_obj.get("amount")
                if isinstance(amt, int) and not isinstance(amt, bool):
                    if ev_type in MONEY_IN_TYPES:
                        st["taka_credited_in"] += amt
                    elif ev_type in ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"):
                        if dec == "APPROVE":
                            st["taka_approved_out"] += amt
                        elif dec in ("HOLD", "DECLINE"):
                            st["taka_held_or_declined_out"] += amt

            if entry["status"] in (422, 500) or dt >= 5000.0 or entry["status"] in (400, 409):
                self._issue_log.appendleft(entry)

    def monitor_snapshot(self) -> dict[str, Any]:
        with self._lock:
            sessions = list(self._sessions.values())
            recent = list(self._recent_requests)
            issues = list(self._issue_log)
            st = dict(self._stats)
            st["by_status"] = dict(st["by_status"])
            st["by_decision"] = dict(st["by_decision"])
            st["by_error"] = dict(st["by_error"])
            st["by_reason"] = dict(st["by_reason"])

        total_reqs = st["total_requests"]
        st["avg_latency_ms"] = round(st["sum_latency_ms"] / total_reqs, 2) if total_reqs else 0.0

        session_summaries: list[dict[str, Any]] = []
        for s in sessions[-40:]:
            with s.cond:
                session_summaries.append({
                    "session_id": s.session_id,
                    "ruleset_version": s.ruleset.get("version", ""),
                    "next_seq": s.next_seq,
                    "processed_count": len(s.completed),
                    "skipped_count": len(s.skipped),
                    "accounts": dict(s.accounts),
                    "frozen_accounts": sorted(s.frozen_accounts),
                    "open_holds": {str(k): v["amount"] for k, v in s.open_holds.items()},
                    "confirmed_fraud_payees": sorted(s.confirmed_fraud_payees),
                })

        return {
            "total_sessions": len(sessions),
            "stats": st,
            "sessions": list(reversed(session_summaries)),
            "recent_requests": recent,
            "issue_log": issues,
        }

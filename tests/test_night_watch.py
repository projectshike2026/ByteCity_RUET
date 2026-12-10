from __future__ import annotations

import concurrent.futures
import json
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

from app.compiler import clear_compiler_cache
from app.constants import DHAKA_TZ
from app.evaluator import eval_condition, evaluate_ruleset
from app.facts import MISSING, HistoryEntry, compute_builtin_fact, compute_feature
from app.main import create_app

NIGHT_0_PATH = Path(__file__).resolve().parents[2] / "problem_set" / "Night_Watch_Night_0.json"


@pytest.fixture(autouse=True)
def _clean_cache(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEYS", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_COMPAT_API_KEYS", raising=False)
    monkeypatch.delenv("OPENAI_COMPAT_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    clear_compiler_cache()


@pytest.fixture()
def client():
    app = create_app()
    return app.test_client()


def _post_event(app, event: dict):
    with app.test_client() as c:
        resp = c.post("/decide", data=json.dumps(event), content_type="application/json")
        return resp.status_code, resp.get_json()


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}


def test_night_0_exact_replay():
    app = create_app()
    data = json.loads(NIGHT_0_PATH.read_text(encoding="utf-8"))
    deliveries = data["deliveries"]

    i = 0
    while i < len(deliveries):
        d = deliveries[i]
        if d.get("wave") == "ooo":
            block_id = d.get("block")
            wave = []
            while i < len(deliveries) and deliveries[i].get("wave") == "ooo" and deliveries[i].get("block") == block_id:
                wave.append(deliveries[i])
                i += 1
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(wave)) as pool:
                futures = []
                for idx, item in enumerate(wave):
                    def _send(ev=item["event"], delay=idx * 0.05):
                        if delay:
                            time.sleep(delay)
                        return _post_event(app, ev)
                    futures.append((item, pool.submit(_send)))
                for item, fut in futures:
                    status, body = fut.result(timeout=5)
                    assert status == item["status"]
                    for k, v in item["body"].items():
                        if k == "explanation":
                            assert isinstance(body.get("explanation"), str) and body["explanation"]
                        else:
                            assert body.get(k) == v, f"Mismatch on seq={item['event']['seq']} key={k}: got {body.get(k)} != {v}"
        else:
            status, body = _post_event(app, d["event"])
            assert status == d["status"]
            for k, v in d["body"].items():
                if k == "explanation":
                    assert isinstance(body.get("explanation"), str) and body["explanation"]
                else:
                    assert body.get(k) == v, f"Mismatch on seq={d['event']['seq']} key={k}: got {body.get(k)} != {v}"
            i += 1


def _base_start(sid="S-1", gap_ms=200, hold_cap=1, rules=None):
    return {
        "session_id": sid,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": hold_cap,
            "gap_timeout_ms": gap_ms,
            "accounts": [
                {"account_id": "A-1", "customer_id": "C-1", "balance": 10000},
                {"account_id": "A-2", "customer_id": "C-2", "balance": 5000},
            ],
            "rules": rules or {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }


def _transfer(sid="S-1", seq=2, amount=1000, rail="NPSB", cp_acc="X-1", ts="2026-12-10T22:05:00+06:00", memo=None, first_seen=None):
    ev = {
        "session_id": sid,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": {
            "id": "C-1",
            "segment": "SALARIED",
            "age_band": "26-35",
            "account_age_days": 500,
            "last_active_days": 1,
            "avg_monthly_out": 20000,
            "home_geo": "Dhaka",
        },
        "account_id": "A-1",
        "amount": amount,
        "rail": rail,
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": cp_acc,
            "bank": "Test Bank",
            "name": "Payee",
            "first_seen": first_seen,
        },
    }
    if memo is not None:
        ev["memo"] = memo
    return ev


def test_validation_and_does_not_consume_seq(client):
    r = client.post("/decide", data="{bad", content_type="application/json")
    assert r.status_code == 400 and r.get_json() == {"error": "MALFORMED_JSON"}

    r = client.post("/decide", json=[1, 2, 3])
    assert r.status_code == 400 and r.get_json() == {"error": "MALFORMED_JSON"}

    r = client.post("/decide", json=_transfer(sid="NOPE", seq=2))
    assert r.status_code == 400 and r.get_json() == {"error": "UNKNOWN_SESSION"}

    bad_type = _transfer(seq=2)
    bad_type["type"] = "WIRE_TRANSFER"
    assert client.post("/decide", json=bad_type).get_json() == {"error": "UNKNOWN_TYPE"}

    assert client.post("/decide", json=_base_start()).status_code == 200

    # MISSING_FIELD on first_seen key absent vs null
    bad_cp = _transfer(seq=2)
    del bad_cp["counterparty"]["first_seen"]
    r = client.post("/decide", json=bad_cp)
    assert r.status_code == 400 and r.get_json() == {"error": "MISSING_FIELD"}

    # INVALID_FIELD bool as amount
    r = client.post("/decide", json=_transfer(seq=2, amount=True))
    assert r.status_code == 400 and r.get_json() == {"error": "INVALID_FIELD"}

    # UNKNOWN_ACCOUNT (including INTERNAL counterparty)
    bad_int = _transfer(seq=2, rail="INTERNAL", cp_acc="A-NOPE")
    r = client.post("/decide", json=bad_int)
    assert r.status_code == 400 and r.get_json() == {"error": "UNKNOWN_ACCOUNT"}

    # Valid seq=2 still works!
    r = client.post("/decide", json=_transfer(seq=2, amount=1000))
    assert r.status_code == 200 and r.get_json()["balance_after"] == 9000


def test_gap_timeout_and_stale_seq_and_duplicates_bool_vs_int():
    app = create_app()
    assert _post_event(app, _base_start(gap_ms=150))[0] == 200

    t0 = time.monotonic()
    st3, body3 = _post_event(app, _transfer(seq=3, amount=1))
    elapsed = time.monotonic() - t0
    assert st3 == 200
    assert body3["balance_after"] == 9999
    assert elapsed >= 0.12

    st2, body2 = _post_event(app, _transfer(seq=2, amount=500))
    assert st2 == 409 and body2 == {"error": "STALE_SEQ"}

    st3_dup, body3_dup = _post_event(app, _transfer(seq=3, amount=1))
    assert st3_dup == 200 and body3_dup == body3

    # Strict bool vs int payload mismatch on LOGIN
    login_t = {
        "session_id": "S-1", "seq": 4, "type": "LOGIN",
        "ts": "2026-12-10T22:06:00+06:00", "received_at": "2026-12-10T22:06:00+06:00",
        "customer": _transfer()["customer"],
        "device_id": "D-1", "geo": "Dhaka", "success": True,
    }
    assert _post_event(app, login_t)[0] == 200
    login_int = dict(login_t, success=1)
    st_bad, body_bad = _post_event(app, login_int)
    assert st_bad == 400 and body_bad == {"error": "INVALID_FIELD"}


def test_freeze_and_credit_on_frozen_account(client):
    rules = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-FREEZE",
                "priority": 10,
                "enabled": True,
                "text": "If the amount is 5000 Taka or more, then decline it as an account takeover, freeze the account, and don't check any further rules.",
            }
        ],
    }
    assert client.post("/decide", json=_base_start(rules=rules)).status_code == 200

    # seq=2 triggers DECLINE + FREEZE
    r2 = client.post("/decide", json=_transfer(seq=2, amount=5000)).get_json()
    assert r2["decision"] == "DECLINE"
    assert r2["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert r2["balance_after"] == 10000

    # seq=3 money-out on frozen account -> Step 2 ACCOUNT_FROZEN
    r3 = client.post("/decide", json=_transfer(seq=3, amount=100)).get_json()
    assert r3["decision"] == "DECLINE"
    assert r3["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert r3["matched_rules"] == []
    assert r3["actions"] == []
    assert r3["balance_after"] == 10000

    # seq=4 SALARY_CREDIT still credits frozen account!
    r4 = client.post("/decide", json={
        "session_id": "S-1", "seq": 4, "type": "SALARY_CREDIT",
        "ts": "2026-12-10T22:08:00+06:00", "received_at": "2026-12-10T22:08:00+06:00",
        "customer": _transfer()["customer"],
        "account_id": "A-1", "amount": 2500, "source": "Acme Corp",
    }).get_json()
    assert r4["decision"] == "APPROVE"
    assert r4["balance_after"] == 12500


def test_hold_capacity_and_fraud_release_and_confirmed_fraud(client):
    rules = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-HOLD",
                "priority": 10,
                "enabled": True,
                "text": "If the amount is 3000 Taka or more, then hold it for the analysts as mule activity, and keep checking the rest.",
            }
        ],
    }
    assert client.post("/decide", json=_base_start(hold_cap=1, rules=rules)).status_code == 200

    # seq=2 HOLD on X-999
    r2 = client.post("/decide", json=_transfer(seq=2, amount=3000, cp_acc="X-999")).get_json()
    assert r2["decision"] == "HOLD" and r2["balance_after"] == 7000

    # seq=3 ANALYST_VERDICT FRAUD releases 3000 AND marks X-999 as confirmed_fraud
    rv = client.post("/decide", json={
        "session_id": "S-1", "seq": 3, "type": "ANALYST_VERDICT",
        "ts": "2026-12-10T22:07:00+06:00", "received_at": "2026-12-10T22:07:00+06:00",
        "ref_seq": 2, "verdict": "FRAUD",
    })
    assert rv.status_code == 200

    # seq=4 RULES_UPDATE reading counterparty.confirmed_fraud + disabled rule whose fact shouldn't appear
    ru = client.post("/decide", json={
        "session_id": "S-1", "seq": 4, "type": "RULES_UPDATE",
        "ts": "2026-12-10T22:08:00+06:00", "received_at": "2026-12-10T22:08:00+06:00",
        "rules": {
            "version": "R-2",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {
                    "id": "R-DISABLED",
                    "priority": 5,
                    "enabled": False,
                    "text": "If the customer's SIM was swapped 60 minutes ago or less, then decline it as an account takeover, and don't check any further rules.",
                },
                {
                    "id": "R-CONF",
                    "priority": 10,
                    "enabled": True,
                    "text": "If the payee is confirmed fraud equals true, then decline it as mule activity, and don't check any further rules.",
                },
            ],
        },
    })
    assert ru.status_code == 200

    # seq=5 transfer to X-999 (balance was released back to 10000!)
    r5 = client.post("/decide", json=_transfer(seq=5, amount=500, cp_acc="X-999")).get_json()
    assert r5["decision"] == "DECLINE"
    assert r5["reason_codes"] == ["MULE_ACTIVITY"]
    assert r5["matched_rules"] == ["R-CONF"]
    assert r5["balance_after"] == 10000
    assert r5["facts"] == {"counterparty.confirmed_fraud": True}


def test_failed_rules_update_422_keeps_previous_rules_and_consumes_seq(client):
    rules = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-1",
                "priority": 10,
                "enabled": True,
                "text": "If the amount is 2000 Taka or more, then decline it as card testing, and don't check any further rules.",
            }
        ],
    }
    assert client.post("/decide", json=_base_start(rules=rules)).status_code == 200

    bad_update = {
        "session_id": "S-1", "seq": 2, "type": "RULES_UPDATE",
        "ts": "2026-12-10T22:05:00+06:00", "received_at": "2026-12-10T22:05:00+06:00",
        "rules": {
            "version": "R-BAD",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": "R-X", "priority": 1, "enabled": True, "text": "nonsense unparseable text"}],
        },
    }
    r2 = client.post("/decide", json=bad_update)
    assert r2.status_code == 422 and r2.get_json() == {"error": "COMPILATION_FAILED"}

    # Duplicate returns same 422
    r2_dup = client.post("/decide", json=bad_update)
    assert r2_dup.status_code == 422 and r2_dup.get_json() == {"error": "COMPILATION_FAILED"}

    # seq=3 still runs under previous ruleset R-1!
    r3 = client.post("/decide", json=_transfer(seq=3, amount=2000)).get_json()
    assert r3["decision"] == "DECLINE" and r3["matched_rules"] == ["R-1"]


def test_operators_types_and_multi_rule_precedence():
    # Strict type checking: bool vs int, neq/not_in on missing, contains_any NFC + Bangla
    assert eval_condition({"fact": "counterparty.is_new", "op": "eq", "value": 1}, {"counterparty.is_new": True}) is False
    assert eval_condition({"fact": "counterparty.is_new", "op": "neq", "value": 1}, {"counterparty.is_new": True}) is False
    assert eval_condition({"fact": "f.last_memo", "op": "neq", "value": "x"}, {"f.last_memo": MISSING}) is False
    assert eval_condition({"not": {"fact": "f.last_memo", "op": "neq", "value": "x"}}, {"f.last_memo": MISSING}) is True
    assert eval_condition({"fact": "f.last_memo", "op": "not_in", "value": []}, {"f.last_memo": MISSING}) is False
    assert eval_condition({"fact": "f.last_memo", "op": "not_in", "value": []}, {"f.last_memo": "ok"}) is True
    assert eval_condition({"fact": "f.last_memo", "op": "in", "value": []}, {"f.last_memo": "ok"}) is False
    assert eval_condition({"all": []}, {}) is True
    assert eval_condition({"any": []}, {}) is False

    # NFC normalization + case-insensitivity + empty string element
    assert eval_condition(
        {"fact": "event.memo", "op": "contains_any", "value": ["বিকাশ"]},
        {},
        event={"memo": "Send via বিকাশ now"},
    ) is True
    assert eval_condition(
        {"fact": "event.memo", "op": "contains_any", "value": [""]},
        {},
        event={"memo": "anything"},
    ) is True

    # Multi-rule evaluation: priority tie-broken by id ascending code-point order, DECLINE > HOLD > APPROVE
    ruleset = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {"id": "R-B", "priority": 10, "enabled": True, "when": {"all": []}, "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True}, "stop": False},
            {"id": "R-A", "priority": 10, "enabled": True, "when": {"all": []}, "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False},
        ],
    }
    dec, reasons, matched, freeze = evaluate_ruleset(ruleset, {})
    assert dec == "DECLINE"
    assert matched == ["R-A", "R-B"]
    assert reasons == ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY"]
    assert freeze is True


def test_builtin_facts_and_tricky_features():
    t0 = datetime(2026, 12, 10, 22, 0, 0, tzinfo=DHAKA_TZ)
    t1 = datetime(2026, 12, 10, 22, 30, 0, tzinfo=DHAKA_TZ)  # exact 30m later (both ends included!)
    ev0 = _transfer(seq=2, amount=1000, ts=t0.isoformat(), memo="first")
    ev1 = _transfer(seq=3, amount=2500, ts=t1.isoformat(), first_seen="2026-12-08")
    history = [
        HistoryEntry(seq=2, ts=t0, type="TRANSFER", event=ev0, decision="APPROVE"),
    ]
    # out_sum_30m excludes current (1000), out_sum_30m_inc includes current (3500)
    assert compute_feature("f.out_sum_30m", ev1, t1, history) == 1000
    assert compute_feature("f.out_sum_30m_inc", ev1, t1, history) == 3500
    # senders_15m includes current (1), payers_60m excludes current (1)
    assert compute_feature("f.senders_15m", ev1, t1, history) == 1
    assert compute_feature("f.payers_60m", ev1, t1, history) == 1
    # first_seen_days: 2026-12-10 - 2026-12-08 = 2 days
    assert compute_builtin_fact("counterparty.first_seen_days", ev1, t1, {"A-1": 5000}, set(), {}) == 2
    assert compute_builtin_fact("txn.hour", ev1, t1, {"A-1": 5000}, set(), {}) == 22
    assert compute_builtin_fact("txn.amount_pct_of_monthly_avg", ev1, t1, {"A-1": 5000}, set(), {}) == 12

    # f.last_memo: if latest TRANSFER has no memo, must be MISSING even if earlier one had memo
    ev_no_memo = _transfer(seq=3, amount=500, ts=t1.isoformat(), memo=None)
    h2 = history + [HistoryEntry(seq=3, ts=t1, type="TRANSFER", event=ev_no_memo, decision="APPROVE")]
    t2 = datetime(2026, 12, 10, 22, 35, 0, tzinfo=DHAKA_TZ)
    ev2 = _transfer(seq=4, amount=500, ts=t2.isoformat())
    assert compute_feature("f.last_memo", ev2, t2, h2) is MISSING


def test_session_isolation_concurrent_nights():
    app = create_app()
    assert _post_event(app, _base_start(sid="N-1"))[0] == 200
    assert _post_event(app, _base_start(sid="N-2"))[0] == 200

    r1 = _post_event(app, _transfer(sid="N-1", seq=2, amount=4000))[1]
    r2 = _post_event(app, _transfer(sid="N-2", seq=2, amount=1000))[1]
    assert r1["balance_after"] == 6000
    assert r2["balance_after"] == 9000


def test_rush_hour_concurrency_same_account():
    app = create_app()
    assert _post_event(app, _base_start())[0] == 200
    seqs = list(range(2, 17))
    shuffled = list(reversed(seqs))
    with concurrent.futures.ThreadPoolExecutor(max_workers=15) as pool:
        futs = [pool.submit(_post_event, app, _transfer(seq=s, amount=1000)) for s in shuffled]
        results = {s: fut.result(timeout=5) for s, fut in zip(shuffled, futs)}

    for s in range(2, 12):
        assert results[s][1]["decision"] == "APPROVE"
        assert results[s][1]["balance_after"] == 10000 - (s - 1) * 1000
    for s in range(12, 17):
        assert results[s][1]["decision"] == "DECLINE"
        assert results[s][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
        assert results[s][1]["balance_after"] == 0

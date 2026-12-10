"""Interactive live simulation script for recording the Night Watch explanation video.

Usage:
  python scripts/demo_video.py
  python scripts/demo_video.py https://bytecity-ruet-ou8x.onrender.com
"""
from __future__ import annotations

import concurrent.futures
import json
import sys
import time
import uuid
from pathlib import Path

import httpx

BASE_URL = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "https://bytecity-ruet-ou8x.onrender.com"
NIGHT_0_FILE = Path(__file__).resolve().parents[2] / "problem_set" / "Night_Watch_Night_0.json"


def log_step(label: str, status: int, ms: float, body: dict) -> None:
    print(f"  [{label:24s}] HTTP {status} ({ms:6.1f} ms) -> {json.dumps(body, ensure_ascii=False)}")


def main() -> None:
    print(f"=== Night Watch Live Demo Simulation -> {BASE_URL} ===\n")
    with httpx.Client(base_url=BASE_URL, timeout=90.0) as client:
        # 1. Health check
        t0 = time.monotonic()
        h = client.get("/health")
        print(f"1) GET /health -> HTTP {h.status_code} ({(time.monotonic()-t0)*1000:.1f} ms) {h.text}\n")

        # 2. Night 0 Official Replay (with out-of-order [4, 3] wave)
        if NIGHT_0_FILE.exists():
            print("2) Replaying Official Night 0 (including OOO wave & mid-night RULES_UPDATE)...")
            data = json.loads(NIGHT_0_FILE.read_text(encoding="utf-8"))
            sid_n0 = f"DEMO-N0-{uuid.uuid4().hex[:5]}"
            deliveries = data["deliveries"]
            i = 0
            while i < len(deliveries):
                d = deliveries[i]
                if d.get("wave") == "ooo":
                    block = d.get("block")
                    wave = []
                    while i < len(deliveries) and deliveries[i].get("wave") == "ooo" and deliveries[i].get("block") == block:
                        ev = dict(deliveries[i]["event"])
                        ev["session_id"] = sid_n0
                        wave.append(ev)
                        i += 1
                    with concurrent.futures.ThreadPoolExecutor(max_workers=len(wave)) as pool:
                        futs = []
                        for idx, ev in enumerate(wave):
                            def _go(e=ev, delay=idx * 0.05):
                                if delay:
                                    time.sleep(delay)
                                ts0 = time.monotonic()
                                r = client.post("/decide", json=e)
                                return e["seq"], r.status_code, (time.monotonic() - ts0) * 1000, r.json()
                            futs.append(pool.submit(_go))
                        for f in futs:
                            seq, st, dt, b = f.result(timeout=15)
                            log_step(f"N0 seq={seq} (ooo)", st, dt, b)
                else:
                    ev = dict(d["event"])
                    ev["session_id"] = sid_n0
                    ts0 = time.monotonic()
                    r = client.post("/decide", json=ev)
                    log_step(f"N0 seq={ev['seq']} ({ev['type']})", r.status_code, (time.monotonic() - ts0) * 1000, r.json())
                    i += 1

        # 3. Bangla + English Mixed Scam + Ledger Freeze + Verdict + Gap Timeout Demo
        print("\n3) Running Bangla+English Mixed Memo, Freeze, Verdict & Gap Timeout Demo...")
        sid = f"DEMO-MIX-{uuid.uuid4().hex[:5]}"
        cust = {"id": "C-201", "segment": "ELDERLY", "age_band": "60+", "account_age_days": 900, "last_active_days": 3, "avg_monthly_out": 15000, "home_geo": "Rajshahi"}

        def send(lbl: str, ev: dict):
            ts0 = time.monotonic()
            r = client.post("/decide", json=ev)
            log_step(lbl, r.status_code, (time.monotonic() - ts0) * 1000, r.json())

        send("SESSION_START", {
            "session_id": sid, "seq": 1, "type": "SESSION_START",
            "ts": "2026-12-10T22:00:00+06:00", "received_at": "2026-12-10T22:00:00+06:00",
            "config": {
                "night_start": "2026-12-10T22:00:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 3, "gap_timeout_ms": 1500,
                "accounts": [{"account_id": "A-201", "customer_id": "C-201", "balance": 80000}],
                "rules": {
                    "version": "R-DEMO",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [
                        {
                            "id": "R-MIXED-SCAM", "priority": 10, "enabled": True,
                            "text": "If the customer segment is elderly customers and the memo contains any of these, ignoring case: \"জরুরি tk\", \"বিকাশ\", \"lottery\", then hold it for the analysts as social engineering scam, and keep checking the rest.",
                        },
                        {
                            "id": "R-LIMIT-FREEZE", "priority": 20, "enabled": True,
                            "text": "If the amount is 50000 Taka or more, then decline it as an account takeover, freeze the account, and don't check any further rules.",
                        },
                    ],
                },
            },
        })

        send("MIXED MEMO HOLD", {
            "session_id": sid, "seq": 2, "type": "TRANSFER",
            "ts": "2026-12-10T22:02:00+06:00", "received_at": "2026-12-10T22:02:01+06:00",
            "customer": cust, "account_id": "A-201", "amount": 25000, "rail": "NPSB",
            "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": "X-91", "bank": "EBL", "name": "Unknown", "first_seen": None},
            "memo": "vai জরুুরি TK lagbe দ্রুত বিকাশ koren",
        })

        send("VERDICT FRAUD (refund)", {
            "session_id": sid, "seq": 3, "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T22:03:00+06:00", "received_at": "2026-12-10T22:03:00+06:00",
            "ref_seq": 2, "verdict": "FRAUD",
        })

        send("BIG TX -> FREEZE", {
            "session_id": sid, "seq": 4, "type": "TRANSFER",
            "ts": "2026-12-10T22:04:00+06:00", "received_at": "2026-12-10T22:04:00+06:00",
            "customer": cust, "account_id": "A-201", "amount": 55000, "rail": "RTGS",
            "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": "X-92", "bank": "DBBL", "name": "Test", "first_seen": None},
            "memo": "normal business",
        })

        send("SALARY ON FROZEN", {
            "session_id": sid, "seq": 5, "type": "SALARY_CREDIT",
            "ts": "2026-12-10T22:05:00+06:00", "received_at": "2026-12-10T22:05:00+06:00",
            "customer": cust, "account_id": "A-201", "amount": 10000, "source": "Pension",
        })

        send("SESSION_END", {
            "session_id": sid, "seq": 6, "type": "SESSION_END",
            "ts": "2026-12-10T22:10:00+06:00", "received_at": "2026-12-10T22:10:00+06:00",
        })

    print(f"\nDone! Refresh {BASE_URL}/ in your browser to see all sessions, balances, and latencies.")


if __name__ == "__main__":
    main()

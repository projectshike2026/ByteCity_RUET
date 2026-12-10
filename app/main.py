from __future__ import annotations

import json
import logging
import time
from flask import Flask, Response, request

from app.compiler import cache_size
from app.config import load_settings
from app.session import SessionManager
from app.validation import ValidationError, validate_event

logging.basicConfig(
    level=getattr(logging, load_settings().log_level, logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("night_watch.main")

_MONITOR_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Night Watch · Live Monitor</title>
<style>
  body { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; background:#0f1117; color:#e6edf3; margin:0; padding:20px; }
  h1 { margin:0 0 6px; font-size:20px; color:#58a6ff; }
  .sub { color:#8b949e; font-size:12px; margin-bottom:16px; }
  .cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:10px; margin-bottom:18px; }
  .card { background:#161b22; border:1px solid #30363d; border-radius:8px; padding:12px; }
  .label { font-size:11px; color:#8b949e; text-transform:uppercase; }
  .val { font-size:20px; font-weight:700; margin-top:4px; color:#3fb950; }
  h2 { font-size:14px; color:#c9d1d9; margin:18px 0 8px; }
  table { width:100%; border-collapse:collapse; background:#161b22; border:1px solid #30363d; font-size:12px; }
  th, td { padding:7px 10px; border-bottom:1px solid #21262d; text-align:left; }
  th { color:#8b949e; background:#1c2128; }
  .ok { color:#3fb950; } .hold { color:#d29922; } .dec { color:#f85149; } .err { color:#ff7b72; }
  .pill { display:inline-block; padding:2px 6px; border-radius:4px; background:#21262d; font-size:11px; }
</style>
</head>
<body>
  <h1>NIGHT WATCH · Live Engine & Bank Ledger</h1>
  <div class="sub">Endpoints: <code>GET /health</code> · <code>POST /decide</code> · Auto-refresh every 2s</div>
  <div class="cards">
    <div class="card"><div class="label">Health</div><div class="val" id="c-health">OK</div></div>
    <div class="card"><div class="label">Sessions (Nights)</div><div class="val" id="c-sess">0</div></div>
    <div class="card"><div class="label">Recent Requests</div><div class="val" id="c-reqs">0</div></div>
    <div class="card"><div class="label">Cached Rules</div><div class="val" id="c-cache">0</div></div>
  </div>
  <h2>Active Sessions & Bank Balances (Track Record)</h2>
  <table><thead><tr><th>Session</th><th>Ruleset</th><th>Next Seq</th><th>Processed</th><th>Balances (Tk)</th><th>Frozen</th><th>Open Holds</th><th>Confirmed Fraud</th></tr></thead><tbody id="tb-sess"></tbody></table>
  <h2>Recent /decide Requests & Latencies</h2>
  <table><thead><tr><th>Time</th><th>Session</th><th>Seq</th><th>Type</th><th>HTTP</th><th>Decision</th><th>Reasons</th><th>Balance After</th><th>Latency</th></tr></thead><tbody id="tb-reqs"></tbody></table>
<script>
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function refresh() {
  try {
    const r = await fetch('/api/monitor');
    const d = await r.json();
    document.getElementById('c-sess').textContent = d.total_sessions;
    document.getElementById('c-reqs').textContent = d.recent_requests.length;
    document.getElementById('c-cache').textContent = d.cached_rules;
    const sb = document.getElementById('tb-sess');
    sb.innerHTML = d.sessions.map(s => `<tr>
      <td>${esc(s.session_id)}</td><td>${esc(s.ruleset_version||'-')}</td><td>${esc(s.next_seq)}</td><td>${esc(s.processed_count)}</td>
      <td>${Object.entries(s.accounts).map(([k,v])=>`<span class="pill">${esc(k)}: ${esc(v)}</span>`).join(' ')}</td>
      <td>${s.frozen_accounts.map(esc).join(', ')||'-'}</td>
      <td>${Object.entries(s.open_holds).map(([k,v])=>`#${esc(k)}:${esc(v)}`).join(', ')||'-'}</td>
      <td>${s.confirmed_fraud_payees.map(esc).join(', ')||'-'}</td>
    </tr>`).join('') || '<tr><td colspan="8">No sessions yet</td></tr>';
    const rb = document.getElementById('tb-reqs');
    rb.innerHTML = d.recent_requests.map(x => {
      const cls = x.decision==='APPROVE'||x.decision==='ACK' ? 'ok' : (x.decision==='HOLD'?'hold':(x.status>=400?'err':'dec'));
      return `<tr>
        <td>${esc(x.at)}</td><td>${esc(x.session_id||'-')}</td><td>${esc(x.seq??'-')}</td><td>${esc(x.type||'-')}</td>
        <td>${esc(x.status)}</td><td class="${cls}">${esc(x.decision||x.error||'-')}</td>
        <td>${(x.reason_codes||[]).map(esc).join(', ')||'-'}</td><td>${esc(x.balance_after??'-')}</td>
        <td><b>${esc(x.latency_ms)} ms</b></td>
      </tr>`;
    }).join('') || '<tr><td colspan="9">No requests yet</td></tr>';
  } catch (e) {}
}
refresh();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""


def _json_response(body: dict, status: int = 200) -> Response:
    return Response(
        json.dumps(body, ensure_ascii=False, separators=(",", ":")),
        status=status,
        mimetype="application/json",
    )


def create_app() -> Flask:
    app = Flask(__name__, static_folder=None)
    app.url_map.strict_slashes = False
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
    manager = SessionManager()
    app.extensions["session_manager"] = manager

    @app.get("/")
    def monitor_page():
        return Response(_MONITOR_HTML, status=200, mimetype="text/html")

    @app.get("/api/monitor")
    def monitor_api():
        snap = manager.monitor_snapshot()
        snap["cached_rules"] = cache_size()
        return _json_response(snap, 200)

    @app.route("/health", methods=["GET", "HEAD"])
    def health():
        return _json_response({"status": "ok"}, 200)

    @app.post("/decide")
    def decide():
        t0 = time.monotonic()
        payload = None
        status = 500
        body: dict = {}
        try:
            raw = request.get_data(cache=False)
            if not raw:
                status, body = 400, {"error": "MALFORMED_JSON"}
                return _json_response(body, status)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                status, body = 400, {"error": "MALFORMED_JSON"}
                return _json_response(body, status)

            try:
                ts = validate_event(payload)
            except ValidationError as err:
                status, body = err.status, {"error": err.code}
                return _json_response(body, status)

            status, body = manager.handle_event(payload, ts)
            return _json_response(body, status)
        finally:
            dt_ms = round((time.monotonic() - t0) * 1000.0, 2)
            ev_dict = payload if isinstance(payload, dict) else {}
            manager.record_telemetry({
                "at": time.strftime("%H:%M:%S"),
                "session_id": ev_dict.get("session_id"),
                "seq": ev_dict.get("seq"),
                "type": ev_dict.get("type"),
                "status": status,
                "decision": body.get("decision"),
                "error": body.get("error"),
                "reason_codes": body.get("reason_codes"),
                "balance_after": body.get("balance_after"),
                "latency_ms": dt_ms,
            })

    @app.errorhandler(404)
    def handle_404(_exc):
        return _json_response({"error": "NOT_FOUND"}, 404)

    @app.errorhandler(405)
    def handle_405(_exc):
        return _json_response({"error": "METHOD_NOT_ALLOWED"}, 405)

    @app.errorhandler(413)
    def handle_413(_exc):
        return _json_response({"error": "PAYLOAD_TOO_LARGE"}, 413)

    @app.errorhandler(Exception)
    def handle_unexpected(exc: Exception):
        log.exception("Unhandled exception in /decide: %s", exc)
        return _json_response({"error": "INTERNAL_ERROR"}, 500)

    return app


app = create_app()

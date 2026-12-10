from __future__ import annotations

import json
import logging
from flask import Flask, Response, request

from app.config import load_settings
from app.session import SessionManager
from app.validation import ValidationError, validate_event

logging.basicConfig(
    level=getattr(logging, load_settings().log_level, logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("night_watch.main")


def _json_response(body: dict, status: int = 200) -> Response:
    return Response(
        json.dumps(body, ensure_ascii=False, separators=(",", ":")),
        status=status,
        mimetype="application/json",
    )


def create_app() -> Flask:
    app = Flask(__name__, static_folder=None)
    app.url_map.strict_slashes = False
    manager = SessionManager()
    app.extensions["session_manager"] = manager

    @app.route("/health", methods=["GET", "HEAD"])
    def health():
        return _json_response({"status": "ok"}, 200)

    @app.post("/decide")
    def decide():
        raw = request.get_data(cache=False)
        if not raw:
            return _json_response({"error": "MALFORMED_JSON"}, 400)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return _json_response({"error": "MALFORMED_JSON"}, 400)

        try:
            ts = validate_event(payload)
        except ValidationError as err:
            return _json_response({"error": err.code}, err.status)

        status, body = manager.handle_event(payload, ts)
        return _json_response(body, status)

    @app.errorhandler(Exception)
    def handle_unexpected(exc: Exception):
        log.exception("Unhandled exception in /decide: %s", exc)
        return _json_response({"error": "INTERNAL_ERROR"}, 500)

    return app


app = create_app()

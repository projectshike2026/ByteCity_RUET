from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from app.constants import (
    AGE_BANDS,
    ENTRY_MODES,
    EVENT_TYPES,
    MONEY_TYPES,
    RAILS,
    SEGMENTS,
    VERDICTS,
)

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ValidationError(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


def is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def parse_ts(val: Any) -> datetime:
    if not isinstance(val, str) or not _TS_RE.match(val):
        raise ValidationError(400, "INVALID_FIELD")
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError(400, "INVALID_FIELD") from exc


def parse_date(val: Any) -> date:
    if not isinstance(val, str) or not _DATE_RE.match(val):
        raise ValidationError(400, "INVALID_FIELD")
    try:
        return date.fromisoformat(val)
    except ValueError as exc:
        raise ValidationError(400, "INVALID_FIELD") from exc


def _req(obj: dict[str, Any], key: str) -> Any:
    if key not in obj or obj[key] is None:
        raise ValidationError(400, "MISSING_FIELD")
    return obj[key]


def _req_str(obj: dict[str, Any], key: str, allow_empty: bool = True) -> str:
    val = _req(obj, key)
    if not isinstance(val, str) or (not allow_empty and val == ""):
        raise ValidationError(400, "INVALID_FIELD")
    return val


def _req_int(obj: dict[str, Any], key: str, min_val: int | None = None) -> int:
    val = _req(obj, key)
    if not is_strict_int(val):
        raise ValidationError(400, "INVALID_FIELD")
    if min_val is not None and val < min_val:
        raise ValidationError(400, "INVALID_FIELD")
    return val


def _req_dict(obj: dict[str, Any], key: str) -> dict[str, Any]:
    val = _req(obj, key)
    if not isinstance(val, dict):
        raise ValidationError(400, "INVALID_FIELD")
    return val


def _validate_customer(event: dict[str, Any]) -> None:
    cust = _req_dict(event, "customer")
    _req_str(cust, "id", allow_empty=False)
    seg = _req_str(cust, "segment")
    if seg not in SEGMENTS:
        raise ValidationError(400, "INVALID_FIELD")
    age = _req_str(cust, "age_band")
    if age not in AGE_BANDS:
        raise ValidationError(400, "INVALID_FIELD")
    _req_int(cust, "account_age_days", min_val=0)
    _req_int(cust, "last_active_days", min_val=0)
    _req_int(cust, "avg_monthly_out", min_val=0)
    _req_str(cust, "home_geo")


def _validate_memo(event: dict[str, Any]) -> None:
    if "memo" in event and event["memo"] is not None and not isinstance(event["memo"], str):
        raise ValidationError(400, "INVALID_FIELD")


def validate_event(event: Any) -> datetime:
    """Validate an incoming /decide JSON object. Returns parsed `ts`. Raises ValidationError."""
    if not isinstance(event, dict):
        raise ValidationError(400, "MALFORMED_JSON")

    _req_str(event, "session_id", allow_empty=False)
    seq = _req_int(event, "seq", min_val=1)
    ev_type = _req(event, "type")
    if not isinstance(ev_type, str):
        raise ValidationError(400, "INVALID_FIELD")
    if ev_type not in EVENT_TYPES:
        raise ValidationError(400, "UNKNOWN_TYPE")

    ts = parse_ts(_req(event, "ts"))
    parse_ts(_req(event, "received_at"))

    if ev_type == "SESSION_START":
        if seq != 1:
            raise ValidationError(400, "INVALID_FIELD")
        cfg = _req_dict(event, "config")
        parse_ts(_req(cfg, "night_start"))
        parse_ts(_req(cfg, "night_end"))
        _req_int(cfg, "hold_capacity_per_hour", min_val=0)
        _req_int(cfg, "gap_timeout_ms", min_val=1)
        accts = _req(cfg, "accounts")
        if not isinstance(accts, list):
            raise ValidationError(400, "INVALID_FIELD")
        for acc in accts:
            if not isinstance(acc, dict):
                raise ValidationError(400, "INVALID_FIELD")
            _req_str(acc, "account_id")
            _req_str(acc, "customer_id")
            _req_int(acc, "balance", min_val=0)
        _req_dict(cfg, "rules")
        return ts

    if ev_type == "SESSION_END":
        return ts

    if ev_type == "RULES_UPDATE":
        _req_dict(event, "rules")
        return ts

    if ev_type == "ANALYST_VERDICT":
        _req_int(event, "ref_seq", min_val=1)
        verdict = _req_str(event, "verdict")
        if verdict not in VERDICTS:
            raise ValidationError(400, "INVALID_FIELD")
        return ts

    # Remaining activity and money events all carry `customer`
    _validate_customer(event)

    if ev_type == "SIM_SWAP":
        return ts

    if ev_type == "LOGIN":
        _req_str(event, "device_id")
        _req_str(event, "geo")
        success = _req(event, "success")
        if not isinstance(success, bool):
            raise ValidationError(400, "INVALID_FIELD")
        return ts

    if ev_type == "DEVICE_CHANGE":
        _req_str(event, "old_device_id")
        _req_str(event, "new_device_id")
        return ts

    if ev_type == "PASSWORD_RESET":
        _req_str(event, "device_id")
        _req_str(event, "method")
        return ts

    if ev_type == "BENEFICIARY_ADD":
        ben = _req_dict(event, "beneficiary")
        _req_str(ben, "account_id")
        _req_str(ben, "bank")
        _req_str(ben, "name")
        return ts

    if ev_type in MONEY_TYPES:
        _req_str(event, "account_id", allow_empty=False)
        _req_int(event, "amount", min_val=1)

    if ev_type == "TRANSFER":
        rail = _req_str(event, "rail")
        if rail not in RAILS:
            raise ValidationError(400, "INVALID_FIELD")
        _req_str(event, "device_id")
        _req_str(event, "geo")
        cp = _req_dict(event, "counterparty")
        _req_str(cp, "account_id")
        _req_str(cp, "bank")
        _req_str(cp, "name")
        if "first_seen" not in cp:
            raise ValidationError(400, "MISSING_FIELD")
        if cp["first_seen"] is not None:
            parse_date(cp["first_seen"])
        _validate_memo(event)
        return ts

    if ev_type == "MFS_CASHOUT":
        _req_str(event, "agent_id")
        _req_str(event, "geo")
        _validate_memo(event)
        return ts

    if ev_type == "CARD_TXN":
        _req_str(event, "card_id")
        merchant = _req_dict(event, "merchant")
        _req_str(merchant, "id")
        _req_str(merchant, "category")
        _req_str(merchant, "country")
        mode = _req_str(event, "entry_mode")
        if mode not in ENTRY_MODES:
            raise ValidationError(400, "INVALID_FIELD")
        return ts

    if ev_type == "BILL_PAY":
        _req_str(event, "biller_category")
        return ts

    if ev_type == "SALARY_CREDIT":
        _req_str(event, "source")
        return ts

    if ev_type == "REMITTANCE_IN":
        _req_str(event, "source_country")
        return ts

    return ts

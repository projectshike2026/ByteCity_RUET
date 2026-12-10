from __future__ import annotations

import os
from dataclasses import dataclass

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass


def _list(*names: str) -> list[str]:
    out: list[str] = []
    for name in names:
        for part in os.getenv(name, "").split(","):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return out


@dataclass(frozen=True)
class Settings:
    port: int
    log_level: str
    ai_provider_order: list[str]
    groq_keys: list[str]
    groq_model: str
    gemini_keys: list[str]
    gemini_model: str
    openai_keys: list[str]
    openai_base_url: str
    openai_model: str
    ai_timeout_s: float


def load_settings() -> Settings:
    try:
        port = int(os.getenv("PORT", "8000"))
    except ValueError:
        port = 8000
    try:
        ai_timeout_s = float(os.getenv("AI_TIMEOUT_S", "4.8"))
    except ValueError:
        ai_timeout_s = 4.8

    providers = [p.lower() for p in _list("AI_PROVIDER_ORDER")]
    if not providers:
        providers = ["groq", "gemini", "openai"]

    return Settings(
        port=port,
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        ai_provider_order=providers,
        groq_keys=_list("GROQ_API_KEYS", "GROQ_API_KEY"),
        groq_model=os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip(),
        gemini_keys=_list("GEMINI_API_KEYS", "GEMINI_API_KEY", "GOOGLE_API_KEY"),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-3-flash-preview").strip(),
        openai_keys=_list("OPENAI_COMPAT_API_KEYS", "OPENAI_COMPAT_API_KEY", "OPENAI_API_KEY"),
        openai_base_url=os.getenv("OPENAI_COMPAT_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/"),
        openai_model=os.getenv("OPENAI_COMPAT_MODEL", "gpt-4o-mini").strip(),
        ai_timeout_s=ai_timeout_s,
    )

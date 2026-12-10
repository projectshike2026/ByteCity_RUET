# Night Watch — Byte City AI Hackathon (RUET CSE Fest 2K27)

Real-time fraud rule engine API for **Mission 01 (Night Watch)**.

## Tech Stack
- **Language / Runtime:** Python 3.12+
- **Web Framework:** Flask + Gunicorn (`--workers 1 --threads 64`)
- **HTTP Client:** `httpx` (for LLM rule compilation)
- **Testing:** `pytest`

## Architecture
- `GET /` & `GET /api/monitor`: Lightweight read-only live monitor showing per-session bank balances, holds, freezes, and request latencies.
- `GET /health`: Dependency-free readiness probe returning `{"status": "ok"}`.
- `POST /decide`:
  - `app/validation.py`: Strict schema, type (`bool` vs `int`), enum, and timestamp validation (`400` errors do not consume `seq`).
  - `app/session.py`: Per-`session_id` isolated state machine with `threading.Condition` sequence ordering, `gap_timeout_ms` (`1500 ms`) out-of-order buffering, `STALE_SEQ` (`409`), idempotent duplicate replay, `PAYLOAD_MISMATCH` (`409`), and full bank ledger pipeline (credits, account freezes, available balance reservations, hourly Dhaka hold capacity, analyst verdicts).
  - `app/facts.py`: All 8 built-in facts and 49 windowed/distinct/aggregate features in Dhaka time (`UTC+06:00`).
  - `app/evaluator.py`: Strict JSON-typed rule evaluator (`eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `contains_any` with Unicode NFC + case-folding, `is_missing`, `all`, `any`, `not`).
  - `app/compiler.py`: Hybrid natural-English rule compiler with Round-Robin load balancing + cooldown circuit breaker across Groq (`openai/gpt-oss-120b` / `openai/gpt-oss-20b`), Google Gemini (`gemini-3-flash-preview`), and OpenAI-compatible endpoints, strict AST validation, singleflight text caching, and deterministic offline parser fallback.

## Setup & Run Locally
```bash
python -m venv .venv
# Windows: .venv\Scripts\Activate.ps1
# Linux/Mac: source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env   # Optional: add GROQ_API_KEYS or GEMINI_API_KEYS
python run_local.py
```

## Run Tests
```bash
pytest -v
```

## AI Tools Used
- **Antigravity (Google Deepmind AI coding assistant):** Used for architecture design, implementation, and test verification.
- **LLM Rule Compiler (optional runtime via env):** Round-Robin load balancer across Groq (`openai/gpt-oss-120b` / `openai/gpt-oss-20b`), Google Gemini (`gemini-3-flash-preview`), and Cloudflare Workers AI / OpenAI-compatible endpoints (`@cf/openai/gpt-oss-120b`) for compiling natural-English rulesets into exact rule ASTs.

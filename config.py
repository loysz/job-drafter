"""Configuration loader for the IT Executive job drafter CLI.

Settings are loaded from `.env` in the workspace root via `python-dotenv`,
with sensible defaults tailored for entry-to-mid level IT Executive roles
in Selangor / Kuala Lumpur / Cyberjaya / Shah Alam / Rawang / Petaling Jaya.

To change the Gemini model:
  1. Preferred: set `GEMINI_MODEL=<model_name>` in your `.env` file.
  2. Or update `DEFAULT_GEMINI_MODEL` below.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv, set_key

BASE_DIR = Path(__file__).resolve().parent

PLACEHOLDER_API_KEY = "your_gemini_api_key_here"
PLACEHOLDER_SERPAPI_KEY = "your_serpapi_key_here"
PLACEHOLDER_SHEET_ID = "your_google_sheet_id_here"

# Default fast, balanced Gemini model supported by google-genai >= 3.8.0.
# Alternatives you can set via GEMINI_MODEL in .env:
#   - "gemini-3.5-flash-lite" (lowest cost, fastest for high throughput)
#   - "gemini-4-neon"         (deeper reasoning, higher cost)
DEFAULT_GEMINI_MODEL = "gemini-helium"
FALLBACK_GEMINI_MODEL = "gemini-3.5-flash-lite"

DEFAULT_RESUME_FILENAME = "resume.pdf"

# Glassdoor does not support Country.MALAYSIA in python-jobspy 1.5.0.
# MauKerja is handled natively via public search cards (HTTP 200).
DEFAULT_SITES = ["indeed", "linkedin", "maukerja"]

DEFAULT_SEARCH_TERMS = [
    "IT Executive",
    "IT Support Executive",
    "IT Officer",
    "IT Support Engineer",
    "Junior System Administrator",
    "Desktop Support Executive",
]

DEFAULT_LOCATIONS = [
    "Selangor, Malaysia",
    "Kuala Lumpur, Malaysia",
    "Cyberjaya, Malaysia",
    "Shah Alam, Malaysia",
]

DEFAULT_EXCLUDED_TITLE_KEYWORDS = [
    "Senior",
    "Sr",
    "VP",
    "Lead",
    "Manager",
    "Head",
    "Director",
    "Principal",
    "Architect",
    "Intern",
    "Internship",
]


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "y", "on"}:
        return True
    if value in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _env_list(name: str, default: list[str]) -> list[str]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return list(default)
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return items if items else list(default)


def _env_proxies(name: str) -> list[str]:
    """Parse optional proxy URLs separated by commas, semicolons, or newlines."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return []
    items: list[str] = []
    for chunk in raw.replace("\r", "\n").split("\n"):
        for part in chunk.replace(";", ",").split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    return items


def _env_locations(name: str, default: list[str]) -> list[str]:
    """Parse LOCATIONS safely without breaking values like `Selangor, Malaysia`."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return list(default)

    if ";" in raw:
        items = [item.strip() for item in raw.split(";") if item.strip()]
        return items if items else list(default)

    tokens = [tok.strip() for tok in raw.split(",") if tok.strip()]
    if not tokens:
        return list(default)

    # Re-pair `<City>, Malaysia` when commas were used as the outer delimiter.
    merged: list[str] = []
    idx = 0
    while idx < len(tokens):
        current = tokens[idx]
        if (
            idx + 1 < len(tokens)
            and tokens[idx + 1].lower() == "malaysia"
            and current.lower() != "malaysia"
        ):
            merged.append(f"{current}, Malaysia")
            idx += 2
            continue
        merged.append(current)
        idx += 1

    # Self-heal legacy UI comma-split artifact where `Selangor, Malaysia` became bare `Malaysia`.
    has_other_city = any(item.lower() != "malaysia" for item in merged)
    healed: list[str] = []
    for item in merged:
        candidate = (
            "Selangor, Malaysia"
            if item.lower() == "malaysia" and has_other_city
            else item
        )
        if candidate not in healed:
            healed.append(candidate)

    return healed if healed else list(default)


def _resolve_path(env_name: str, default_relative: str) -> Path:
    raw = os.getenv(env_name)
    target = Path(raw.strip()) if raw and raw.strip() else Path(default_relative)
    if target.is_absolute():
        return target
    return (BASE_DIR / target).resolve()


@dataclass(frozen=True)
class Settings:
    """Typed application settings loaded from environment / `.env`."""

    gemini_api_key: str
    gemini_model: str
    sender_name: str
    serpapi_key: str

    min_score: int
    max_drafts: int

    hours_old: int
    results_per_query: int
    country_indeed: str
    linkedin_fetch_description: bool
    scrape_delay_seconds: float

    gemini_delay_seconds: float
    gemini_max_retries: int
    gemini_timeout_seconds: float

    resume_path: Path
    db_path: Path
    credentials_path: Path
    token_path: Path
    manual_apply_csv: Path
    dry_run_preview_md: Path
    log_path: Path

    sites: list[str] = field(default_factory=lambda: list(DEFAULT_SITES))
    search_terms: list[str] = field(default_factory=lambda: list(DEFAULT_SEARCH_TERMS))
    locations: list[str] = field(default_factory=lambda: list(DEFAULT_LOCATIONS))
    excluded_title_keywords: list[str] = field(
        default_factory=lambda: list(DEFAULT_EXCLUDED_TITLE_KEYWORDS)
    )
    proxies: list[str] = field(default_factory=list)
    resume_text_env: str = ""
    google_sheet_id: str = ""
    google_service_account_json: str = ""
    max_evaluations: int = 25
    gmail_token_json_env: str = ""
    resume_pdf_b64: str = ""
    resume_filename_env: str = ""
    serpapi_max_queries: int = 3


def _resolve_resume_path() -> Path:
    """Resolve resume PDF path from RESUME_FILE, `resume.pdf`, or newest root PDF."""
    raw = os.getenv("RESUME_FILE")
    if raw and raw.strip():
        return _resolve_path("RESUME_FILE", DEFAULT_RESUME_FILENAME)

    default_path = (BASE_DIR / DEFAULT_RESUME_FILENAME).resolve()
    if default_path.is_file():
        return default_path

    pdfs = sorted(
        BASE_DIR.glob("*.pdf"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if pdfs:
        return pdfs[0].resolve()

    return default_path


def is_placeholder_api_key(value: str | None) -> bool:
    """Return True if `value` is empty or the `.env.example` placeholder token."""
    cleaned = (value or "").strip()
    return not cleaned or cleaned.lower() == PLACEHOLDER_API_KEY


def load_settings(
    env_path: Path | None = None,
    *,
    override: bool = False,
) -> Settings:
    """Load settings from `.env` (if present) and environment variables."""
    target_env = env_path if env_path is not None else BASE_DIR / ".env"
    load_dotenv(dotenv_path=target_env, override=override, encoding="utf-8")

    raw_api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    api_key = "" if is_placeholder_api_key(raw_api_key) else raw_api_key
    raw_serpapi_key = (os.getenv("SERPAPI_KEY") or "").strip()
    serpapi_key = (
        ""
        if not raw_serpapi_key or raw_serpapi_key.lower() == PLACEHOLDER_SERPAPI_KEY
        else raw_serpapi_key
    )
    raw_sheet_id = (os.getenv("GOOGLE_SHEET_ID") or "").strip()
    google_sheet_id = (
        ""
        if not raw_sheet_id or raw_sheet_id.lower() == PLACEHOLDER_SHEET_ID
        else raw_sheet_id
    )

    return Settings(
        gemini_api_key=api_key,
        gemini_model=(os.getenv("GEMINI_MODEL") or "").strip() or DEFAULT_GEMINI_MODEL,
        sender_name=(os.getenv("SENDER_NAME") or "").strip(),
        serpapi_key=serpapi_key,
        min_score=_env_int("MIN_SCORE", 7),
        max_drafts=_env_int("MAX_DRAFTS", 10),
        hours_old=_env_int("HOURS_OLD", 72),
        results_per_query=_env_int("RESULTS_PER_QUERY", 15),
        country_indeed=(os.getenv("COUNTRY_INDEED") or "").strip() or "Malaysia",
        linkedin_fetch_description=_env_bool("LINKEDIN_FETCH_DESCRIPTION", True),
        scrape_delay_seconds=_env_float("SCRAPE_DELAY_SECONDS", 2.5),
        gemini_delay_seconds=_env_float("GEMINI_DELAY_SECONDS", 1.0),
        gemini_max_retries=_env_int("GEMINI_MAX_RETRIES", 4),
        gemini_timeout_seconds=_env_float("GEMINI_TIMEOUT_SECONDS", 60.0),
        resume_path=_resolve_resume_path(),
        db_path=_resolve_path("DB_FILE", "jobs.db"),
        credentials_path=_resolve_path("GMAIL_CREDENTIALS_FILE", "credentials.json"),
        token_path=_resolve_path("GMAIL_TOKEN_FILE", "token.json"),
        manual_apply_csv=_resolve_path("MANUAL_APPLY_CSV", "manual_apply.csv"),
        dry_run_preview_md=_resolve_path("DRY_RUN_PREVIEW_FILE", "dry_run_preview.md"),
        log_path=_resolve_path("LOG_FILE", "app.log"),
        sites=_env_list("JOB_SITES", DEFAULT_SITES),
        search_terms=_env_list("SEARCH_TERMS", DEFAULT_SEARCH_TERMS),
        locations=_env_locations("LOCATIONS", DEFAULT_LOCATIONS),
        excluded_title_keywords=_env_list(
            "EXCLUDED_TITLE_KEYWORDS", DEFAULT_EXCLUDED_TITLE_KEYWORDS
        ),
        proxies=_env_proxies("PROXIES"),
        resume_text_env=(os.getenv("RESUME_TEXT") or "").strip(),
        google_sheet_id=google_sheet_id,
        google_service_account_json=(
            os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON") or ""
        ).strip(),
        max_evaluations=_env_int("MAX_EVALUATIONS", 25),
        gmail_token_json_env=(os.getenv("GMAIL_TOKEN_JSON") or "").strip(),
        resume_pdf_b64=(os.getenv("RESUME_PDF_B64") or "").strip(),
        resume_filename_env=(os.getenv("RESUME_FILENAME") or "").strip(),
        serpapi_max_queries=max(1, _env_int("SERPAPI_MAX_QUERIES", 3)),
    )


def save_env_updates(
    updates: dict[str, str],
    env_path: Path | None = None,
) -> Settings:
    """Persist key/value settings into `.env` (UTF-8) and return reloaded `Settings`."""
    target_env = env_path if env_path is not None else BASE_DIR / ".env"
    if not target_env.is_file():
        example_env = BASE_DIR / ".env.example"
        target_env.parent.mkdir(parents=True, exist_ok=True)
        if example_env.is_file():
            target_env.write_text(
                example_env.read_text(encoding="utf-8"), encoding="utf-8"
            )
        else:
            target_env.write_text("", encoding="utf-8")

    for key, value in updates.items():
        set_key(str(target_env), key, str(value), quote_mode="never", encoding="utf-8")

    return load_settings(target_env, override=True)

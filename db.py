"""SQLite persistence and deduplication layer (`jobs.db`).

Tracks each discovered job across the pipeline statuses:
  - `scraped`      : Newly ingested or awaiting draft creation (e.g., after --dry-run)
  - `skipped`      : Excluded by title filter or scored below MIN_SCORE
  - `manual_apply` : Met MIN_SCORE but no valid HR email found; queued in manual_apply.csv
  - `drafted`      : Met MIN_SCORE with valid HR email; Gmail draft created
  - `error`        : Failed during Gemini evaluation or Gmail draft creation

Jobs are deduplicated on BOTH:
  1. Normalized job URL (tracking params stripped; job ID params like `jk` preserved)
  2. SHA-256 hash of `(company.lower(), title.lower())` (whitespace-collapsed)
"""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

VALID_STATUSES = ("scraped", "skipped", "manual_apply", "drafted", "error")

_TRACKING_PARAM_PREFIXES = ("utm_", "mc_")
_TRACKING_PARAMS = frozenset(
    {
        "trackingid",
        "refid",
        "trk",
        "from",
        "vjs",
        "fccid",
        "tk",
        "advn",
        "xpse",
        "xkcb",
        "position",
        "pagenum",
        "ebp",
        "gclid",
        "fbclid",
        "ref",
        "source",
        "sp",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _collapse_lower(value: str | None) -> str:
    return " ".join((value or "").strip().lower().split())


def compute_company_title_hash(company: str | None, title: str | None) -> str:
    """Compute a stable SHA-256 hash of normalized `(company.lower(), title.lower())`."""
    payload = f"{_collapse_lower(company)}|{_collapse_lower(title)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_job_url(url: str | None, fallback_hash: str = "") -> str:
    """Normalize a job URL while preserving job-identifying query parameters.

    Indeed (`?jk=...`) and Glassdoor (`?jobListingId=...`) identify listings via
    query parameters, so only known tracking parameters are removed.
    """
    raw = (url or "").strip()
    if not raw:
        token = fallback_hash or hashlib.sha256(b"missing-url").hexdigest()
        return f"missing-url://{token}"

    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        # Handle bare/malformed URLs safely.
        cleaned = raw.split("#", 1)[0].strip().rstrip("/")
        return cleaned.lower()

    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    if (scheme == "http" and netloc.endswith(":80")) or (
        scheme == "https" and netloc.endswith(":443")
    ):
        netloc = netloc.rsplit(":", 1)[0]

    path = parts.path.rstrip("/") or "/"

    kept_params: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=False):
        lower_key = key.lower()
        if lower_key in _TRACKING_PARAMS or lower_key.startswith(_TRACKING_PARAM_PREFIXES):
            continue
        kept_params.append((key, value))
    kept_params.sort(key=lambda item: (item[0].lower(), item[1]))
    query = urlencode(kept_params)

    return urlunsplit((scheme, netloc, path, query, ""))


class JobDatabase:
    """SQLite database wrapper for job deduplication and status tracking."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path_str = str(db_path)
        if self.db_path_str != ":memory:":
            Path(self.db_path_str).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path_str)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        if self.db_path_str != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_url TEXT NOT NULL,
                normalized_url TEXT NOT NULL UNIQUE,
                company_title_hash TEXT NOT NULL UNIQUE,
                site TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                company TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                date_posted TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                extracted_email TEXT,
                score INTEGER,
                schedule_flag TEXT,
                fit_summary TEXT,
                email_subject TEXT,
                email_body TEXT,
                gmail_draft_id TEXT,
                status TEXT NOT NULL CHECK (
                    status IN ('scraped', 'skipped', 'manual_apply', 'drafted', 'error')
                ),
                status_reason TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs (status);"
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "JobDatabase":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def get_existing_job(
        self, normalized_url: str, company_title_hash: str
    ) -> Optional[sqlite3.Row]:
        """Return an existing job row matching either normalized URL or company/title hash."""
        cur = self._conn.execute(
            """
            SELECT * FROM jobs
            WHERE normalized_url = ? OR company_title_hash = ?
            LIMIT 1;
            """,
            (normalized_url, company_title_hash),
        )
        return cur.fetchone()

    def insert_job(
        self,
        *,
        job_url: str,
        normalized_url: str,
        company_title_hash: str,
        site: str,
        title: str,
        company: str,
        location: str,
        date_posted: str,
        description: str,
        extracted_email: Optional[str] = None,
        status: str = "scraped",
        status_reason: Optional[str] = None,
    ) -> Optional[int]:
        """Insert a job record. Returns the new row ID, or None if duplicate."""
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid job status: {status!r}")
        now = _utc_now_iso()
        try:
            cur = self._conn.execute(
                """
                INSERT INTO jobs (
                    job_url, normalized_url, company_title_hash, site, title,
                    company, location, date_posted, description, extracted_email,
                    status, status_reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    job_url,
                    normalized_url,
                    company_title_hash,
                    site,
                    title,
                    company,
                    location,
                    date_posted,
                    description,
                    extracted_email,
                    status,
                    status_reason,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            return None

    def update_evaluation(
        self,
        *,
        job_id: int,
        extracted_email: Optional[str],
        score: int,
        schedule_flag: str,
        fit_summary: str,
        email_subject: str,
        email_body: str,
    ) -> None:
        """Persist extracted email and Gemini evaluation outputs for a job."""
        now = _utc_now_iso()
        self._conn.execute(
            """
            UPDATE jobs
            SET extracted_email = ?,
                score = ?,
                schedule_flag = ?,
                fit_summary = ?,
                email_subject = ?,
                email_body = ?,
                updated_at = ?
            WHERE id = ?;
            """,
            (
                extracted_email,
                score,
                schedule_flag,
                fit_summary,
                email_subject,
                email_body,
                now,
                job_id,
            ),
        )
        self._conn.commit()

    def update_status(
        self,
        *,
        job_id: int,
        status: str,
        status_reason: Optional[str] = None,
        gmail_draft_id: Optional[str] = None,
    ) -> None:
        """Update a job's pipeline status and optional reason / Gmail draft ID."""
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid job status: {status!r}")
        now = _utc_now_iso()
        if gmail_draft_id is not None:
            self._conn.execute(
                """
                UPDATE jobs
                SET status = ?,
                    status_reason = ?,
                    gmail_draft_id = ?,
                    updated_at = ?
                WHERE id = ?;
                """,
                (status, status_reason, gmail_draft_id, now, job_id),
            )
        else:
            self._conn.execute(
                """
                UPDATE jobs
                SET status = ?,
                    status_reason = ?,
                    updated_at = ?
                WHERE id = ?;
                """,
                (status, status_reason, now, job_id),
            )
        self._conn.commit()

    def get_pending_scraped_jobs(self) -> list[sqlite3.Row]:
        """Fetch jobs still in `scraped` status (e.g. from --dry-run or --max-drafts cap)."""
        cur = self._conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = 'scraped'
            ORDER BY COALESCE(score, -1) DESC, id ASC;
            """
        )
        return cur.fetchall()

    def list_jobs(self, statuses: list[str] | None = None) -> list[sqlite3.Row]:
        """List stored jobs ordered by score (desc) and recency, optionally filtered by status."""
        if statuses:
            invalid = [s for s in statuses if s not in VALID_STATUSES]
            if invalid:
                raise ValueError(f"Invalid job status filter(s): {invalid!r}")
            placeholders = ", ".join("?" for _ in statuses)
            cur = self._conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE status IN ({placeholders})
                ORDER BY COALESCE(score, -1) DESC, updated_at DESC, id DESC;
                """,
                tuple(statuses),
            )
            return cur.fetchall()

        cur = self._conn.execute(
            """
            SELECT * FROM jobs
            ORDER BY COALESCE(score, -1) DESC, updated_at DESC, id DESC;
            """
        )
        return cur.fetchall()

    def get_status_counts(self) -> dict[str, int]:
        """Return counts for every valid job status plus `total`."""
        counts: dict[str, int] = {status: 0 for status in VALID_STATUSES}
        cur = self._conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status;"
        )
        for row in cur.fetchall():
            counts[str(row["status"])] = int(row["cnt"])
        counts["total"] = sum(counts[s] for s in VALID_STATUSES)
        return counts

    def update_draft_fields(
        self,
        *,
        job_id: int,
        extracted_email: Optional[str],
        email_subject: str,
        email_body: str,
    ) -> None:
        """Persist user-edited recipient email, subject, and body from the GUI."""
        now = _utc_now_iso()
        self._conn.execute(
            """
            UPDATE jobs
            SET extracted_email = ?,
                email_subject = ?,
                email_body = ?,
                updated_at = ?
            WHERE id = ?;
            """,
            (extracted_email, email_subject, email_body, now, job_id),
        )
        self._conn.commit()

    def update_description_and_email(
        self,
        *,
        job_id: int,
        description: str,
        extracted_email: Optional[str],
    ) -> None:
        """Save a lazily fetched full job description and any extracted HR email."""
        now = _utc_now_iso()
        self._conn.execute(
            """
            UPDATE jobs
            SET description = ?,
                extracted_email = ?,
                updated_at = ?
            WHERE id = ?;
            """,
            (description, extracted_email, now, job_id),
        )
        self._conn.commit()

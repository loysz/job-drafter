"""JobSpy scraper wrapper with per-site fault isolation and title filtering."""

from __future__ import annotations

import importlib.metadata
import inspect
import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import pandas as pd
from jobspy import scrape_jobs

from config import Settings
from db import compute_company_title_hash, normalize_job_url

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScrapedJob:
    """Normalized representation of a single scraped job listing."""

    title: str
    company: str
    location: str
    site: str
    date_posted: str
    job_url: str
    description: str
    raw_emails: str
    normalized_url: str
    company_title_hash: str


@dataclass
class ScrapeBatchResult:
    """Result container returned by `scrape_all_jobs`."""

    jobs: list[ScrapedJob] = field(default_factory=list)
    errors: int = 0
    queries_attempted: int = 0
    disabled_sites: list[str] = field(default_factory=list)


def _compile_exclusion_pattern(excluded_keywords: list[str]) -> re.Pattern[str] | None:
    cleaned = [kw.strip() for kw in excluded_keywords if kw and kw.strip()]
    if not cleaned:
        return None
    alternatives = "|".join(re.escape(kw) for kw in cleaned)
    # Non-letter boundaries prevent false positives such as "Internal" matching "Intern".
    return re.compile(rf"(?<![a-zA-Z])(?:{alternatives})(?![a-zA-Z])", re.IGNORECASE)


_IT_ACRONYM_RE = re.compile(
    r"(?<![a-zA-Z])(?:it|ict|mis|erp|sap|soc|noc|lan|wan|vpn|vm|pc|os|ai|ml|bi|iot|aws|gcp|sql|php|dns|ssl|l1|l2|l3)(?![a-zA-Z])",
    re.IGNORECASE,
)

_IT_SUBSTRING_KEYWORDS = (
    "tech",
    "system",
    "network",
    "support",
    "helpdesk",
    "help desk",
    "service desk",
    "deskside",
    "desktop",
    "server",
    "cloud",
    "infra",
    "cyber",
    "security",
    "admin",
    "software",
    "hardware",
    "computer",
    "data center",
    "datacenter",
    "application",
    "web",
    "database",
    "devops",
    "programmer",
    "developer",
    "digital",
    "automation",
    "endpoint",
    "computing",
    "maklumat",
    "teknologi",
)


def find_non_it_title_reason(title: str) -> str | None:
    """Return a skip reason if `title` has no IT/tech indicator, else None."""
    cleaned = (title or "").strip()
    if not cleaned:
        return "Empty title filtered locally"
    if _IT_ACRONYM_RE.search(cleaned):
        return None
    lowered = cleaned.lower()
    if any(kw in lowered for kw in _IT_SUBSTRING_KEYWORDS):
        return None
    return "Non-IT title filtered locally"


def find_excluded_title_keyword(
    title: str, excluded_keywords: list[str]
) -> str | None:
    """Return the matched exclusion keyword if `title` should be skipped, else None."""
    pattern = _compile_exclusion_pattern(excluded_keywords)
    if pattern is None or not title:
        return None
    match = pattern.search(title)
    return match.group(0) if match else None


def _clean_cell(value: Any) -> str:
    """Safely convert a pandas DataFrame cell into a trimmed UTF-8 string."""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    if isinstance(value, (list, tuple, set)):
        return ", ".join(str(item).strip() for item in value if item is not None and str(item).strip())
    text = str(value).strip()
    if text.lower() in {"nan", "none", "nat"}:
        return ""
    return text


def _get_jobspy_version() -> str:
    try:
        return importlib.metadata.version("python-jobspy")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _row_to_scraped_job(row: dict[str, Any], fallback_site: str) -> ScrapedJob | None:
    title = _clean_cell(row.get("title"))
    if not title:
        return None

    company = _clean_cell(row.get("company"))
    location = _clean_cell(row.get("location"))
    site = _clean_cell(row.get("site")) or fallback_site
    date_posted = _clean_cell(row.get("date_posted"))
    description = _clean_cell(row.get("description"))
    raw_emails = _clean_cell(row.get("emails"))

    job_url_direct = _clean_cell(row.get("job_url_direct"))
    job_url_primary = _clean_cell(row.get("job_url"))
    job_url = job_url_primary or job_url_direct

    company_title_hash = compute_company_title_hash(company, title)
    normalized_url = normalize_job_url(job_url, fallback_hash=company_title_hash)
    if not job_url:
        job_url = normalized_url

    return ScrapedJob(
        title=title,
        company=company,
        location=location,
        site=site,
        date_posted=date_posted,
        job_url=job_url,
        description=description,
        raw_emails=raw_emails,
        normalized_url=normalized_url,
        company_title_hash=company_title_hash,
    )


def _is_unsupported_config_error(exc: Exception) -> bool:
    if not isinstance(exc, ValueError):
        return False
    msg = str(exc).lower()
    markers = ("not available", "unsupported", "invalid country", "not supported", "country")
    return any(marker in msg for marker in markers)


def _polite_sleep(base_seconds: float) -> None:
    if base_seconds <= 0:
        return
    jittered = base_seconds * random.uniform(0.85, 1.15)
    time.sleep(jittered)


def scrape_all_jobs(
    settings: Settings,
    hours_old: int | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> ScrapeBatchResult:
    """Crawl configured sites, search terms, and locations using `python-jobspy`.

    Each individual site call is wrapped in try/except so a blocked or failing
    site never halts the rest of the pipeline.
    """
    effective_hours_old = settings.hours_old if hours_old is None else hours_old
    accepted_params = set(inspect.signature(scrape_jobs).parameters.keys())
    active_sites = [s.strip().lower() for s in settings.sites if s and s.strip()]
    total_queries = max(
        1, len(active_sites) * len(settings.search_terms) * len(settings.locations)
    )
    completed_queries = 0

    logger.info(
        "[SCRAPE] Using python-jobspy %s | sites=%s | hours_old=%d | results_per_query=%d",
        _get_jobspy_version(),
        ", ".join(active_sites),
        effective_hours_old,
        settings.results_per_query,
    )

    result = ScrapeBatchResult()
    disabled_sites: set[str] = set()
    first_request = True

    for site_key in active_sites:
        for search_term in settings.search_terms:
            if site_key in disabled_sites:
                completed_queries += len(settings.locations)
                if on_progress is not None:
                    on_progress(
                        min(completed_queries, total_queries),
                        total_queries,
                        f"Skipping disabled site '{site_key}'...",
                    )
                continue

            for location in settings.locations:
                if site_key in disabled_sites:
                    completed_queries += 1
                    if on_progress is not None:
                        on_progress(
                            min(completed_queries, total_queries),
                            total_queries,
                            f"Skipping disabled site '{site_key}'...",
                        )
                    continue

                if on_progress is not None:
                    on_progress(
                        min(completed_queries, total_queries),
                        total_queries,
                        f"Scraping {site_key}: '{search_term}' in '{location}'",
                    )

                if not first_request:
                    _polite_sleep(settings.scrape_delay_seconds)
                first_request = False

                candidate_kwargs: dict[str, Any] = {
                    "site_name": [site_key],
                    "search_term": search_term,
                    "location": location,
                    "results_wanted": settings.results_per_query,
                    "hours_old": effective_hours_old,
                    "country_indeed": settings.country_indeed,
                    "linkedin_fetch_description": settings.linkedin_fetch_description,
                    "description_format": "markdown",
                    "verbose": 0,
                }
                call_kwargs = {
                    k: v for k, v in candidate_kwargs.items() if k in accepted_params
                }

                result.queries_attempted += 1
                completed_queries += 1
                logger.info(
                    "[SCRAPE] site=%s | query=%r | location=%r",
                    site_key,
                    search_term,
                    location,
                )

                try:
                    df = scrape_jobs(**call_kwargs)
                except Exception as exc:
                    result.errors += 1
                    if _is_unsupported_config_error(exc):
                        disabled_sites.add(site_key)
                        result.disabled_sites.append(site_key)
                        logger.warning(
                            "[WARN] Disabling site '%s' for this run (unsupported config): %s",
                            site_key,
                            exc,
                        )
                    else:
                        logger.warning(
                            "[WARN] Scrape failed for site=%s query=%r location=%r: %s",
                            site_key,
                            search_term,
                            location,
                            exc,
                        )
                    continue

                if df is None or getattr(df, "empty", True):
                    logger.info("[SCRAPE] -> 0 rows returned.")
                    continue

                added = 0
                for row in df.to_dict(orient="records"):
                    job = _row_to_scraped_job(row, fallback_site=site_key)
                    if job is not None:
                        result.jobs.append(job)
                        added += 1
                logger.info("[SCRAPE] -> %d rows fetched.", added)

    if on_progress is not None:
        on_progress(total_queries, total_queries, "Selesai proses carian kerja.")

    logger.info(
        "[SCRAPE] Completed %d queries | total raw rows=%d | scrape errors=%d",
        result.queries_attempted,
        len(result.jobs),
        result.errors,
    )
    return result

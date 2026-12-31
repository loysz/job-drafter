"""JobSpy scraper wrapper with per-site fault isolation and title filtering."""

from __future__ import annotations

import importlib.metadata
import inspect
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

import pandas as pd
import requests
from bs4 import BeautifulSoup
from jobspy import scrape_jobs
from markdownify import markdownify as md_convert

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
    parts: list[str] = []
    for kw in cleaned:
        if kw.lower() == "vp":
            parts.append(r"vp\d*")
        else:
            parts.append(re.escape(kw))
    alternatives = "|".join(parts)
    # Non-letter boundaries prevent false positives such as "Internal" matching "Intern".
    return re.compile(rf"(?<![a-zA-Z])(?:{alternatives})(?![a-zA-Z])", re.IGNORECASE)


_IT_ACRONYM_RE = re.compile(
    r"(?<![a-zA-Z])(?:it|ict|mis|erp|sap|soc|noc|lan|wan|vpn|vm|pc|os|ai|ml|bi|iot|aws|gcp|sql|php|dns|ssl|l1|l2|l3)(?![a-zA-Z])",
    re.IGNORECASE,
)

_IT_SUBSTRING_KEYWORDS = (
    "information technology",
    "it support",
    "tech support",
    "technical support",
    "system support",
    "systems support",
    "desktop support",
    "deskside",
    "desktop",
    "helpdesk",
    "help desk",
    "service desk",
    "application support",
    "infra support",
    "onsite support",
    "support engineer",
    "support specialist",
    "support analyst",
    "tech",
    "system",
    "network",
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


_LINKEDIN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


class LinkedInDetailFetcher:
    """Politely fetches full LinkedIn job descriptions only for kept IT listings."""

    def __init__(
        self,
        proxies: list[str] | None = None,
        delay_range: tuple[float, float] = (2.0, 3.5),
    ) -> None:
        self.proxies = [p.strip() for p in (proxies or []) if p and p.strip()]
        self.delay_range = delay_range
        self.rate_limited = False
        self._fetched_count = 0

    def _next_proxy_dict(self) -> dict[str, str] | None:
        if not self.proxies:
            return None
        chosen = self.proxies[self._fetched_count % len(self.proxies)]
        if "://" not in chosen:
            chosen = f"http://{chosen}"
        return {"http": chosen, "https": chosen}

    def fetch_description(self, job_url: str) -> str:
        """Fetch markdown job description for a single LinkedIn `/jobs/view/` URL."""
        if self.rate_limited or not job_url or "linkedin.com" not in job_url.lower():
            return ""

        match = re.search(r"/jobs/view/(?:[^/?#]*-)?(\d+)", job_url)
        view_url = (
            f"https://www.linkedin.com/jobs/view/{match.group(1)}"
            if match
            else job_url.strip()
        )

        if self._fetched_count > 0:
            time.sleep(random.uniform(*self.delay_range))

        self._fetched_count += 1
        try:
            response = requests.get(
                view_url,
                headers=_LINKEDIN_HEADERS,
                proxies=self._next_proxy_dict(),
                timeout=15,
            )
        except Exception as exc:
            logger.warning("[WARN] LinkedIn detail fetch error for %s: %s", view_url, exc)
            return ""

        if response.status_code in {429, 999}:
            self.rate_limited = True
            logger.warning(
                "[WARN] LinkedIn rate limit (HTTP %d) — pausing full-description fetches "
                "for remaining LinkedIn cards this run.",
                response.status_code,
            )
            return ""

        if response.status_code != 200:
            return ""

        soup = BeautifulSoup(response.text, "html.parser")
        div_content = soup.find("div", class_="show-more-less-html__markup")
        if not div_content:
            return ""
        text = md_convert(str(div_content), heading_style="ATX")
        return re.sub(r"\n{3,}", "\n\n", text).strip()


def _slugify_maukerja_part(text: str) -> str:
    """Convert a role or Malaysian location name into a MauKerja URL slug."""
    cleaned = re.sub(r",\s*malaysia\s*$", "", (text or "").strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", cleaned.lower()).strip("-")
    return cleaned


def _parse_json_label_list(raw: str | None) -> str:
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    if not isinstance(data, list):
        return ""
    labels = [
        str(item.get("label", "")).strip()
        for item in data
        if isinstance(item, dict) and str(item.get("label", "")).strip()
    ]
    return ", ".join(labels)


def scrape_maukerja_jobs(
    settings: Settings,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> tuple[list[ScrapedJob], int]:
    """Scrape public MauKerja Malaysia search cards (`HTTP 200`, no detail page fetches)."""
    loc_slugs: list[str] = []
    for loc in settings.locations:
        slug = _slugify_maukerja_part(loc)
        if slug and slug not in loc_slugs:
            loc_slugs.append(slug)
    if not loc_slugs:
        loc_slugs = ["kuala-lumpur", "shah-alam", "petaling-jaya", "subang-jaya"]
    loc_param = ",".join(loc_slugs)

    jobs: list[ScrapedJob] = []
    seen_urls: set[str] = set()
    errors = 0
    total = max(1, len(settings.search_terms))
    proxies = None
    if settings.proxies:
        chosen = settings.proxies[0].strip()
        if "://" not in chosen:
            chosen = f"http://{chosen}"
        proxies = {"http": chosen, "https": chosen}

    for idx, term in enumerate(settings.search_terms, start=1):
        term_slug = _slugify_maukerja_part(term)
        if not term_slug:
            continue
        if on_progress is not None:
            on_progress(
                idx - 1,
                total,
                f"Scraping maukerja: '{term}' ({idx}/{total})",
            )
        if idx > 1:
            time.sleep(random.uniform(1.5, 2.5))

        url = f"https://www.maukerja.my/en/jobsearch/{term_slug}-jobs-in-{loc_param}"
        logger.info("[SCRAPE] site=maukerja | query=%r | url=%s", term, url)
        try:
            resp = requests.get(
                url, headers=_LINKEDIN_HEADERS, proxies=proxies, timeout=15
            )
        except Exception as exc:
            errors += 1
            logger.warning("[WARN] MauKerja request failed for %r: %s", term, exc)
            continue

        if resp.status_code != 200:
            errors += 1
            logger.warning(
                "[WARN] MauKerja returned HTTP %d for %r — skipping.",
                resp.status_code,
                term,
            )
            continue

        lower_html = resp.text.lower()
        if any(m in lower_html for m in ("cf-turnstile", "just a moment", "verify you are human")):
            errors += 1
            logger.warning("[WARN] MauKerja requested verification — stopping MauKerja this run.")
            break

        soup = BeautifulSoup(resp.text, "html.parser")
        cards = soup.find_all("mkrb-job-card")
        added = 0
        for card in cards:
            title = str(card.get("job-title") or "").strip()
            if not title:
                continue
            company = str(card.get("company") or "").strip()
            location = _parse_json_label_list(card.get("locations")) or ", ".join(
                settings.locations[:2]
            )
            job_types = _parse_json_label_list(card.get("job-types"))
            salary = str(card.get("salary") or "").strip()
            highlight = str(card.get("highlight") or "").strip()
            href = str(card.get("href") or "").strip()
            if href and href.startswith("/"):
                href = f"https://www.maukerja.my{href}"

            posted_raw = card.get("posted-at")
            date_posted = ""
            if posted_raw:
                try:
                    ts_ms = int(str(posted_raw).strip())
                    date_posted = datetime.fromtimestamp(
                        ts_ms / 1000.0, tz=timezone.utc
                    ).strftime("%Y-%m-%d")
                except (TypeError, ValueError, OSError):
                    date_posted = ""

            ct_hash = compute_company_title_hash(company, title)
            norm_url = normalize_job_url(href, fallback_hash=ct_hash)
            if norm_url in seen_urls:
                continue
            seen_urls.add(norm_url)

            desc_lines = [
                f"Role: {title}",
                f"Company: {company or 'Unknown'}",
                f"Location: {location or 'Not specified'}",
            ]
            if job_types:
                desc_lines.append(f"Job Type: {job_types}")
            if salary:
                desc_lines.append(f"Salary: {salary}")
            if highlight:
                desc_lines.append(f"Highlight: {highlight}")
            desc_lines.append("Source: MauKerja Malaysia")

            jobs.append(
                ScrapedJob(
                    title=title,
                    company=company,
                    location=location,
                    site="maukerja",
                    date_posted=date_posted,
                    job_url=href or norm_url,
                    description="\n".join(desc_lines),
                    raw_emails="",
                    normalized_url=norm_url,
                    company_title_hash=ct_hash,
                )
            )
            added += 1
        logger.info("[SCRAPE] -> %d new MauKerja cards parsed.", added)

    if on_progress is not None:
        on_progress(total, total, f"Selesai MauKerja ({len(jobs)} iklan).")
    return jobs, errors


def _build_google_jobs_queries(settings: Settings) -> list[str]:
    """Group search terms into a small quota-safe set of Google Jobs OR queries."""
    cap = max(1, int(getattr(settings, "serpapi_max_queries", 3) or 3))
    terms = [t.strip() for t in settings.search_terms if t and t.strip()]
    if not terms:
        terms = ["IT Executive"]

    # Pick concise top Malaysian locations so queries stay readable and broad.
    locs: list[str] = []
    for raw_loc in settings.locations:
        short = re.sub(r",\s*malaysia\s*$", "", raw_loc.strip(), flags=re.IGNORECASE).strip()
        if short and short not in locs:
            locs.append(short)
        if len(locs) >= 2:
            break
    loc_suffix = " ".join(locs) if locs else "Selangor Kuala Lumpur"

    # Distribute terms evenly across at most `cap` OR-joined queries.
    group_count = min(cap, len(terms))
    groups: list[list[str]] = [[] for _ in range(group_count)]
    for idx, term in enumerate(terms):
        groups[idx % group_count].append(term)

    queries: list[str] = []
    for grp in groups:
        if len(grp) == 1:
            queries.append(f"{grp[0]} {loc_suffix}")
        else:
            queries.append(f"{' OR '.join(grp)} {loc_suffix}")
    return queries


def scrape_google_jobs_serpapi(
    settings: Settings,
    hours_old: int | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> tuple[list[ScrapedJob], int]:
    """Fetch Google Jobs Malaysia listings via SerpAPI using compact quota-safe queries."""
    if not settings.serpapi_key:
        return [], 0

    effective_hours_old = settings.hours_old if hours_old is None else hours_old
    if effective_hours_old <= 24:
        chips = "date_posted:today"
    elif effective_hours_old <= 72:
        chips = "date_posted:3days"
    elif effective_hours_old <= 168:
        chips = "date_posted:week"
    else:
        chips = "date_posted:month"

    jobs: list[ScrapedJob] = []
    seen_urls: set[str] = set()
    errors = 0
    queries = _build_google_jobs_queries(settings)
    total = max(1, len(queries))
    stop_early = False
    default_loc = ", ".join(settings.locations[:2]) or "Selangor, Malaysia"

    for idx, query_str in enumerate(queries, start=1):
        if stop_early:
            break
        if on_progress is not None:
            on_progress(
                idx - 1,
                total,
                f"Scraping Google Jobs (SerpAPI {idx}/{total}): '{query_str}'",
            )
        if idx > 1:
            time.sleep(1.0)

        logger.info("[SCRAPE] site=google | query=%r | chips=%s", query_str, chips)
        params = {
            "engine": "google_jobs",
            "q": query_str,
            "gl": "my",
            "hl": "en",
            "chips": chips,
            "api_key": settings.serpapi_key,
        }
        try:
            resp = requests.get(
                "https://serpapi.com/search.json", params=params, timeout=20
            )
        except Exception as exc:
            errors += 1
            logger.warning("[WARN] SerpAPI error for %r: %s", query_str, exc)
            continue

        if resp.status_code in {401, 403, 429}:
            errors += 1
            logger.warning(
                "[WARN] SerpAPI returned HTTP %d — stopping Google Jobs queries this run.",
                resp.status_code,
            )
            stop_early = True
            continue
        if resp.status_code != 200:
            errors += 1
            logger.warning("[WARN] SerpAPI HTTP %d for %r", resp.status_code, query_str)
            continue

        payload = resp.json()
        added = 0
        for item in payload.get("jobs_results") or []:
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            company = str(item.get("company_name") or "").strip()
            location = str(item.get("location") or default_loc).strip()
            description = str(item.get("description") or "").strip()
            extensions = item.get("detected_extensions") or {}
            date_posted = str(extensions.get("posted_at") or "").strip()
            via_raw = str(item.get("via") or "").strip()
            via = re.sub(r"^via\s+", "", via_raw, flags=re.IGNORECASE).strip()
            site_label = f"google ({via})" if via else "google_jobs"

            apply_opts = item.get("apply_options") or []
            job_url = ""
            if apply_opts and isinstance(apply_opts[0], dict):
                job_url = str(apply_opts[0].get("link") or "").strip()
            if not job_url:
                job_url = str(item.get("share_link") or "").strip()

            ct_hash = compute_company_title_hash(company, title)
            norm_url = normalize_job_url(job_url, fallback_hash=ct_hash)
            if norm_url in seen_urls:
                continue
            seen_urls.add(norm_url)

            jobs.append(
                ScrapedJob(
                    title=title,
                    company=company,
                    location=location,
                    site=site_label,
                    date_posted=date_posted,
                    job_url=job_url or norm_url,
                    description=description,
                    raw_emails="",
                    normalized_url=norm_url,
                    company_title_hash=ct_hash,
                )
            )
            added += 1
        logger.info("[SCRAPE] -> %d new Google Jobs listings added.", added)

    if on_progress is not None:
        on_progress(total, total, f"Selesai Google Jobs ({len(jobs)} iklan).")
    return jobs, errors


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
    total_queries = 0
    for s in active_sites:
        if s == "maukerja":
            total_queries += len(settings.search_terms)
        else:
            total_queries += len(settings.search_terms) * len(settings.locations)
    total_queries = max(1, total_queries)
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
        if site_key == "maukerja":
            base_done = completed_queries
            mk_count = len(settings.search_terms)

            def _mk_progress(done: int, _tot: int, msg: str) -> None:
                if on_progress is not None:
                    on_progress(min(base_done + done, total_queries), total_queries, msg)

            mk_jobs, mk_errors = scrape_maukerja_jobs(settings, on_progress=_mk_progress)
            result.jobs.extend(mk_jobs)
            result.errors += mk_errors
            result.queries_attempted += mk_count
            completed_queries += mk_count
            continue

        if site_key == "google" and settings.serpapi_key:
            base_done = completed_queries
            g_count = len(settings.search_terms) * len(settings.locations)

            def _g_progress(done: int, _tot: int, msg: str) -> None:
                if on_progress is not None:
                    on_progress(min(base_done + done, total_queries), total_queries, msg)

            g_jobs, g_errors = scrape_google_jobs_serpapi(
                settings,
                hours_old=effective_hours_old,
                on_progress=_g_progress,
            )
            result.jobs.extend(g_jobs)
            result.errors += g_errors
            result.queries_attempted += g_count
            completed_queries += g_count
            continue

        if site_key == "google" and not settings.serpapi_key:
            logger.info(
                "[SCRAPE] site=google has no SERPAPI_KEY — falling back to JobSpy "
                "(add a free SERPAPI_KEY in .env / GUI sidebar for reliable Google Jobs Malaysia)."
            )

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

                # Two-stage LinkedIn fetching: keep initial search lightweight
                # (1 request/query) and lazily fetch full descriptions only for
                # deduplicated, IT-relevant jobs via LinkedInDetailFetcher.
                li_fetch_desc = (
                    False if site_key == "linkedin" else settings.linkedin_fetch_description
                )
                candidate_kwargs: dict[str, Any] = {
                    "site_name": [site_key],
                    "search_term": search_term,
                    "location": location,
                    "results_wanted": settings.results_per_query,
                    "hours_old": effective_hours_old,
                    "country_indeed": settings.country_indeed,
                    "linkedin_fetch_description": li_fetch_desc,
                    "description_format": "markdown",
                    "verbose": 0,
                }
                if site_key == "google":
                    days_old = max(1, (effective_hours_old + 23) // 24)
                    candidate_kwargs["google_search_term"] = (
                        f"{search_term} jobs near {location} since {days_old} days ago"
                    )
                if site_key == "seek":
                    candidate_kwargs["fetch_description"] = True
                if settings.proxies:
                    candidate_kwargs["proxies"] = settings.proxies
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

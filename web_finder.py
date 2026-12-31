"""Polite web search helpers for LinkedIn hiring posts and company HR emails.

Uses `ddgs` (multi-backend metasearch) with a lightweight DuckDuckGo HTML fallback.
Does NOT bypass CAPTCHAs or bot checks — returns empty cleanly when rate-limited.
"""

from __future__ import annotations

import logging
import random
import re
import time
from typing import Callable
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from config import Settings
from db import compute_company_title_hash, normalize_job_url
from matcher import extract_application_email, is_hr_priority_email
from scraper import ScrapedJob

logger = logging.getLogger(__name__)

_WEB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

_GENERIC_COMPANIES = frozenset(
    {"", "all jobs", "unknown", "unknown company", "confidential", "n/a"}
)

_SKIP_DOMAINS = frozenset(
    {
        "indeed.com",
        "linkedin.com",
        "glassdoor.com",
        "glassdoor.sg",
        "jobstreet.com",
        "myfuturejobs.gov.my",
        "hiredly.com",
        "ricebowl.my",
        "maukerja.my",
        "jobstore.com",
        "facebook.com",
        "instagram.com",
        "tiktok.com",
        "youtube.com",
        "twitter.com",
        "x.com",
        "wikipedia.org",
        "zoominfo.com",
        "rocketreach.co",
        "lusha.com",
        "signalhire.com",
        "apollo.io",
        "dnb.com",
        "bloomberg.com",
        "comparably.com",
        "ambitionbox.com",
        "reddit.com",
        "pinterest.com",
    }
)

_CAREER_PATH_KEYWORDS = ("career", "careers", "job", "jobs", "join", "contact")

_LINKEDIN_POST_QUERIES = [
    'site:linkedin.com/posts "IT Executive" Selangor OR "Kuala Lumpur" hiring resume',
    'site:linkedin.com/posts "IT Support" Selangor OR "Kuala Lumpur" hiring resume',
    'site:linkedin.com/posts "System Administrator" OR "IT Officer" Malaysia hiring resume',
    'site:linkedin.com/posts "Desktop Support" OR "IT Helpdesk" Malaysia hiring resume',
]


def _web_search(
    query: str,
    max_results: int = 8,
    timelimit: str | None = None,
) -> list[dict[str, str]]:
    """Run a polite web search using `ddgs` with DuckDuckGo HTML fallback."""
    try:
        from ddgs import DDGS

        raw_results = DDGS().text(
            query,
            max_results=max_results,
            timelimit=timelimit,
        )
        normalized: list[dict[str, str]] = []
        for item in raw_results or []:
            href = str(item.get("href") or item.get("url") or "").strip()
            if not href:
                continue
            normalized.append(
                {
                    "title": str(item.get("title") or "").strip(),
                    "href": href,
                    "body": str(item.get("body") or item.get("snippet") or "").strip(),
                }
            )
        if normalized:
            return normalized
    except Exception as exc:
        logger.warning("[WARN] ddgs search fallback triggered for %r: %s", query, exc)

    # Lightweight DuckDuckGo HTML fallback (gracefully stops on 202 / CAPTCHA).
    payload: dict[str, str] = {"q": query}
    if timelimit:
        payload["df"] = timelimit
    try:
        resp = requests.post(
            "https://html.duckduckgo.com/html/",
            data=payload,
            headers=_WEB_HEADERS,
            timeout=12,
        )
    except Exception as exc:
        logger.warning("[WARN] Web search fallback error for %r: %s", query, exc)
        return []

    if resp.status_code != 200:
        return []
    lower_html = resp.text.lower()
    if "captcha" in lower_html or "anomaly" in lower_html:
        logger.warning("[WARN] Search endpoint requested verification — skipping query.")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    results: list[dict[str, str]] = []
    for node in soup.select(".result"):
        anchor = node.select_one("a.result__a")
        if not anchor:
            continue
        href = str(anchor.get("href") or "").strip()
        if not href:
            continue
        snip = node.select_one(".result__snippet")
        results.append(
            {
                "title": anchor.get_text(" ", strip=True),
                "href": href,
                "body": snip.get_text(" ", strip=True) if snip else "",
            }
        )
        if len(results) >= max_results:
            break
    return results


def _is_skipped_domain(url: str) -> bool:
    host = (urlparse(url).netloc or "").lower().lstrip("www.")
    if not host:
        return True
    return host in _SKIP_DOMAINS or any(host.endswith(f".{d}") for d in _SKIP_DOMAINS)


def _rank_company_url(url: str, index: int) -> tuple[int, int]:
    path = (urlparse(url).path or "").lower()
    for rank, kw in enumerate(_CAREER_PATH_KEYWORDS):
        if kw in path:
            return (rank, index)
    return (len(_CAREER_PATH_KEYWORDS), index)


def _extract_visible_text_and_mailto(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    mailto_emails: list[str] = []
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if href.lower().startswith("mailto:"):
            addr = href[7:].split("?", 1)[0].strip()
            if addr:
                mailto_emails.append(addr)

    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    visible = soup.get_text(" ", strip=True)
    if mailto_emails:
        return "\n".join(mailto_emails) + "\n" + visible
    return visible


def _guess_author_from_linkedin_post(url: str, title: str) -> str:
    match = re.search(r"linkedin\.com/posts/([^_/]+)", url.lower())
    if match:
        slug = match.group(1).replace("-", " ").strip().title()
        if slug:
            return slug
    if "|" in title:
        return title.split("|", 1)[0].strip()
    if " on LinkedIn" in title:
        return title.split(" on LinkedIn", 1)[0].strip()
    return "LinkedIn Post"


def search_linkedin_hiring_posts(
    settings: Settings,
    max_per_query: int = 8,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> list[ScrapedJob]:
    """Search public LinkedIn hiring posts containing HR emails for Malaysian IT roles."""
    seen_urls: set[str] = set()
    found_jobs: list[ScrapedJob] = []
    total = len(_LINKEDIN_POST_QUERIES)

    for idx, query in enumerate(_LINKEDIN_POST_QUERIES, start=1):
        if on_progress is not None:
            on_progress(
                idx - 1,
                total,
                f"Mencari posting LinkedIn ({idx}/{total})...",
            )
        if idx > 1:
            time.sleep(random.uniform(1.5, 2.5))

        results = _web_search(query, max_results=max_per_query, timelimit="m")
        for item in results:
            href = item["href"]
            href_lower = href.lower()
            if (
                "linkedin.com/posts/" not in href_lower
                and "linkedin.com/feed/update/" not in href_lower
            ):
                continue

            title = item["title"] or "LinkedIn IT Hiring Post"
            body = item["body"]
            combined = f"{title}\n{body}".strip()
            email = extract_application_email(combined)
            company = _guess_author_from_linkedin_post(href, title)

            ct_hash = compute_company_title_hash(company, title)
            norm_url = normalize_job_url(href, fallback_hash=ct_hash)
            if norm_url in seen_urls:
                continue
            seen_urls.add(norm_url)

            found_jobs.append(
                ScrapedJob(
                    title=title[:180],
                    company=company[:120],
                    location=", ".join(settings.locations[:2]) or "Selangor, Malaysia",
                    site="linkedin_post",
                    date_posted="recent",
                    job_url=href,
                    description=combined,
                    raw_emails=email or "",
                    normalized_url=norm_url,
                    company_title_hash=ct_hash,
                )
            )

    if on_progress is not None:
        on_progress(total, total, f"Selesai cari posting LinkedIn ({len(found_jobs)} dijumpai).")
    logger.info("[SCRAPE] LinkedIn hiring posts found: %d", len(found_jobs))
    return found_jobs


_GENERIC_COMPANY_WORDS = frozenset(
    {
        "sdn",
        "bhd",
        "berhad",
        "malaysia",
        "group",
        "holdings",
        "holding",
        "solutions",
        "solution",
        "services",
        "service",
        "systems",
        "system",
        "technologies",
        "technology",
        "tech",
        "construction",
        "contruction",
        "engineering",
        "distribution",
        "supply",
        "food",
        "fresh",
        "frozen",
        "asia",
        "pacific",
        "global",
        "management",
        "international",
        "industries",
        "industry",
        "automation",
        "robot",
        "support",
        "digital",
        "enterprise",
        "enterprises",
        "trading",
        "marketing",
        "resources",
        "consulting",
        "network",
        "networks",
        "inc",
        "ltd",
        "llc",
        "pte",
        "corp",
        "corporation",
        "company",
        "the",
        "and",
    }
)

_FOREIGN_TLDS = frozenset(
    {
        ".co.uk",
        ".uk",
        ".com.au",
        ".au",
        ".ca",
        ".nz",
        ".in",
        ".za",
        ".de",
        ".fr",
        ".nl",
    }
)


def _company_distinctive_tokens(company: str) -> list[str]:
    raw_tokens = re.findall(r"[a-z0-9]{3,}", (company or "").lower())
    distinctive = [t for t in raw_tokens if t not in _GENERIC_COMPANY_WORDS]
    if distinctive:
        return distinctive
    return [t for t in raw_tokens if t not in {"sdn", "bhd", "berhad", "the", "and"}]


def _has_foreign_tld(email: str) -> bool:
    domain = email.lower().split("@", 1)[-1].strip()
    return any(domain.endswith(tld) for tld in _FOREIGN_TLDS)


def _matches_company(
    company: str,
    *,
    email: str = "",
    url: str = "",
    text: str = "",
) -> bool:
    """Return True when the company's distinctive token(s) clearly match the candidate hit."""
    tokens = _company_distinctive_tokens(company)
    if not tokens:
        return False

    email_domain = email.lower().split("@", 1)[-1].strip() if "@" in email else ""
    url_lower = (url or "").lower()
    text_lower = (text or "").lower()

    # Check if the email's domain, page URL, or snippet/title explicitly names the company.
    if email_domain and any(tok in email_domain for tok in tokens):
        return True
    if url_lower and any(tok in url_lower for tok in tokens):
        return True
    if text_lower and any(re.search(rf"\b{re.escape(tok)}", text_lower) for tok in tokens):
        return True
    return False


def find_company_hr_email(
    company: str,
    country: str = "Malaysia",
) -> tuple[str | None, str]:
    """Search across 3 progressive web angles for a verified company HR email address.

    Angles tried in order (stopping immediately on the first verified HR-priority email):
      1. Official career/contact pages (snippets + fetching up to 3 pages).
      2. Public LinkedIn hiring posts explicitly mentioning the company.
      3. Web-wide search targeting `"hr@" OR "careers@" OR "career@" OR "recruit@"`.

    Rejects unrelated companies and foreign-TLD generic fallbacks for Malaysia.
    Returns `(email, source_url)` or `(None, "")`.
    """
    cleaned_company = (company or "").strip()
    if cleaned_company.lower() in _GENERIC_COMPANIES or len(cleaned_company) < 2:
        return (None, "")

    is_malaysia = country.strip().lower() == "malaysia"
    fallback_email: tuple[str, str] | None = None

    # Angle 1: Official company career/contact pages.
    query_official = f'"{cleaned_company}" {country} careers hr email'
    results_official = _web_search(query_official, max_results=6)
    if results_official:
        for item in results_official:
            snippet_text = f"{item['title']}\n{item['body']}"
            em = extract_application_email(snippet_text)
            if (
                em
                and is_hr_priority_email(em)
                and _matches_company(
                    cleaned_company,
                    email=em,
                    url=item["href"],
                    text=snippet_text,
                )
            ):
                return (em, item["href"])

        candidates = [
            item["href"] for item in results_official if not _is_skipped_domain(item["href"])
        ]
        ranked_urls = [
            url
            for _, url in sorted(
                enumerate(candidates),
                key=lambda pair: _rank_company_url(pair[1], pair[0]),
            )
        ]

        for page_url in ranked_urls[:3]:
            try:
                resp = requests.get(page_url, headers=_WEB_HEADERS, timeout=10)
            except Exception as exc:
                logger.warning("[WARN] Failed to fetch %s for HR email: %s", page_url, exc)
                continue
            if resp.status_code != 200 or "text/html" not in resp.headers.get(
                "Content-Type", "text/html"
            ).lower():
                continue

            extracted_text = _extract_visible_text_and_mailto(resp.text)
            email = extract_application_email(extracted_text)
            if not email:
                continue
            if not _matches_company(
                cleaned_company,
                email=email,
                url=page_url,
                text=extracted_text[:600],
            ):
                continue
            if is_hr_priority_email(email):
                if is_malaysia and _has_foreign_tld(email) and not _matches_company(
                    cleaned_company, text=extracted_text[:400]
                ):
                    continue
                return (email, page_url)

            # Reject foreign-TLD generic emails for Malaysian companies.
            if is_malaysia and _has_foreign_tld(email):
                continue

            # Keep a generic email on the same company domain only as secondary fallback.
            page_host = (urlparse(page_url).netloc or "").lower().lstrip("www.")
            email_domain = email.split("@", 1)[-1].lower()
            if fallback_email is None and page_host and (
                email_domain == page_host or page_host.endswith(f".{email_domain}")
            ):
                fallback_email = (email, page_url)

    # Angle 2: Public LinkedIn hiring posts explicitly mentioning the company.
    time.sleep(1.0)
    query_linkedin = f'site:linkedin.com/posts "{cleaned_company}" hiring resume'
    results_linkedin = _web_search(query_linkedin, max_results=6)
    for item in results_linkedin:
        snippet_text = f"{item['title']}\n{item['body']}"
        if not _matches_company(
            cleaned_company,
            url=item["href"],
            text=snippet_text,
        ):
            continue
        em = extract_application_email(snippet_text)
        if not em:
            continue
        if is_malaysia and _has_foreign_tld(em):
            continue
        if is_hr_priority_email(em) and _matches_company(
            cleaned_company,
            email=em,
            url=item["href"],
            text=snippet_text,
        ):
            return (em, item["href"])
        if fallback_email is None and _matches_company(cleaned_company, email=em):
            fallback_email = (em, item["href"])

    # Angle 3: Web-wide HR/careers email pattern search.
    time.sleep(1.0)
    query_wide = f'"{cleaned_company}" {country} "hr@" OR "careers@" OR "career@" OR "recruit@"'
    results_wide = _web_search(query_wide, max_results=6)
    for item in results_wide:
        snippet_text = f"{item['title']}\n{item['body']}"
        em = extract_application_email(snippet_text)
        if not em or not is_hr_priority_email(em):
            continue
        if is_malaysia and _has_foreign_tld(em):
            continue
        if _matches_company(
            cleaned_company,
            email=em,
            url=item["href"],
            text=snippet_text,
        ):
            return (em, item["href"])

    return fallback_email if fallback_email is not None else (None, "")

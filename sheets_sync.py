"""Daily auto-runner syncing Malaysian IT jobs into Google Sheets + Gmail Drafts.

Designed for GitHub Actions (runs daily at 8:00 AM MYT / 00:00 UTC) and local CLI:
  1. Scrape recent jobs (`indeed`, `linkedin`, `google` via SerpAPI, optional `maukerja`)
     plus public LinkedIn hiring posts.
  2. Deduplicate against rows already stored in Google Sheets (`Kerja Bagus` & `Seen`).
  3. Filter out senior / intern / non-IT titles before calling Gemini.
  4. Score fit (1-10, summary, schedule flag) using Gemini.
  5. For jobs meeting MIN_SCORE, extract HR email from JD or search across 3 web angles
     with strict company-name matching.
  6. For good jobs WITH an HR email: write a short, simple English email draft (75-110 words)
     into the `Draf Email` column, and (when Gmail OAuth token is configured) create a
     DRAFT-ONLY Gmail Draft with PDF resume attached (`Status = 'Draft Gmail Siap'`).
  7. Jobs WITHOUT an HR email stay `Status = 'Baru'` with clickable link for portal / Easy Apply.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

from config import Settings, load_settings
from drafter import GmailDrafter
from matcher import (
    DailyQuotaExhaustedError,
    JobMatcher,
    extract_application_email,
    load_resume_text,
)
from scraper import (
    LinkedInDetailFetcher,
    find_excluded_title_keyword,
    find_non_it_title_reason,
    scrape_all_jobs,
)
from sheets_client import GoogleSheetsTracker
from web_finder import find_company_hr_email, search_linkedin_hiring_posts

logger = logging.getLogger("job_drafter.sheets_sync")

_MYT_TZ = timezone(timedelta(hours=8))


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-5s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _today_myt() -> str:
    return datetime.now(_MYT_TZ).strftime("%Y-%m-%d")


def _try_init_gmail_drafter(
    settings: Settings,
    *,
    interactive: bool = False,
) -> GmailDrafter | None:
    """Initialize a non-interactive GmailDrafter if token and PDF resume are available."""
    has_token = bool(settings.gmail_token_json_env) or settings.token_path.is_file()
    has_pdf = bool(settings.resume_pdf_b64) or settings.resume_path.is_file()
    if not has_token or not has_pdf:
        logger.info(
            "[INFO] Gmail token or PDF resume not configured (token=%s, pdf=%s) — "
            "saving short email drafts to Google Sheets only.",
            has_token,
            has_pdf,
        )
        return None
    return GmailDrafter(
        credentials_path=settings.credentials_path,
        token_path=settings.token_path,
        resume_path=settings.resume_path if settings.resume_path.is_file() else None,
        token_json_env=settings.gmail_token_json_env,
        resume_pdf_b64=settings.resume_pdf_b64,
        resume_filename=settings.resume_filename_env,
        interactive=interactive,
    )


def _format_draft_cell(subject: str, body: str) -> str:
    return f"Subject: {subject.strip()}\n\n{body.strip()}"


def _parse_draft_cell(text: str, fallback_subject: str) -> tuple[str, str]:
    cleaned = (text or "").strip()
    if cleaned.lower().startswith("subject:"):
        first_line, _, rest = cleaned.partition("\n")
        subj = first_line.split(":", 1)[1].strip() or fallback_subject
        body = rest.strip()
        if body:
            return subj, body
    return fallback_subject, cleaned


def _print_summary(stats: dict[str, int], *, dry_run: bool) -> None:
    mode_label = "DRY RUN (no Sheet writes)" if dry_run else "LIVE GOOGLE SHEETS SYNC"
    print("\n" + "=" * 54)
    print(f"  Job Finder MY Summary — {mode_label}")
    print("=" * 54)
    print(f"  Scraped (raw)         : {stats['scraped_raw']}")
    print(f"  Duplicates skipped    : {stats['duplicates']}")
    print(f"  Title/non-IT filtered : {stats['title_filtered']}")
    print(f"  Scored by Gemini      : {stats['evaluated']}")
    print(f"  Good jobs appended    : {stats['good_jobs']}")
    print(f"  Low score skipped     : {stats['low_score']}")
    print(f"  HR emails found (web) : {stats['hr_found_web']}")
    print(f"  Backfilled HR emails  : {stats['hr_backfilled']}")
    print(f"  Short emails drafted  : {stats['emails_drafted']}")
    print(f"  Gmail Drafts created  : {stats['drafts_created']}")
    print(f"  Deferred (max evals)  : {stats['deferred_eval']}")
    print(f"  Errors                : {stats['errors']}")
    print("=" * 54 + "\n")


def run_sheets_sync(
    settings: Settings,
    *,
    hours_old: int | None = None,
    max_evals: int | None = None,
    include_li_posts: bool = True,
    backfill_hr: bool = False,
    max_hr_lookups: int = 15,
    create_drafts: bool = False,
    max_drafts: int | None = None,
    dry_run: bool = False,
    tracker: GoogleSheetsTracker | None = None,
    gmail_drafter: GmailDrafter | None = None,
) -> dict[str, int]:
    """Run one scrape -> filter -> score -> HR lookup -> draft -> Google Sheets sync cycle."""
    stats: dict[str, int] = {
        "scraped_raw": 0,
        "duplicates": 0,
        "title_filtered": 0,
        "evaluated": 0,
        "deferred_eval": 0,
        "good_jobs": 0,
        "low_score": 0,
        "hr_found_web": 0,
        "hr_backfilled": 0,
        "emails_drafted": 0,
        "drafts_created": 0,
        "errors": 0,
    }

    effective_hours = int(hours_old if hours_old is not None else settings.hours_old)
    effective_max_evals = max(
        0, int(max_evals if max_evals is not None else settings.max_evaluations)
    )
    effective_max_drafts = max(
        0, int(max_drafts if max_drafts is not None else settings.max_drafts)
    )
    today_str = _today_myt()

    resume_text = load_resume_text(settings)
    logger.info("[OK] Loaded resume text (%d chars).", len(resume_text))

    active_drafter = gmail_drafter
    if create_drafts and active_drafter is None and not dry_run:
        active_drafter = _try_init_gmail_drafter(settings, interactive=False)

    active_tracker = tracker
    if active_tracker is None and not dry_run:
        active_tracker = GoogleSheetsTracker(
            sheet_id=settings.google_sheet_id,
            service_account_json=settings.google_service_account_json,
        )
    elif active_tracker is None and dry_run:
        if settings.google_sheet_id and settings.google_service_account_json:
            active_tracker = GoogleSheetsTracker(
                sheet_id=settings.google_sheet_id,
                service_account_json=settings.google_service_account_json,
            )

    seen_urls: set[str] = set()
    seen_hashes: set[str] = set()
    if active_tracker is not None:
        if not dry_run:
            active_tracker.ensure_tabs()
        try:
            seen_urls, seen_hashes = active_tracker.load_seen_keys()
            logger.info(
                "[SHEETS] Loaded %d seen URLs and %d company/title keys.",
                len(seen_urls),
                len(seen_hashes),
            )
        except Exception as exc:
            if dry_run:
                logger.warning("[WARN] Dry run could not read existing Sheet keys: %s", exc)
            else:
                raise

    scrape_result = scrape_all_jobs(settings, hours_old=effective_hours)
    all_raw_jobs = list(scrape_result.jobs)
    stats["errors"] += scrape_result.errors

    if include_li_posts:
        li_posts = search_linkedin_hiring_posts(settings, max_per_query=8)
        all_raw_jobs.extend(li_posts)

    stats["scraped_raw"] = len(all_raw_jobs)
    logger.info(
        "[SCRAPE] Total listings collected (incl. LinkedIn posts=%s): %d",
        include_li_posts,
        len(all_raw_jobs),
    )

    good_rows: list[list[Any]] = []
    seen_rows: list[list[Any]] = []
    batch_urls: set[str] = set()
    batch_hashes: set[str] = set()
    company_email_cache: dict[str, tuple[str | None, str]] = {}

    matcher: JobMatcher | None = None
    li_fetcher = LinkedInDetailFetcher(proxies=settings.proxies)
    quota_exhausted = False

    def _get_matcher() -> JobMatcher:
        nonlocal matcher
        if matcher is None:
            matcher = JobMatcher(settings, resume_text)
        return matcher

    def _attempt_gmail_draft(to_email: str, subject: str, body: str) -> bool:
        nonlocal active_drafter
        if (
            not create_drafts
            or active_drafter is None
            or dry_run
            or stats["drafts_created"] >= effective_max_drafts
        ):
            return False
        try:
            draft_id = active_drafter.create_draft(
                to_email=to_email,
                subject=subject,
                body=body,
            )
            stats["drafts_created"] += 1
            logger.info("[DRAFT] Created Gmail Draft (%s) -> %s", draft_id, to_email)
            return True
        except Exception as exc:
            logger.warning(
                "[WARN] Gmail Draft creation failed (%s) — disabling Gmail Drafts for rest of run.",
                exc,
            )
            active_drafter = None
            return False

    for job in all_raw_jobs:
        if (
            job.normalized_url in seen_urls
            or job.company_title_hash in seen_hashes
            or job.normalized_url in batch_urls
            or job.company_title_hash in batch_hashes
        ):
            stats["duplicates"] += 1
            continue

        batch_urls.add(job.normalized_url)
        batch_hashes.add(job.company_title_hash)

        excluded_kw = find_excluded_title_keyword(
            job.title, settings.excluded_title_keywords
        )
        non_it_reason = (
            None if excluded_kw is not None else find_non_it_title_reason(job.title)
        )
        if excluded_kw is not None or non_it_reason is not None:
            reason = (
                f"Title excluded: {excluded_kw}"
                if excluded_kw is not None
                else str(non_it_reason)
            )
            stats["title_filtered"] += 1
            seen_rows.append(
                [
                    today_str,
                    "skipped",
                    "",
                    job.title,
                    job.company,
                    job.job_url,
                    job.normalized_url,
                    job.company_title_hash,
                    reason,
                ]
            )
            continue

        if quota_exhausted or stats["evaluated"] >= effective_max_evals:
            stats["deferred_eval"] += 1
            continue

        description = job.description or ""
        extracted_email = extract_application_email(description, job.raw_emails)

        if (
            job.site == "linkedin"
            and settings.linkedin_fetch_description
            and not description.strip()
            and not li_fetcher.rate_limited
        ):
            fetched_desc = li_fetcher.fetch_description(job.job_url)
            if fetched_desc:
                description = fetched_desc
                extracted_email = extracted_email or extract_application_email(description)

        try:
            fit = _get_matcher().score_job_only(
                title=job.title,
                company=job.company,
                location=job.location,
                site=job.site,
                date_posted=job.date_posted,
                description=description,
            )
        except DailyQuotaExhaustedError as exc:
            logger.warning(
                "[WARN] Gemini daily Free Tier quota exhausted; stopping further scoring "
                "and saving completed rows. (%s)",
                exc,
            )
            quota_exhausted = True
            stats["deferred_eval"] += 1
            continue
        except Exception as exc:
            stats["errors"] += 1
            logger.error(
                "[ERROR] Failed scoring '%s @ %s': %s", job.title, job.company, exc
            )
            continue

        stats["evaluated"] += 1
        score = int(fit.score)
        schedule_flag = (fit.schedule_flag or "OK").strip() or "OK"
        fit_summary = fit.fit_summary.strip()

        if score < settings.min_score:
            stats["low_score"] += 1
            seen_rows.append(
                [
                    today_str,
                    "skipped",
                    score,
                    job.title,
                    job.company,
                    job.job_url,
                    job.normalized_url,
                    job.company_title_hash,
                    f"Score {score} < {settings.min_score}",
                ]
            )
            continue

        hr_source = ""
        if extracted_email:
            hr_source = "Iklan Asal"
        elif job.company.strip():
            cache_key = job.company.strip().lower()
            if cache_key not in company_email_cache:
                logger.info("[HR] Searching web for HR email: %s", job.company)
                company_email_cache[cache_key] = find_company_hr_email(
                    job.company, settings.country_indeed
                )
            found_email, found_src = company_email_cache[cache_key]
            if found_email:
                extracted_email = found_email
                hr_source = found_src
                stats["hr_found_web"] += 1
                logger.info(
                    "[HR] Found email for '%s': %s (%s)",
                    job.company,
                    found_email,
                    found_src,
                )

        row_status = "Baru"
        draft_cell_text = ""
        if extracted_email and create_drafts and not quota_exhausted:
            try:
                email_draft = _get_matcher().draft_simple_email(
                    title=job.title,
                    company=job.company,
                    location=job.location,
                    description=description or fit_summary,
                )
                draft_cell_text = _format_draft_cell(
                    email_draft.email_subject, email_draft.email_body
                )
                stats["emails_drafted"] += 1
                if _attempt_gmail_draft(
                    extracted_email,
                    email_draft.email_subject,
                    email_draft.email_body,
                ):
                    row_status = "Draft Gmail Siap"
            except DailyQuotaExhaustedError as exc:
                logger.warning(
                    "[WARN] Gemini daily quota exhausted while drafting email: %s", exc
                )
                quota_exhausted = True
            except Exception as exc:
                logger.warning(
                    "[WARN] Failed drafting short email for '%s @ %s': %s",
                    job.title,
                    job.company,
                    exc,
                )

        stats["good_jobs"] += 1
        good_rows.append(
            [
                today_str,
                score,
                row_status,
                job.title,
                job.company,
                job.location,
                schedule_flag,
                extracted_email or "",
                hr_source,
                fit_summary,
                job.job_url,
                job.site,
                job.company_title_hash,
                draft_cell_text,
            ]
        )
        seen_rows.append(
            [
                today_str,
                "good",
                score,
                job.title,
                job.company,
                job.job_url,
                job.normalized_url,
                job.company_title_hash,
                "",
            ]
        )
        logger.info(
            "[GOOD] %d/10 | %s @ %s | email=%s | status=%s",
            score,
            job.title,
            job.company or "Unknown",
            extracted_email or "-",
            row_status,
        )

    if dry_run:
        logger.info(
            "[DRY-RUN] Would append %d good job(s) and %d seen row(s) to Google Sheets.",
            len(good_rows),
            len(seen_rows),
        )
    elif active_tracker is not None:
        if good_rows:
            appended_good = active_tracker.append_good_jobs(good_rows)
            logger.info("[SHEETS] Appended %d row(s) to 'Kerja Bagus'.", appended_good)
        if seen_rows:
            appended_seen = active_tracker.append_seen_jobs(seen_rows)
            logger.info("[SHEETS] Appended %d row(s) to 'Seen'.", appended_seen)

        if backfill_hr and max_hr_lookups > 0:
            missing_rows = active_tracker.load_good_jobs_missing_email()
            logger.info(
                "[HR] Backfill candidates missing email: %d (cap=%d).",
                len(missing_rows),
                max_hr_lookups,
            )
            lookups_done = 0
            for item in missing_rows:
                company = str(item["company"]).strip()
                row_number = int(item["row_number"])
                if not company:
                    continue
                cache_key = company.lower()
                if cache_key not in company_email_cache:
                    if lookups_done >= max_hr_lookups:
                        continue
                    lookups_done += 1
                    logger.info(
                        "[HR] Backfill lookup (%d/%d): %s",
                        lookups_done,
                        max_hr_lookups,
                        company,
                    )
                    company_email_cache[cache_key] = find_company_hr_email(
                        company, settings.country_indeed
                    )
                found_email, found_src = company_email_cache[cache_key]
                if found_email:
                    active_tracker.update_hr_email(row_number, found_email, found_src)
                    stats["hr_backfilled"] += 1
                    logger.info(
                        "[HR] Backfilled row %d (%s) -> %s",
                        row_number,
                        company,
                        found_email,
                    )

        if create_drafts:
            draft_candidates = active_tracker.load_good_jobs_needing_draft()
            # Cap only new Gemini draft generations at 5 per run; ready rows in
            # `Draf Email` can become Gmail Drafts immediately with 0 AI calls.
            gemini_drafts_generated = 0
            for item in draft_candidates:
                if item["has_draft_text"] and active_drafter is None:
                    continue
                if not item["has_draft_text"] and (quota_exhausted or gemini_drafts_generated >= 5):
                    continue
                if stats["drafts_created"] >= effective_max_drafts and active_drafter is not None:
                    break

                row_number = int(item["row_number"])
                title = str(item["title"])
                company = str(item["company"])
                location = str(item["location"])
                email = str(item["email"])
                fallback_subject = f"Application for {title} - {company or 'Application'}"

                if item["has_draft_text"]:
                    subj, body = _parse_draft_cell(item["draft_text"], fallback_subject)
                    new_draft_text = None
                else:
                    try:
                        email_draft = _get_matcher().draft_simple_email(
                            title=title,
                            company=company,
                            location=location,
                            description=str(item["fit_summary"]),
                        )
                    except DailyQuotaExhaustedError as exc:
                        logger.warning(
                            "[WARN] Gemini daily quota exhausted during draft backfill: %s",
                            exc,
                        )
                        quota_exhausted = True
                        continue
                    except Exception as exc:
                        logger.warning(
                            "[WARN] Failed backfill draft for row %d (%s): %s",
                            row_number,
                            company,
                            exc,
                        )
                        continue
                    gemini_drafts_generated += 1
                    subj = email_draft.email_subject
                    body = email_draft.email_body
                    new_draft_text = _format_draft_cell(subj, body)
                    stats["emails_drafted"] += 1

                new_status = (
                    "Draft Gmail Siap"
                    if _attempt_gmail_draft(email, subj, body)
                    else None
                )
                if new_status is not None or new_draft_text is not None:
                    active_tracker.update_draft_result(
                        row_number,
                        status=new_status,
                        draft_text=new_draft_text,
                    )

    _print_summary(stats, dry_run=dry_run)
    return stats


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync recent IT jobs into Google Sheets + short Gmail Drafts."
    )
    parser.add_argument(
        "--hours-old",
        type=int,
        default=None,
        help="Override HOURS_OLD job posting age filter.",
    )
    parser.add_argument(
        "--max-evals",
        type=int,
        default=None,
        help="Override MAX_EVALUATIONS cap per run.",
    )
    parser.add_argument(
        "--no-linkedin-posts",
        action="store_true",
        help="Skip public LinkedIn hiring posts search.",
    )
    parser.add_argument(
        "--backfill-hr",
        action="store_true",
        help="Also search web HR emails for existing rows in 'Kerja Bagus' missing email.",
    )
    parser.add_argument(
        "--max-hr-lookups",
        type=int,
        default=15,
        help="Maximum company web lookups during --backfill-hr (default: 15).",
    )
    parser.add_argument(
        "--create-drafts",
        action="store_true",
        help="Draft short simple-English emails for jobs with HR emails (and save to Gmail Drafts if token set).",
    )
    parser.add_argument(
        "--max-drafts",
        type=int,
        default=None,
        help="Override MAX_DRAFTS cap per run.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run scraping and scoring without writing to Google Sheets or Gmail.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    args = _parse_args(argv)
    settings = load_settings(override=False)

    if not settings.gemini_api_key:
        logger.error("[ERROR] GEMINI_API_KEY is missing. Set it in .env or GitHub Secrets.")
        return 1

    try:
        run_sheets_sync(
            settings,
            hours_old=args.hours_old,
            max_evals=args.max_evals,
            include_li_posts=(not args.no_linkedin_posts),
            backfill_hr=args.backfill_hr,
            max_hr_lookups=max(0, int(args.max_hr_lookups)),
            create_drafts=args.create_drafts,
            max_drafts=args.max_drafts,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        logger.error("[ERROR] sheets_sync failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

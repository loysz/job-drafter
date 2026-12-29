"""CLI runner orchestrating job scraping, Gemini matching, and Gmail drafting.

Safety guarantee:
  - Creates ONLY Gmail Drafts (`users().drafts().create` via `gmail.compose`).
  - Never sends emails automatically.
"""

from __future__ import annotations

import argparse
import csv
import logging
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from config import Settings, load_settings
from db import (
    JobDatabase,
    compute_company_title_hash,
    normalize_job_url,
)
from drafter import GmailDrafter
from matcher import (
    DailyQuotaExhaustedError,
    JobMatcher,
    extract_application_email,
    parse_resume_pdf,
)
from scraper import (
    LinkedInDetailFetcher,
    find_excluded_title_keyword,
    find_non_it_title_reason,
    scrape_all_jobs,
)

logger = logging.getLogger("job_drafter")

MANUAL_APPLY_COLUMNS = [
    "title",
    "company",
    "location",
    "site",
    "date_posted",
    "score",
    "schedule_flag",
    "fit_summary",
    "job_url",
    "email_subject",
]


@dataclass
class RunStats:
    """Counters printed in the end-of-run summary table."""

    scraped_raw: int = 0
    new_eligible: int = 0
    resumed_pending: int = 0
    skipped_duplicate: int = 0
    skipped_title_filter: int = 0
    skipped_low_score: int = 0
    drafted: int = 0
    would_draft: int = 0
    deferred_max_drafts: int = 0
    manual_apply: int = 0
    scrape_errors: int = 0
    pipeline_errors: int = 0


@dataclass
class PreviewItem:
    """Data captured for `dry_run_preview.md`."""

    title: str
    company: str
    location: str
    site: str
    date_posted: str
    job_url: str
    score: int
    schedule_flag: str
    fit_summary: str
    extracted_email: str | None
    email_subject: str
    email_body: str
    status_note: str = ""


def _configure_logging() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s | %(levelname)-5s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.addHandler(handler)


def _load_existing_manual_apply_keys(csv_path: Path) -> set[str]:
    """Load dedup keys (normalized URL + company/title hash) from `manual_apply.csv`."""
    keys: set[str] = set()
    if not csv_path.is_file():
        return keys
    try:
        with csv_path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                ct_hash = compute_company_title_hash(
                    row.get("company"), row.get("title")
                )
                norm_url = normalize_job_url(row.get("job_url"), fallback_hash=ct_hash)
                keys.add(f"url:{norm_url}")
                keys.add(f"ct:{ct_hash}")
    except OSError as exc:
        logger.warning("[WARN] Could not read existing %s: %s", csv_path.name, exc)
    return keys


def append_manual_apply_row(
    csv_path: Path,
    row_data: dict[str, Any],
    existing_keys: set[str],
) -> bool:
    """Append a deduplicated job row to `manual_apply.csv`. Returns True if appended."""
    ct_hash = compute_company_title_hash(
        str(row_data.get("company", "")), str(row_data.get("title", ""))
    )
    norm_url = normalize_job_url(
        str(row_data.get("job_url", "")), fallback_hash=ct_hash
    )
    url_key = f"url:{norm_url}"
    ct_key = f"ct:{ct_hash}"
    if url_key in existing_keys or ct_key in existing_keys:
        return False

    csv_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not csv_path.is_file() or csv_path.stat().st_size == 0

    with csv_path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=MANUAL_APPLY_COLUMNS)
        if write_header:
            writer.writeheader()
        writer.writerow({col: row_data.get(col, "") for col in MANUAL_APPLY_COLUMNS})

    existing_keys.add(url_key)
    existing_keys.add(ct_key)
    return True


def _md_escape(text: str) -> str:
    return (text or "").replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def write_dry_run_preview(
    preview_path: Path,
    *,
    settings: Settings,
    hours_old: int,
    max_drafts: int,
    stats: RunStats,
    draft_items: list[PreviewItem],
    manual_items: list[PreviewItem],
    low_score_items: list[PreviewItem],
) -> None:
    """Write a complete Markdown report of a `--dry-run` session."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines: list[str] = [
        "# Job Drafter - Dry Run Preview",
        "",
        f"- **Generated**: {timestamp}",
        f"- **Gemini Model**: `{settings.gemini_model}`",
        f"- **MIN_SCORE**: {settings.min_score}",
        f"- **MAX_DRAFTS**: {max_drafts}",
        f"- **HOURS_OLD**: {hours_old}",
        "",
        "## Summary",
        "",
        "| Metric | Count |",
        "| --- | ---: |",
        f"| Raw scraped rows | {stats.scraped_raw} |",
        f"| New eligible jobs | {stats.new_eligible} |",
        f"| Resumed pending rows | {stats.resumed_pending} |",
        f"| Skipped (duplicate) | {stats.skipped_duplicate} |",
        f"| Skipped (title filter) | {stats.skipped_title_filter} |",
        f"| Skipped (low score < {settings.min_score}) | {stats.skipped_low_score} |",
        f"| Would draft (Gmail Drafts) | {stats.would_draft} |",
        f"| Deferred by --max-drafts | {stats.deferred_max_drafts} |",
        f"| Queued to `{settings.manual_apply_csv.name}` | {stats.manual_apply} |",
        f"| Scrape errors | {stats.scrape_errors} |",
        f"| Evaluation/pipeline errors | {stats.pipeline_errors} |",
        "",
    ]

    lines.append("## Gmail Draft Previews (HR Email Found)")
    lines.append("")
    if not draft_items:
        lines.append("_No jobs met MIN_SCORE with a valid HR email in this run._")
        lines.append("")
    else:
        for idx, item in enumerate(draft_items, start=1):
            lines.extend(
                [
                    f"### {idx}. {item.title} - {item.company or 'Unknown Company'} (Score: {item.score}/10)",
                    "",
                    f"- **Status**: {item.status_note}",
                    f"- **To**: `{item.extracted_email}`",
                    f"- **Subject**: {item.email_subject}",
                    f"- **Location**: {item.location or 'Not specified'}",
                    f"- **Site / Posted**: {item.site} / {item.date_posted or 'N/A'}",
                    f"- **Schedule Flag**: {item.schedule_flag}",
                    f"- **Fit Summary**: {item.fit_summary}",
                    f"- **Job URL**: {item.job_url}",
                    "",
                    "**Email Body:**",
                    "",
                    "```text",
                    item.email_body.strip(),
                    "```",
                    "",
                ]
            )

    lines.append("## Manual Apply Queue (No Valid HR Email)")
    lines.append("")
    if not manual_items:
        lines.append("_No jobs queued for manual apply in this run._")
        lines.append("")
    else:
        lines.extend(
            [
                "| Score | Title | Company | Location | Schedule Flag | Fit Summary | URL |",
                "| ---: | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for item in manual_items:
            lines.append(
                f"| {item.score} | {_md_escape(item.title)} | {_md_escape(item.company)} "
                f"| {_md_escape(item.location)} | {_md_escape(item.schedule_flag)} "
                f"| {_md_escape(item.fit_summary)} | {item.job_url} |"
            )
        lines.append("")

    lines.append(f"## Skipped Below Threshold (Score < {settings.min_score})")
    lines.append("")
    if not low_score_items:
        lines.append("_None._")
        lines.append("")
    else:
        lines.extend(
            [
                "| Score | Title | Company | Schedule Flag | Fit Summary |",
                "| ---: | --- | --- | --- | --- |",
            ]
        )
        for item in low_score_items:
            lines.append(
                f"| {item.score} | {_md_escape(item.title)} | {_md_escape(item.company)} "
                f"| {_md_escape(item.schedule_flag)} | {_md_escape(item.fit_summary)} |"
            )
        lines.append("")

    preview_path.parent.mkdir(parents=True, exist_ok=True)
    preview_path.write_text("\n".join(lines), encoding="utf-8")


def _print_summary_table(
    stats: RunStats,
    *,
    dry_run: bool,
    min_score: int,
    manual_csv_name: str,
) -> None:
    total_skipped = (
        stats.skipped_duplicate + stats.skipped_title_filter + stats.skipped_low_score
    )
    total_errors = stats.scrape_errors + stats.pipeline_errors
    draft_label = "Would draft (dry-run)" if dry_run else "Drafted (Gmail Drafts)"
    draft_value = stats.would_draft if dry_run else stats.drafted

    rows = [
        ("Scraped (raw rows)", stats.scraped_raw),
        ("  New eligible jobs", stats.new_eligible),
        ("  Resumed pending rows", stats.resumed_pending),
        ("Skipped / Duplicate (total)", total_skipped),
        ("  Duplicates (DB/batch)", stats.skipped_duplicate),
        ("  Title exclusion filter", stats.skipped_title_filter),
        (f"  Low score (< {min_score})", stats.skipped_low_score),
        (draft_label, draft_value),
        ("  Deferred (--max-drafts)", stats.deferred_max_drafts),
        (f"Queued to {manual_csv_name}", stats.manual_apply),
        ("Errors (total)", total_errors),
        ("  Scrape errors", stats.scrape_errors),
        ("  Gemini / Gmail errors", stats.pipeline_errors),
    ]

    width_label = max(len(label) for label, _ in rows)
    width_val = 6
    border = f"+-{'-' * width_label}-+-{'-' * width_val}-+"

    print()
    print(border)
    print(f"| {'RUN SUMMARY':<{width_label}} | {'COUNT':>{width_val}} |")
    print(border)
    for label, value in rows:
        print(f"| {label:<{width_label}} | {value:>{width_val}} |")
    print(border)
    print()


def _parse_args(default_max_drafts: int, default_hours_old: int) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Crawl recent Malaysian IT Executive jobs with JobSpy, score them "
            "against your resume via Gemini, and save applications ONLY as Gmail Drafts."
        )
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Run scraping, DB deduplication, and Gemini evaluation without calling "
            "the Gmail API; writes full results to dry_run_preview.md."
        ),
    )
    parser.add_argument(
        "--max-drafts",
        type=int,
        default=default_max_drafts,
        help=f"Maximum Gmail drafts to create per run (default: {default_max_drafts}).",
    )
    parser.add_argument(
        "--hours-old",
        type=int,
        default=default_hours_old,
        help=f"Override job posting age filter in hours (default: {default_hours_old}).",
    )
    return parser.parse_args()


def _print_console_preview(item: PreviewItem) -> None:
    print("-" * 72)
    print(f"[DRY-RUN] Score {item.score}/10 | {item.title} @ {item.company or 'Unknown'}")
    print(f"          To: {item.extracted_email}")
    print(f"          Subject: {item.email_subject}")
    print(f"          Schedule: {item.schedule_flag}")
    print(f"          Fit: {item.fit_summary}")
    print(f"          Status: {item.status_note}")
    print("-" * 72)


def run_pipeline(
    settings: Settings,
    *,
    dry_run: bool,
    max_drafts: int,
    hours_old: int,
) -> RunStats:
    """Execute the full scrape -> deduplicate -> match -> draft/queue pipeline."""
    stats = RunStats()
    if max_drafts < 0:
        raise ValueError("--max-drafts must be 0 or greater.")
    if hours_old <= 0:
        raise ValueError("--hours-old must be a positive integer.")

    logger.info(
        "[OK] Starting IT Executive Job Drafter | mode=%s | model=%s | min_score=%d | max_drafts=%d | hours_old=%d",
        "DRY-RUN" if dry_run else "LIVE (Gmail Drafts ONLY)",
        settings.gemini_model,
        settings.min_score,
        max_drafts,
        hours_old,
    )

    resume_text = parse_resume_pdf(settings.resume_path)
    logger.info(
        "[OK] Loaded resume %s (%d characters).",
        settings.resume_path.name,
        len(resume_text),
    )

    manual_keys = _load_existing_manual_apply_keys(settings.manual_apply_csv)
    preview_drafts: list[PreviewItem] = []
    preview_manual: list[PreviewItem] = []
    preview_low_score: list[PreviewItem] = []

    matcher: JobMatcher | None = None
    drafter: GmailDrafter | None = None
    li_fetcher = LinkedInDetailFetcher(proxies=settings.proxies)

    with JobDatabase(settings.db_path) as db:
        pre_existing_pending_ids = {
            int(row["id"]) for row in db.get_pending_scraped_jobs()
        }

        scrape_result = scrape_all_jobs(settings, hours_old=hours_old)
        stats.scraped_raw = len(scrape_result.jobs)
        stats.scrape_errors = scrape_result.errors

        batch_seen_urls: set[str] = set()
        batch_seen_hashes: set[str] = set()

        for job in scrape_result.jobs:
            if (
                job.normalized_url in batch_seen_urls
                or job.company_title_hash in batch_seen_hashes
            ):
                stats.skipped_duplicate += 1
                continue

            if db.get_existing_job(job.normalized_url, job.company_title_hash) is not None:
                stats.skipped_duplicate += 1
                batch_seen_urls.add(job.normalized_url)
                batch_seen_hashes.add(job.company_title_hash)
                continue

            batch_seen_urls.add(job.normalized_url)
            batch_seen_hashes.add(job.company_title_hash)

            excluded_kw = find_excluded_title_keyword(
                job.title, settings.excluded_title_keywords
            )
            non_it_reason = (
                None if excluded_kw is not None else find_non_it_title_reason(job.title)
            )
            if excluded_kw is not None or non_it_reason is not None:
                skip_reason = (
                    f"Title exclusion keyword: {excluded_kw}"
                    if excluded_kw is not None
                    else str(non_it_reason)
                )
                db.insert_job(
                    job_url=job.job_url,
                    normalized_url=job.normalized_url,
                    company_title_hash=job.company_title_hash,
                    site=job.site,
                    title=job.title,
                    company=job.company,
                    location=job.location,
                    date_posted=job.date_posted,
                    description=job.description,
                    status="skipped",
                    status_reason=skip_reason,
                )
                stats.skipped_title_filter += 1
                logger.info(
                    "[SKIP] %s: %s @ %s",
                    skip_reason,
                    job.title,
                    job.company or "Unknown",
                )
                continue

            extracted_email = extract_application_email(job.description, job.raw_emails)
            inserted_id = db.insert_job(
                job_url=job.job_url,
                normalized_url=job.normalized_url,
                company_title_hash=job.company_title_hash,
                site=job.site,
                title=job.title,
                company=job.company,
                location=job.location,
                date_posted=job.date_posted,
                description=job.description,
                extracted_email=extracted_email,
                status="scraped",
                status_reason="awaiting_evaluation",
            )
            if inserted_id is None:
                stats.skipped_duplicate += 1
            else:
                stats.new_eligible += 1

        pending_rows = db.get_pending_scraped_jobs()
        stats.resumed_pending = sum(
            1 for row in pending_rows if int(row["id"]) in pre_existing_pending_ids
        )
        if stats.resumed_pending:
            logger.info(
                "[OK] Found %d previously pending job(s) in %s to resume.",
                stats.resumed_pending,
                settings.db_path.name,
            )

        for row in pending_rows:
            job_id = int(row["id"])
            title = str(row["title"])
            company = str(row["company"])
            location = str(row["location"])
            site = str(row["site"])
            date_posted = str(row["date_posted"])
            job_url = str(row["job_url"])
            description = str(row["description"])
            extracted_email = row["extracted_email"] or extract_application_email(
                description
            )

            if row["score"] is None:
                excluded_kw = find_excluded_title_keyword(
                    title, settings.excluded_title_keywords
                )
                non_it_reason = (
                    None
                    if excluded_kw is not None
                    else find_non_it_title_reason(title)
                )
                if excluded_kw is not None or non_it_reason is not None:
                    skip_reason = (
                        f"Title exclusion keyword: {excluded_kw}"
                        if excluded_kw is not None
                        else str(non_it_reason)
                    )
                    db.update_status(
                        job_id=job_id,
                        status="skipped",
                        status_reason=skip_reason,
                    )
                    stats.skipped_title_filter += 1
                    logger.info(
                        "[SKIP] %s: %s @ %s",
                        skip_reason,
                        title,
                        company or "Unknown",
                    )
                    continue

                if (
                    site == "linkedin"
                    and settings.linkedin_fetch_description
                    and not description.strip()
                    and not li_fetcher.rate_limited
                ):
                    logger.info(
                        "[SCRAPE] Fetching LinkedIn full description: %s @ %s",
                        title,
                        company or "Unknown",
                    )
                    fetched_desc = li_fetcher.fetch_description(job_url)
                    if fetched_desc:
                        description = fetched_desc
                        extracted_email = extracted_email or extract_application_email(
                            description
                        )
                        db.update_description_and_email(
                            job_id=job_id,
                            description=description,
                            extracted_email=extracted_email,
                        )

                if matcher is None:
                    matcher = JobMatcher(settings, resume_text)
                logger.info(
                    "[MATCH] Evaluating via %s: %s @ %s (email=%s)",
                    matcher.model,
                    title,
                    company or "Unknown",
                    extracted_email or "none",
                )
                try:
                    evaluation = matcher.evaluate_job(
                        title=title,
                        company=company,
                        location=location,
                        site=site,
                        date_posted=date_posted,
                        description=description,
                    )
                except DailyQuotaExhaustedError as exc:
                    logger.warning(
                        "[WARN] Stopping AI evaluation early (daily quota reached); "
                        "remaining jobs stay pending in jobs.db. Details: %s",
                        exc,
                    )
                    break
                except Exception as exc:
                    stats.pipeline_errors += 1
                    logger.error(
                        "[ERROR] Gemini evaluation failed for '%s @ %s': %s",
                        title,
                        company or "Unknown",
                        exc,
                    )
                    db.update_status(
                        job_id=job_id,
                        status="error",
                        status_reason=f"Gemini error: {exc}",
                    )
                    continue

                score = int(evaluation.score)
                schedule_flag = (evaluation.schedule_flag or "OK").strip() or "OK"
                fit_summary = evaluation.fit_summary.strip()
                email_subject = evaluation.email_subject.strip()
                email_body = evaluation.email_body.strip()

                db.update_evaluation(
                    job_id=job_id,
                    extracted_email=extracted_email,
                    score=score,
                    schedule_flag=schedule_flag,
                    fit_summary=fit_summary,
                    email_subject=email_subject,
                    email_body=email_body,
                )
            else:
                score = int(row["score"])
                schedule_flag = str(row["schedule_flag"] or "OK")
                fit_summary = str(row["fit_summary"] or "")
                email_subject = str(row["email_subject"] or "")
                email_body = str(row["email_body"] or "")
                logger.info(
                    "[MATCH] Reusing cached evaluation (%d/10): %s @ %s",
                    score,
                    title,
                    company or "Unknown",
                )

            item = PreviewItem(
                title=title,
                company=company,
                location=location,
                site=site,
                date_posted=date_posted,
                job_url=job_url,
                score=score,
                schedule_flag=schedule_flag,
                fit_summary=fit_summary,
                extracted_email=extracted_email,
                email_subject=email_subject,
                email_body=email_body,
            )

            if score < settings.min_score:
                stats.skipped_low_score += 1
                db.update_status(
                    job_id=job_id,
                    status="skipped",
                    status_reason=f"Score {score} < MIN_SCORE {settings.min_score}",
                )
                preview_low_score.append(item)
                logger.info(
                    "[SKIP] Low score (%d/10, schedule=%s): %s @ %s",
                    score,
                    schedule_flag,
                    title,
                    company or "Unknown",
                )
                continue

            if extracted_email:
                if dry_run:
                    if stats.would_draft < max_drafts:
                        stats.would_draft += 1
                        item.status_note = "WOULD DRAFT (kept pending in jobs.db)"
                    else:
                        stats.deferred_max_drafts += 1
                        item.status_note = "DEFERRED (exceeds --max-drafts cap)"
                    db.update_status(
                        job_id=job_id,
                        status="scraped",
                        status_reason="dry_run_pending_draft",
                    )
                    preview_drafts.append(item)
                    _print_console_preview(item)
                    continue

                if stats.drafted >= max_drafts:
                    stats.deferred_max_drafts += 1
                    db.update_status(
                        job_id=job_id,
                        status="scraped",
                        status_reason="deferred_max_drafts",
                    )
                    logger.info(
                        "[DRAFT] Deferred (reached --max-drafts=%d): %s @ %s",
                        max_drafts,
                        title,
                        company or "Unknown",
                    )
                    continue

                if drafter is None:
                    drafter = GmailDrafter(
                        credentials_path=settings.credentials_path,
                        token_path=settings.token_path,
                        resume_path=settings.resume_path,
                    )

                try:
                    draft_id = drafter.create_draft(
                        to_email=extracted_email,
                        subject=email_subject,
                        body=email_body,
                    )
                except Exception as exc:
                    stats.pipeline_errors += 1
                    logger.error(
                        "[ERROR] Gmail draft creation failed for '%s @ %s': %s",
                        title,
                        company or "Unknown",
                        exc,
                    )
                    db.update_status(
                        job_id=job_id,
                        status="error",
                        status_reason=f"Gmail draft error: {exc}",
                    )
                    continue

                stats.drafted += 1
                db.update_status(
                    job_id=job_id,
                    status="drafted",
                    status_reason="gmail_draft_created",
                    gmail_draft_id=draft_id,
                )
                logger.info(
                    "[DRAFT] Created Gmail Draft (id=%s) | score=%d/10 | to=%s | %s @ %s",
                    draft_id,
                    score,
                    extracted_email,
                    title,
                    company or "Unknown",
                )
            else:
                appended = append_manual_apply_row(
                    settings.manual_apply_csv,
                    {
                        "title": title,
                        "company": company,
                        "location": location,
                        "site": site,
                        "date_posted": date_posted,
                        "score": score,
                        "schedule_flag": schedule_flag,
                        "fit_summary": fit_summary,
                        "job_url": job_url,
                        "email_subject": email_subject,
                    },
                    manual_keys,
                )
                db.update_status(
                    job_id=job_id,
                    status="manual_apply",
                    status_reason="queued_manual_apply_csv"
                    if appended
                    else "already_in_manual_apply_csv",
                )
                if appended:
                    stats.manual_apply += 1
                    logger.info(
                        "[MANUAL] Queued to %s (score=%d/10, schedule=%s): %s @ %s",
                        settings.manual_apply_csv.name,
                        score,
                        schedule_flag,
                        title,
                        company or "Unknown",
                    )
                else:
                    logger.info(
                        "[DUP] Already present in %s: %s @ %s",
                        settings.manual_apply_csv.name,
                        title,
                        company or "Unknown",
                    )
                preview_manual.append(item)

    if dry_run:
        write_dry_run_preview(
            settings.dry_run_preview_md,
            settings=settings,
            hours_old=hours_old,
            max_drafts=max_drafts,
            stats=stats,
            draft_items=preview_drafts,
            manual_items=preview_manual,
            low_score_items=preview_low_score,
        )
        logger.info(
            "[DRY-RUN] Preview report written to %s", settings.dry_run_preview_md.name
        )

    _print_summary_table(
        stats,
        dry_run=dry_run,
        min_score=settings.min_score,
        manual_csv_name=settings.manual_apply_csv.name,
    )
    return stats


def main() -> int:
    _configure_logging()
    settings = load_settings()
    args = _parse_args(
        default_max_drafts=settings.max_drafts,
        default_hours_old=settings.hours_old,
    )
    try:
        run_pipeline(
            settings,
            dry_run=bool(args.dry_run),
            max_drafts=int(args.max_drafts),
            hours_old=int(args.hours_old),
        )
    except KeyboardInterrupt:
        logger.warning("[WARN] Interrupted by user.")
        return 130
    except Exception as exc:
        logger.error("[ERROR] Fatal error: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

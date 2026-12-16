"""Entrypoint, run by cron every 4 hours.

    uv run python -m jobalert.run                 # normal run (what Railway's cron executes)
    uv run python -m jobalert.run --dry-run       # fetch + filter + print; no DB, no Telegram
    uv run python -m jobalert.run --sample-alerts 3   # also send 3 test alerts from stored jobs
    uv run python -m jobalert.run --only monday,upwind   # "gmail" = the email sources
"""
from __future__ import annotations

import argparse
import html
import logging
import sys
import time
from typing import Any

import httpx

from .ai.evaluate import TITLE_ONLY_MODE, evaluate_job, evaluate_title_only
from .ai.llm import LLM, TransientAIError
from .ai.profile import load_db_profile
from .collectors.registry import get_collector_class
from .config import CompanyConfig, Settings, load_companies, load_settings, require_env
from .db import Database
from .dedup import build_alias_map, fingerprint, normalize_title
from .enrich import BoardFinder
from .gmail.collect import PARSERS, collect_emails
from .gmail.imap import GmailReader
from .http import PoliteClient
from .job_page import fetch_description
from .location import LocationFilter
from .notify.telegram import AlertContent, TelegramClient
from .delivery import load_last_delivery, save_last_delivery, should_deliver
from .quiet import load_held, save_held

log = logging.getLogger("jobalert")


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs full request URLs at INFO, and Telegram URLs contain the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Check job sources and send Telegram alerts.")
    p.add_argument("--dry-run", action="store_true", help="fetch and filter only; no DB, no Telegram")
    p.add_argument("--sample-alerts", type=int, default=0, help="send N test alerts from stored jobs")
    p.add_argument("--only", default="", help="comma-separated company slugs to run ('gmail' = emails)")
    return p.parse_args(argv)


def _wanted(only: str) -> set[str]:
    return {s.strip() for s in only.split(",") if s.strip()}


def emails_wanted(only: str) -> bool:
    wanted = _wanted(only)
    return not wanted or "gmail" in wanted


def active_companies(companies: list[CompanyConfig], only: str) -> list[CompanyConfig]:
    wanted = _wanted(only)
    result = []
    for c in companies:
        if wanted and c.slug not in wanted:
            continue
        if not c.enabled:
            continue
        if get_collector_class(c.ats) is None:
            log.info("Skipping %s: no '%s' collector yet", c.slug, c.ats)
            continue
        result.append(c)
    return result


def make_http(settings: Settings) -> PoliteClient:
    h = settings.http
    return PoliteClient(h["user_agent"], h["min_delay_seconds"], h["timeout_seconds"], h["retries"])


# ---------------------------------------------------------------- dry run

def dry_run_emails(settings: Settings) -> None:
    cfg = settings.email
    reader = GmailReader(require_env("GMAIL_ADDRESS"), require_env("GMAIL_APP_PASSWORD"))
    try:
        for src in cfg.get("sources") or []:
            uids = reader.search(f"{src['query']} newer_than:{int(cfg.get('lookback_days', 3))}d")
            jobs = []
            for uid in uids:
                jobs.extend(PARSERS[src["parser"]](reader.fetch(uid)))
            print(f"\n[{src['name']} emails] {len(uids)} emails, {len(jobs)} jobs (incl. repeats)")
            for j in jobs[:5]:
                print(f"   - {j.title} | {j.company} | {j.location}")
                print(f"     {j.url}")
    finally:
        reader.close()


def dry_run(companies: list[CompanyConfig], settings: Settings, include_email: bool = False) -> int:
    http = make_http(settings)
    loc = LocationFilter(settings.location)
    for company in companies:
        collector = get_collector_class(company.ats)(company, http, {})
        try:
            jobs = collector.list_jobs()
        except Exception as exc:  # noqa: BLE001 - report and continue with other sources
            print(f"\n[{company.name}] FAILED: {exc}")
            continue
        kept = [j for j in jobs if loc.passes(j)]
        print(f"\n[{company.name}] ({company.ats}) fetched {len(jobs)}, kept {len(kept)} (Israel/remote)")
        for j in kept[:5]:
            desc = f"{len(j.description or '')} chars"
            print(f"   - {j.title} | {j.location} | {j.workplace_type} | desc {desc}")
            print(f"     {j.url}")
    http.close()
    if include_email and settings.email.get("enabled"):
        try:
            dry_run_emails(settings)
        except Exception as exc:  # noqa: BLE001
            print(f"\n[emails] FAILED: {exc}")
    return 0


# ---------------------------------------------------------------- real run

def collect_company(
    company: CompanyConfig, db: Database, http: PoliteClient, loc: LocationFilter,
    tg: TelegramClient, settings: Settings,
) -> dict[str, Any]:
    key = company.source_key
    state = db.get_source_state(key) or {}
    meta = dict(state.get("meta") or {})
    collector = get_collector_class(company.ats)(company, http, meta)
    closing = settings.closing

    try:
        jobs = collector.list_jobs()
    except Exception as exc:  # noqa: BLE001 - one broken source must not stop the others
        log.exception("Source %s failed", key)
        failures = db.record_source_failure(key, f"{type(exc).__name__}: {exc}", meta)
        if failures == closing["warn_after_failures"]:
            tg.send_message(
                f"⚠️ המקור <b>{html.escape(company.name)}</b> נכשל {failures} ריצות ברצף.\n"
                f"<code>{html.escape(str(exc)[:300])}</code>"
            )
        return {"error": str(exc)[:300]}

    kept = [j for j in jobs if loc.passes(j)]
    previous = state.get("last_count") or 0
    if not kept and previous > closing["min_previous_count"]:
        # Suspicious: a source that had jobs suddenly has none. Don't close anything.
        msg = f"returned 0 relevant jobs (had {previous}); not closing anything"
        log.warning("%s %s", key, msg)
        failures = db.record_source_failure(key, msg, meta)
        if failures == closing["warn_after_failures"]:
            tg.send_message(f"⚠️ המקור <b>{html.escape(company.name)}</b> מחזיר 0 משרות כבר {failures} ריצות.")
        return {"fetched": len(jobs), "kept": 0, "warning": msg}

    known = db.known_titles(collector.ats, company.slug)
    renamed = {j.job_key: known[j.job_key] for j in kept
               if j.job_key in known and normalize_title(j.title) != normalize_title(known[j.job_key]["title"])}
    # A renamed posting is treated like a new one: its details are read again (the old ones are stale).
    deferred = fetch_new_details(collector, kept, set(known) - set(renamed), key)

    # A source seen for the first time is baselined: its existing jobs are stored without alerts.
    first_time = state.get("last_success_at") is None
    rows = [(j, fingerprint(company.slug, j.title, j.location)) for j in kept
            if j.job_key not in deferred]
    new = db.upsert_jobs(rows, "baseline" if first_time else "pending")
    updated = 0
    for job, _ in rows:
        prev = renamed.get(job.job_key)
        # Only jobs already scored or sent; baseline/pending ones get scored with the new content anyway.
        if prev and prev["notify_status"] in ("sent", "skipped"):
            db.reopen_updated(prev["id"], prev["title"])
            log.info("%s: renamed posting, scoring again: %s -> %s", key, prev["title"], job.title)
            updated += 1

    closed = []
    if collector.complete_listing:
        closed = db.mark_missing(collector.ats, company.slug, [j.job_key for j in kept],
                                 closing["missed_runs_to_close"])
        on_close = settings.alerts.get("on_close", "delete")
        for c in closed:
            if not c["telegram_message_id"]:
                continue
            if on_close == "delete":
                if tg.delete_message(c["telegram_message_id"]):
                    # The alert is gone from the chat: if the job reopens, send it again.
                    db.forget_alert(c["job_id"])
            elif on_close == "mark":
                tg.mark_closed(c["telegram_message_id"], c["message_text"] or "")

    db.record_source_success(key, len(kept), meta)
    log.info("%s: fetched %d, kept %d, new %d, closed %d%s%s", key, len(jobs), len(kept), new,
             len(closed), " (baseline)" if first_time else "",
             f", {len(deferred)} deferred to next run" if deferred else "")
    result = {"fetched": len(jobs), "kept": len(kept), "new": new, "closed": len(closed),
              "baseline": first_time}
    if updated:
        result["updated"] = updated
    if deferred:
        result["deferred"] = len(deferred)
    return result


def fetch_new_details(collector: Any, kept: list, known: set, key: str) -> set[str]:
    """Fill in descriptions of new jobs. Returns the keys of jobs to leave for the next run.

    A rate limit (429) stops detail requests for this source: the job is not stored yet, so the
    next run sees it as new and tries again. Other errors keep the job without a description.
    """
    deferred: set[str] = set()
    for job in kept:
        if job.job_key in known or job.description:
            continue
        if deferred:  # rate limited earlier in this source: don't extend the block
            deferred.add(job.job_key)
            continue
        try:
            collector.fetch_details(job)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                log.warning("%s: rate limited reading job details; new jobs wait for the next run", key)
                deferred.add(job.job_key)
            else:
                log.warning("%s: could not read details of %s: %s", key, job.job_key, exc)
        except Exception as exc:  # noqa: BLE001 - one job's details must not stop the source
            log.warning("%s: could not read details of %s: %s", key, job.job_key, exc)
    return deferred


def unscored_sources(settings: Settings) -> list[str]:
    """Sources whose jobs skip the AI. Email jobs are scored unless email.score_with_ai is false."""
    if settings.email.get("score_with_ai", True):
        return []
    return list(settings.email_sources)


def evaluate_pending(
    db: Database, tg: TelegramClient, settings: Settings,
    http: PoliteClient | None = None, companies: list[CompanyConfig] | None = None,
) -> dict[str, Any]:
    """Run the AI filter + score on new jobs. Rejected or low-score jobs are marked skipped.

    Email jobs have no description: we read it from the job's page (the link in the email),
    else look for the same job on the company's own board, and score it normally if found;
    otherwise we estimate the score from the title alone.
    """
    ai = settings.ai
    stats = {"evaluated": 0, "rejected": 0, "below_min_score": 0, "duplicates": 0, "waiting": 0,
             "email_from_page": 0, "email_from_board": 0, "email_title_only": 0, "baseline_evaluated": 0}
    skip_sources = unscored_sources(settings)
    rows = db.jobs_to_evaluate("pending", ai["max_evaluations_per_run"], skip_sources)
    # Older jobs (baseline) get what is left of the AI budget. Email baseline jobs have no
    # description and are old emails, so they are never scored.
    email_list = list(settings.email_sources)
    baseline_budget = min(int(ai.get("baseline_per_run", 0) or 0), ai["max_evaluations_per_run"] - len(rows))
    baseline_rows = db.jobs_to_evaluate("baseline", baseline_budget, email_list) if baseline_budget > 0 else []
    if not rows and not baseline_rows:
        release_baseline(db, ai, stats, email_list)
        return stats
    email_sources = set(settings.email_sources)
    finder = None
    if http is not None and companies is not None and any(r["source"] in email_sources for r in rows):
        finder = BoardFinder(db, http, companies, build_alias_map(companies),
                             LocationFilter(settings.location), settings.email.get("board_lookup") or {})
    try:
        profile = load_db_profile(db)
        llm = LLM(require_env("ANTHROPIC_API_KEY"))
        for row in rows:
            if db.is_cross_source_duplicate(row["fingerprint"], row["source"]):
                db.set_notify_status(row["id"], "skipped")
                stats["duplicates"] += 1
                continue
            if row["source"] in email_sources and not row.get("description"):
                page_text = fetch_description(http, row["url"]) if http is not None else None
                found = None if page_text else (finder.find(row) if finder else None)
                if page_text:
                    db.set_description(row["id"], page_text, row["url"])
                    row = {**row, "description": page_text}
                    stats["email_from_page"] += 1
                    ev = evaluate_job(llm, profile, row, ai)
                elif found:
                    db.set_description(row["id"], found.description, found.board_url)
                    row = {**row, "description": found.description}
                    stats["email_from_board"] += 1
                    ev = evaluate_job(llm, profile, row, ai)
                else:
                    stats["email_title_only"] += 1
                    ev = evaluate_title_only(llm, profile, row, ai)
            else:
                ev = evaluate_job(llm, profile, row, ai)
            new_status = None
            if ev.decision == "reject":
                new_status = "skipped"
                stats["rejected"] += 1
            elif ev.score is not None and ev.score < ai.get("min_score_to_alert", 0):
                new_status = "skipped"
                stats["below_min_score"] += 1
            db.save_evaluation(row["id"], ev, new_status)
            stats["evaluated"] += 1
            log.info("AI: %s / %s -> %s %s%s", row["company"], row["title"], ev.decision,
                     ev.score if ev.score is not None else ev.reject_reason or "",
                     " (title only)" if ev.models.get("mode") == TITLE_ONLY_MODE else "")
        for row in baseline_rows:
            if db.is_cross_source_duplicate(row["fingerprint"], row["source"]):
                db.set_notify_status(row["id"], "skipped")
                stats["duplicates"] += 1
                continue
            ev = evaluate_job(llm, profile, row, ai)
            db.save_evaluation(row["id"], ev, None)   # released below, together with older backfill results
            stats["evaluated"] += 1
            stats["baseline_evaluated"] += 1
            log.info("AI (older job): %s / %s -> %s %s", row["company"], row["title"], ev.decision,
                     ev.score if ev.score is not None else ev.reject_reason or "")
    except TransientAIError as exc:
        # Temporary API trouble: the remaining jobs stay pending and are retried next run.
        log.warning("AI temporarily unavailable: %s", exc)
        stats["error"] = str(exc)[:300]
    except Exception as exc:  # noqa: BLE001 - e.g. missing key / profile / bad request
        log.exception("AI evaluation failed")
        stats["error"] = f"{type(exc).__name__}: {exc}"[:300]
    if "error" in stats:
        failures = db.record_source_failure("ai:evaluate", stats["error"], {})
        if failures == settings.closing["warn_after_failures"]:
            tg.send_message(f"⚠️ שלב ה-AI נכשל {failures} ריצות ברצף. משרות חדשות ממתינות.\n"
                            f"<code>{html.escape(stats['error'])}</code>")
    else:
        db.record_source_success("ai:evaluate", stats["evaluated"], {})
    stats["waiting"] = db.count_to_evaluate("pending", skip_sources)
    release_baseline(db, ai, stats, email_list)
    return stats


def release_baseline(db: Database, ai: dict[str, Any], stats: dict[str, Any], email_list: list[str]) -> None:
    """Evaluated older jobs become pending (sent with the next summary) or skipped."""
    if not int(ai.get("baseline_per_run", 0) or 0):
        return
    released, skipped = db.release_evaluated_baseline(ai.get("min_score_to_alert", 0))
    stats["baseline_released"], stats["baseline_skipped"] = released, skipped
    stats["baseline_left"] = db.count_to_evaluate("baseline", email_list)
    if released or skipped:
        log.info("Older jobs: %d sent to alerts, %d skipped, %d left to score",
                 released, skipped, stats["baseline_left"])


def send_pending_alerts(
    db: Database, tg: TelegramClient, limit: int, require_evaluation: bool,
    email_sources: dict[str, str] | None = None, no_ai_sources: list[str] | None = None,
    digest: bool = False,
) -> int:
    email_sources = email_sources or {}
    sent = 0
    rows = db.pending_alerts(limit, require_evaluation, no_ai_sources or [])
    if rows and digest:
        # One message with a sound; the alerts under it arrive silently.
        tg.send_message(f"📋 <b>סיכום משרות: {len(rows)} משרות חדשות</b>")
    for row in rows:
        borderline = row.get("decision") == "borderline"
        alert_id = db.claim_alert(row["id"], row["source"], row["fingerprint"], borderline)
        if alert_id is None:
            log.info("Skipping duplicate: %s / %s", row["company"], row["title"])
            continue
        content = AlertContent(
            job_id=row["id"], company=row["company"], title=row["title"],
            location=row["location"], workplace_type=row["workplace_type"], url=row["url"],
            score=row.get("score"), borderline=borderline, borderline_gaps=row.get("gaps_he"),
            reason_he=row.get("reason_he"), email_source=email_sources.get(row["source"]),
            estimated=row.get("eval_mode") == TITLE_ONLY_MODE,
            older_job=bool(row.get("older_job")),
            updated_from=row.get("updated_from"),
        )
        try:
            message_id, text = tg.send_alert(content, silent=digest)
        except Exception:  # noqa: BLE001
            log.exception("Telegram send failed for job %s; will retry next run", row["id"])
            db.release_alert(alert_id)
            continue
        db.complete_alert(alert_id, row["id"], message_id, text)
        sent += 1
    return sent


def send_samples(db: Database, tg: TelegramClient, n: int) -> None:
    # Test messages only: not recorded as alerts, so phase 2 still evaluates these jobs.
    for row in db.sample_baseline_jobs(n):
        tg.send_alert(AlertContent(
            job_id=row["id"], company=row["company"], title=row["title"], location=row["location"],
            workplace_type=row["workplace_type"], url=row["url"], is_test=True,
        ))


def baseline_summary(stats: dict[str, Any], companies: list[CompanyConfig]) -> str | None:
    names = {c.source_key: c.name for c in companies}
    lines = [f"• {html.escape(s.get('name') or names.get(k, k))}: {s['new']} משרות"
             for k, s in stats.items() if s.get("baseline")]
    if not lines:
        return None
    return (
        "📥 <b>התחלתי לעקוב אחרי:</b>\n" + "\n".join(lines) +
        "\n\nהמשרות הקיימות נשמרו בלי התראות. מעכשיו תקבל התראה על כל משרה חדשה ורלוונטית."
    )


def send_held_messages(db: Database, tg: TelegramClient) -> None:
    """Send the messages held during quiet hours, then clear them."""
    held = load_held(db)
    if not held:
        return
    tg.send_message(f"📨 <b>{len(held)} הודעות מערכת מאז הסיכום הקודם:</b>")
    for text in held:
        tg.send_message(text)
    save_held(db, [])


def real_run(companies: list[CompanyConfig], settings: Settings, sample_alerts: int,
             include_email: bool = True) -> int:
    db = Database(require_env("DATABASE_URL"))
    delivery_cfg = settings.alerts.get("delivery")
    last_delivery = load_last_delivery(db)
    if last_delivery is None and delivery_cfg and delivery_cfg.get("enabled", True):
        save_last_delivery(db)   # first run with delivery times: the next summary is at the next set time
    deliver = should_deliver(delivery_cfg, last_delivery)
    tg = TelegramClient(require_env("TELEGRAM_BOT_TOKEN"), require_env("TELEGRAM_CHAT_ID"),
                        settings.alerts["telegram_delay_seconds"],
                        tailor_button=bool(settings.alerts.get("tailor_button", False)),
                        quiet=not deliver)
    http = make_http(settings)
    loc = LocationFilter(settings.location)
    run_id = db.start_run()
    started = time.monotonic()
    stats: dict[str, Any] = {}
    try:
        if not tg.quiet:
            send_held_messages(db, tg)
        for company in companies:
            try:
                stats[company.source_key] = collect_company(company, db, http, loc, tg, settings)
            except Exception as exc:  # noqa: BLE001 - one broken source must not stop the run
                log.exception("Source %s failed", company.source_key)
                stats[company.source_key] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        if include_email:
            stats.update(collect_emails(db, tg, settings, load_companies()))
        summary = baseline_summary(stats, companies)
        if summary:
            tg.send_message(summary)
        if sample_alerts and not tg.quiet:
            send_samples(db, tg, sample_alerts)
        ai_on = bool(settings.ai.get("enabled"))
        if ai_on:
            stats["_ai"] = evaluate_pending(db, tg, settings, http, load_companies())
        sent = 0
        if tg.quiet:
            log.info("Not a delivery time: alerts stay pending until the next summary")
        else:
            sent = send_pending_alerts(db, tg, settings.alerts["max_per_run"], require_evaluation=ai_on,
                                       email_sources=settings.email_sources,
                                       no_ai_sources=unscored_sources(settings),
                                       digest=bool(delivery_cfg and delivery_cfg.get("enabled", True)))
            save_last_delivery(db)
        waiting = db.pending_count()
        stats["_alerts"] = {"sent": sent, "still_pending": waiting}
        stats["_seconds"] = round(time.monotonic() - started, 1)
        log.info("Done: %d alerts sent, %d pending for next run, %.1fs", sent, waiting, stats["_seconds"])
        db.finish_run(run_id, stats)
        return 0
    except Exception as exc:
        log.exception("Run failed")
        db.finish_run(run_id, stats, f"{type(exc).__name__}: {exc}"[:1000])
        return 1
    finally:
        if tg.held:
            try:
                save_held(db, load_held(db) + tg.held)
            except Exception:  # noqa: BLE001 - never hide the run's own error
                log.exception("Could not save %d held messages", len(tg.held))
        http.close()
        tg.close()
        db.close()


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    args = parse_args(argv)
    settings = load_settings()
    companies = active_companies(load_companies(), args.only)
    include_email = emails_wanted(args.only)
    if args.dry_run:
        return dry_run(companies, settings, include_email)
    return real_run(companies, settings, args.sample_alerts, include_email)


if __name__ == "__main__":
    sys.exit(main())

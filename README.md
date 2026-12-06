# job-alert

Personal job-alert tool. Every 4 hours it checks company career boards (through their ATS public APIs) and job-alert
emails in Gmail (LinkedIn, Jobify), stores jobs in Postgres, and sends new relevant jobs to Telegram.

## Run locally

```bash
uv sync
cp .env.example .env                              # then fill in the values yourself
uv run python -m jobalert.tools.migrate           # create tables (once)
uv run python -m jobalert.run --dry-run           # fetch + filter only, no DB / Telegram
uv run python -m jobalert.run                     # real run
uv run pytest                                     # tests
```

Flags: `--only monday,upwind` (`gmail` = the email sources), `--sample-alerts 3` (send test alerts from stored jobs).

Check Gmail access: `uv run python -m jobalert.tools.gmail_check`.

## How it works

- `config/companies.yaml`: the companies to watch. One collector per ATS, so a new company on a
  supported ATS is one config entry.
- `config/settings.yaml`: location filter (Israel + remote open to Israel), politeness delays, closing rules.
- A source seen for the first time is **baselined**: its existing jobs are stored without alerts.
  They are then scored a few per run (`ai.baseline_per_run`, with what is left of the AI budget after new jobs);
  relevant ones with score >= `min_score_to_alert` are sent like new jobs, marked "משרה ותיקה", the rest are skipped.
- Each job has a stable `job_key` (`ats:company:external_id`) and a cross-source `fingerprint`.
  A job is never alerted twice (`alerts.job_id` is unique), and the same job from a second source is skipped.
- A job missing from 2 successful runs in a row is marked closed, and its Telegram alert is deleted
  (`alerts.on_close`; Telegram lets a bot delete only messages newer than 48 hours, older ones stay).
  If the alert was deleted and the job reopens under the same id, it is sent again (with its existing AI score).
  A source that suddenly returns nothing never closes jobs, and a source failing 3 runs in a row sends a warning.

| ATS | Collector | Companies |
|---|---|---|
| Ashby | `jobalert/collectors/ashby.py` | monday.com, Moon Active |
| Comeet | `jobalert/collectors/comeet.py` | Upwind, ZIM, Fiverr |
| Lever (EU) | `jobalert/collectors/lever.py` | Mobileye |
| Greenhouse | `jobalert/collectors/greenhouse.py` | AppsFlyer, Taboola, Payoneer, NICE, Playtika |
| Eightfold | `jobalert/collectors/eightfold.py` | Amdocs |
| Workday | `jobalert/collectors/workday.py` | Palo Alto Networks (incl. CyberArk), NVIDIA, Intel |
| Oracle Recruiting Cloud | `jobalert/collectors/oracle_hcm.py` | Bank Discount |
| Careers page (HTML) | `jobalert/collectors/mizrahi.py` | Mizrahi-Tefahot |
| SmartRecruiters | `jobalert/collectors/smartrecruiters.py` | Wix |

### Job-alert emails (phase 3)

- Gmail is read over IMAP with an app password, **read-only** (mailbox opened with EXAMINE, bodies
  fetched with BODY.PEEK: nothing is marked read, moved or deleted). Sources are in `settings.yaml` → `email`.
- Parsers: `jobalert/gmail/parsers.py` (LinkedIn text part; Jobify HTML, weekly and legacy layouts; AllJobs HTML,
  the "new jobs" email and the daily digest).
- AllJobs: companies that hide their name show a sector instead; those jobs are stored as "חברה חסויה".
  The two AllJobs emails write the location differently (city vs. region), so a job already stored from
  one of them (same company + title, `same_jobs_as` in `settings.yaml`) is not stored again from the other.
- Emails have no job description. It is first read from the job's own page, the link in the email
  (`jobalert/job_page.py`: LinkedIn's public job posting, Jobify's job page; AllJobs pages are behind a
  bot wall and are not tried). Otherwise the email job is looked up on the company's own board
  (`jobalert/enrich.py`): its companies.yaml board if we track it, otherwise Greenhouse / Ashby / Lever
  probed by name, cached per company in `source_state` (`board:<company>`). If the same title is open
  there (in the alert area), the job gets the normal AI evaluation. Otherwise it gets a score estimated from
  the title only, shown as "ציון משוער". `min_score_to_alert` applies to both. Email jobs still go through
  cross-source dedup, so a job already sent from a company board is not sent again.
- Each email is recorded in `processed_emails` once its jobs are saved. An email the parser can't read
  is not recorded, so it is retried every run, and a Telegram warning is sent after 3 failing runs.
- The first run baselines what is already in the inbox (no alerts).

### Delivery times

Runs check every 4 hours, but Telegram messages go out only as a summary at the times in
`settings.yaml` → `alerts.delivery` (10:00, 15:00 and 20:00 Israel time), and never on Shabbat (Friday 16:30 to
Saturday 19:55, no summaries at night; that batch goes out on Saturday night). A summary is one header message with a sound,
followed by the job alerts sent silently. Warnings found between summaries are held and sent with the next one.

## Deploy (Railway)

Cron service, schedule `0 3,8,13,18,23 * * *` (UTC; 05:00, 10:00, 15:00, 20:00, 01:00 Israel winter time, so each summary time has a run), start command `python main.py`.
Variables: `DATABASE_URL`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `ANTHROPIC_API_KEY`,
`GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`.

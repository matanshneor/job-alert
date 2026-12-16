"""Run-level logic of collect_company with an in-memory DB that mirrors the SQL semantics."""
import httpx

from jobalert.collectors import registry
from jobalert.collectors.base import Collector
from jobalert.config import CompanyConfig
from jobalert.location import LocationFilter
from jobalert.run import collect_company

COMPANY = CompanyConfig("acme", "Acme", "fake", {})


class FakeCollector(Collector):
    ats = "fake"
    listing: list = []
    error: Exception | None = None
    detail_errors: dict = {}      # external_id -> exception raised by fetch_details
    detail_calls: list = []
    titles: dict = {}             # external_id -> title (default "Job <id>")

    def fetch_details(self, job):
        FakeCollector.detail_calls.append(job.external_id)
        if job.external_id in FakeCollector.detail_errors:
            raise FakeCollector.detail_errors[job.external_id]
        job.description = f"About job {job.external_id}"
        return job

    def list_jobs(self):
        if FakeCollector.error:
            raise FakeCollector.error
        return [self.make_job(external_id=i, title=FakeCollector.titles.get(i, f"Job {i}"), url=f"https://acme/{i}", location="Tel Aviv")
                for i in FakeCollector.listing]


class FakeDb:
    def __init__(self):
        self.state: dict = {}
        self.jobs: dict[str, dict] = {}
        self.alerts: dict[str, int] = {}   # job_key -> telegram message id

    def get_source_state(self, key):
        return self.state.get(key)

    def record_source_success(self, key, count, meta):
        self.state[key] = {"last_success_at": "now", "last_count": count, "meta": meta,
                           "consecutive_failures": 0}

    def record_source_failure(self, key, error, meta):
        s = self.state.setdefault(key, {"last_success_at": None, "last_count": None, "meta": meta,
                                        "consecutive_failures": 0})
        s["consecutive_failures"] += 1
        return s["consecutive_failures"]

    def existing_keys(self, source, slug):
        return set(self.jobs)

    def known_titles(self, source, slug):
        return {k: {"id": k, "title": j["title"], "notify_status": j["notify"]} for k, j in self.jobs.items()}

    def reopen_updated(self, job_id, old_title):
        self.alerts.pop(job_id, None)
        self.jobs[job_id].update(notify="pending", updated_from=old_title)

    def upsert_jobs(self, rows, status):
        new = 0
        for job, fp in rows:
            if job.job_key in self.jobs:
                self.jobs[job.job_key].update(missed=0, status="open", title=job.title)
            else:
                self.jobs[job.job_key] = {"missed": 0, "status": "open", "notify": status, "title": job.title}
                new += 1
        return new

    def mark_missing(self, source, slug, seen, n):
        closed = []
        for key, j in self.jobs.items():
            if j["status"] == "open" and key not in seen:
                j["missed"] += 1
                if j["missed"] >= n:
                    j["status"] = "closed"
                    closed.append({"job_id": key, "telegram_message_id": self.alerts.get(key),
                                   "message_text": "alert text"})
        return closed

    def forget_alert(self, job_key):
        del self.alerts[job_key]
        self.jobs[job_key]["notify"] = "pending"


class FakeTelegram:
    def __init__(self):
        self.messages, self.closed, self.deleted = [], [], []
        self.undeletable: set = set()      # message ids older than 48h

    def send_message(self, text, reply_markup=None):
        self.messages.append(text)
        return 1

    def mark_closed(self, message_id, text):
        self.closed.append(message_id)

    def delete_message(self, message_id):
        if message_id in self.undeletable:
            return False
        self.deleted.append(message_id)
        return True


def setup(monkeypatch):
    monkeypatch.setitem(registry.COLLECTORS, "fake", FakeCollector)
    FakeCollector.error = None
    FakeCollector.detail_errors = {}
    FakeCollector.detail_calls = []
    FakeCollector.titles = {}
    return FakeDb(), FakeTelegram()


def run_once(db, tg, settings, listing):
    FakeCollector.listing = listing
    return collect_company(COMPANY, db, None, LocationFilter(settings.location), tg, settings)


def test_first_run_is_baseline_then_new_jobs_are_pending(monkeypatch, settings):
    db, tg = setup(monkeypatch)
    stats = run_once(db, tg, settings, ["1", "2"])
    assert stats["baseline"] and stats["new"] == 2
    assert {j["notify"] for j in db.jobs.values()} == {"baseline"}
    stats = run_once(db, tg, settings, ["1", "2", "3"])
    assert not stats["baseline"] and stats["new"] == 1
    assert db.jobs["fake:acme:3"]["notify"] == "pending"


def test_job_closes_after_two_missed_runs_and_alert_is_deleted(monkeypatch, settings):
    monkeypatch.setitem(settings.alerts, "on_close", "delete")
    db, tg = setup(monkeypatch)
    run_once(db, tg, settings, ["1", "2"])
    db.alerts["fake:acme:2"] = 555
    run_once(db, tg, settings, ["1"])
    assert db.jobs["fake:acme:2"]["status"] == "open"          # one miss is not enough
    run_once(db, tg, settings, ["1"])
    assert db.jobs["fake:acme:2"]["status"] == "closed"
    assert tg.deleted == [555] and tg.closed == []


def test_reopened_job_is_sent_again_if_its_alert_was_deleted(monkeypatch, settings):
    monkeypatch.setitem(settings.alerts, "on_close", "delete")
    db, tg = setup(monkeypatch)
    run_once(db, tg, settings, ["1", "2"])
    db.jobs["fake:acme:2"]["notify"] = "sent"
    db.alerts["fake:acme:2"] = 555
    run_once(db, tg, settings, ["1"])
    run_once(db, tg, settings, ["1"])                            # closed, alert deleted
    assert tg.deleted == [555] and "fake:acme:2" not in db.alerts
    run_once(db, tg, settings, ["1", "2"])                       # reopened with the same id
    assert db.jobs["fake:acme:2"] == {"missed": 0, "status": "open", "notify": "pending", "title": "Job 2"}


def test_reopened_job_is_not_resent_if_its_old_alert_is_still_there(monkeypatch, settings):
    db, tg = setup(monkeypatch)
    run_once(db, tg, settings, ["1", "2"])
    db.jobs["fake:acme:2"]["notify"] = "sent"
    db.alerts["fake:acme:2"] = 555
    tg.undeletable.add(555)                                      # older than 48h
    run_once(db, tg, settings, ["1"])
    run_once(db, tg, settings, ["1"])
    run_once(db, tg, settings, ["1", "2"])
    assert db.alerts["fake:acme:2"] == 555
    assert db.jobs["fake:acme:2"]["notify"] == "sent"


def test_closed_job_alert_is_edited_when_on_close_is_mark(monkeypatch, settings):
    monkeypatch.setitem(settings.alerts, "on_close", "mark")
    db, tg = setup(monkeypatch)
    run_once(db, tg, settings, ["1", "2"])
    db.alerts["fake:acme:2"] = 555
    run_once(db, tg, settings, ["1"])
    run_once(db, tg, settings, ["1"])
    assert tg.closed == [555] and tg.deleted == []


def test_job_that_reappears_resets_its_miss_count(monkeypatch, settings):
    db, tg = setup(monkeypatch)
    run_once(db, tg, settings, ["1", "2"])
    run_once(db, tg, settings, ["1"])
    run_once(db, tg, settings, ["1", "2"])
    run_once(db, tg, settings, ["1"])
    assert db.jobs["fake:acme:2"]["status"] == "open"


def test_sudden_empty_listing_closes_nothing(monkeypatch, settings):
    db, tg = setup(monkeypatch)
    run_once(db, tg, settings, [str(i) for i in range(10)])
    for _ in range(3):
        stats = run_once(db, tg, settings, [])
        assert "warning" in stats
    assert all(j["status"] == "open" for j in db.jobs.values())
    assert len(tg.messages) == 1 and "0 משרות" in tg.messages[0]   # warned once, at 3 failures


def test_failing_source_warns_once_after_three_failures(monkeypatch, settings):
    db, tg = setup(monkeypatch)
    FakeCollector.error = RuntimeError("HTTP 500")
    for _ in range(4):
        stats = run_once(db, tg, settings, [])
        assert "error" in stats
    assert len(tg.messages) == 1 and "נכשל 3 ריצות" in tg.messages[0]


def http_error(status):
    request = httpx.Request("GET", "https://acme/job")
    return httpx.HTTPStatusError(f"HTTP {status}", request=request,
                                 response=httpx.Response(status, request=request))


def test_rate_limit_on_details_defers_new_jobs_to_next_run(monkeypatch, settings):
    db, tg = setup(monkeypatch)
    run_once(db, tg, settings, ["1"])
    FakeCollector.detail_errors = {"2": http_error(429)}
    FakeCollector.detail_calls = []
    stats = run_once(db, tg, settings, ["1", "2", "3"])
    assert FakeCollector.detail_calls == ["2"]                  # stopped asking after the 429
    assert stats["new"] == 0 and stats["deferred"] == 2
    assert set(db.jobs) == {"fake:acme:1"}
    FakeCollector.detail_errors = {}
    stats = run_once(db, tg, settings, ["1", "2", "3"])        # next run picks them up
    assert stats["new"] == 2 and "deferred" not in stats


def test_other_detail_error_keeps_the_job_without_description(monkeypatch, settings):
    db, tg = setup(monkeypatch)
    run_once(db, tg, settings, ["1"])
    FakeCollector.detail_errors = {"2": http_error(404)}
    stats = run_once(db, tg, settings, ["1", "2", "3"])
    assert stats["new"] == 2 and "deferred" not in stats


def test_renamed_posting_is_scored_and_sent_again(monkeypatch, settings):
    db, tg = setup(monkeypatch)
    run_once(db, tg, settings, ["1"])
    run_once(db, tg, settings, ["1", "2"])
    db.jobs["fake:acme:2"]["notify"] = "sent"
    db.alerts["fake:acme:2"] = 555
    FakeCollector.detail_calls = []
    FakeCollector.titles = {"2": "Administrative Assistant"}      # same link, new role
    stats = run_once(db, tg, settings, ["1", "2"])
    assert stats["updated"] == 1 and stats["new"] == 0
    job = db.jobs["fake:acme:2"]
    assert job["notify"] == "pending" and job["updated_from"] == "Job 2"
    assert job["title"] == "Administrative Assistant"
    assert "fake:acme:2" not in db.alerts
    assert FakeCollector.detail_calls == ["2"]                     # details read again


def test_small_title_change_is_not_an_update(monkeypatch, settings):
    db, tg = setup(monkeypatch)
    run_once(db, tg, settings, ["1"])
    run_once(db, tg, settings, ["1", "2"])
    db.jobs["fake:acme:2"]["notify"] = "sent"
    FakeCollector.titles = {"2": "Job 2 (M/F)"}                   # only a gender marker added
    stats = run_once(db, tg, settings, ["1", "2"])
    assert "updated" not in stats and db.jobs["fake:acme:2"]["notify"] == "sent"


def test_renamed_baseline_job_is_left_for_normal_scoring(monkeypatch, settings):
    db, tg = setup(monkeypatch)
    run_once(db, tg, settings, ["1"])
    FakeCollector.titles = {"1": "Something Else"}
    stats = run_once(db, tg, settings, ["1"])
    assert "updated" not in stats and db.jobs["fake:acme:1"]["notify"] == "baseline"


def test_closed_job_alert_is_kept_and_marked_by_default(monkeypatch, settings):
    db, tg = setup(monkeypatch)
    run_once(db, tg, settings, ["1", "2"])
    db.alerts["fake:acme:2"] = 555
    run_once(db, tg, settings, ["1"])
    run_once(db, tg, settings, ["1"])
    assert tg.closed == [555] and tg.deleted == []

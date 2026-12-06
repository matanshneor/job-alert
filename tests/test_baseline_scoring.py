"""Older (baseline) jobs are scored with what is left of the AI budget, then released or skipped."""
from types import SimpleNamespace

import jobalert.run as run


class FakeDb:
    def __init__(self, pending, baseline):
        self.pending, self.baseline = pending, baseline
        self.calls, self.saved, self.released = [], [], 0

    def jobs_to_evaluate(self, status, limit, exclude):
        self.calls.append((status, limit, list(exclude)))
        return (self.pending if status == "pending" else self.baseline)[:limit]

    def is_cross_source_duplicate(self, fp, source):
        return False

    def save_evaluation(self, job_id, ev, status):
        self.saved.append((job_id, status))

    def release_evaluated_baseline(self, min_score):
        self.released += 1
        return (1, 0)

    def count_to_evaluate(self, status, exclude):
        return 0

    def record_source_success(self, *a):
        pass


def _row(i, source="lever:mobileye"):
    return {"id": i, "source": source, "company": "Mobileye", "title": f"Job {i}",
            "description": "text", "fingerprint": f"fp{i}", "url": "u"}


def _settings(settings, per_run=15, max_eval=40):
    ai = {**settings.ai, "baseline_per_run": per_run, "max_evaluations_per_run": max_eval}
    return SimpleNamespace(ai=ai, email=settings.email, email_sources=settings.email_sources,
                           closing=settings.closing)


def _patch(monkeypatch):
    ev = SimpleNamespace(decision="alert", score=80, reject_reason=None, models={})
    monkeypatch.setattr(run, "load_db_profile", lambda db: None)
    monkeypatch.setattr(run, "LLM", lambda key: None)
    monkeypatch.setattr(run, "require_env", lambda name: "x")
    monkeypatch.setattr(run, "evaluate_job", lambda llm, profile, row, ai: ev)


def test_baseline_jobs_use_leftover_budget_and_are_released(monkeypatch, settings):
    _patch(monkeypatch)
    db = FakeDb([_row(1), _row(2)], [_row(10), _row(11), _row(12)])
    stats = run.evaluate_pending(db, None, _settings(settings, per_run=15, max_eval=4))
    assert ("baseline", 2, list(settings.email_sources)) in db.calls   # 4 - 2 new jobs
    assert db.saved == [(1, None), (2, None), (10, None), (11, None)]
    assert stats["baseline_evaluated"] == 2 and db.released == 1


def test_baseline_scored_even_when_no_new_jobs(monkeypatch, settings):
    _patch(monkeypatch)
    db = FakeDb([], [_row(10)])
    stats = run.evaluate_pending(db, None, _settings(settings))
    assert stats["baseline_evaluated"] == 1 and db.released == 1


def test_baseline_off(monkeypatch, settings):
    _patch(monkeypatch)
    db = FakeDb([], [_row(10)])
    run.evaluate_pending(db, None, _settings(settings, per_run=0))
    assert [c[0] for c in db.calls] == ["pending"] and db.released == 0

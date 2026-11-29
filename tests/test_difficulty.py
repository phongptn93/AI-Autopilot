"""Pre-run difficulty estimate: the pure judgement and the poller's one-shot advice."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from ai_autopilot.difficulty import (
    MIN_ITEMS,
    build_profiles,
    estimate,
    is_vague,
)
from ai_autopilot.models import TaskCategory, WorkItemInfo
from tests.test_poller_agent import _poller

T0 = datetime(2026, 11, 1, 8, 0, 0)
LONG = "x" * 200


def _run(item, *, cat="BackendTask", ok=True, retry=0, error=None, secs=600, done=True):
    return SimpleNamespace(
        work_item_id=item, category=cat, status="Success" if ok else "Failed",
        retry_count=retry, error=error, duration_seconds=secs,
        completed_at=T0 + timedelta(minutes=10) if done else None,
    )


def _history(struggling: int, total: int, cat="BackendTask", error="timed out", first=100):
    # ids start at ``first`` so a test can add hand-made items without colliding with them
    return [_run(first + i, cat=cat, ok=i >= struggling, error=error if i < struggling else None)
            for i in range(total)]


def test_a_category_that_usually_struggles_is_high_with_its_cause_and_remedy():
    profiles = build_profiles(_history(6, 10))
    est = estimate("BackendTask", LONG, "criteria", profiles)
    assert est.level == "high" and est.worth_saying
    assert any("6/10" in r and "60%" in r for r in est.reasons)
    assert any("hết thời gian" in r for r in est.reasons)
    assert any("Tách item" in a for a in est.advice)


def test_levels_follow_the_struggle_rate():
    assert estimate("BackendTask", LONG, "ac", build_profiles(_history(3, 10))).level == "medium"
    low = estimate("BackendTask", LONG, "ac", build_profiles(_history(1, 10)))
    assert low.level == "low" and not low.worth_saying


def test_too_little_history_is_unknown_never_low():
    profiles = build_profiles(_history(0, MIN_ITEMS - 1))      # all easy — but only 4 samples
    est = estimate("BackendTask", LONG, "ac", profiles)
    assert est.level == "unknown" and not est.worth_saying
    assert estimate("Bug", LONG, "ac", {}).level == "unknown"   # a category never seen


def test_a_retry_counts_as_struggling_and_running_items_are_ignored():
    runs = [_run(1, retry=1), _run(2, done=False), *_history(0, 3)]
    prof = build_profiles(runs)["BackendTask"]
    assert (prof.items, prof.struggled) == (4, 1)               # item 2 has no finished run


def test_a_thin_item_is_flagged_without_any_history():
    est = estimate("BackendTask", "", None, {})
    assert est.level == "unknown" and est.vague and est.worth_saying
    assert any("tiêu chí nghiệm thu" in a for a in est.advice)
    assert is_vague("short", None) and not is_vague("short", "AC: it works")
    assert not is_vague(LONG, None)                             # enough prose to build from


def test_a_clean_history_does_not_rescue_an_empty_brief():
    est = estimate("BackendTask", "", None, build_profiles(_history(0, 10)))
    assert est.level == "medium" and est.vague


# ── the poller hook ───────────────────────────────────────────────────────────


class _Repo:
    def __init__(self, rows, earlier=()):
        self.rows, self.earlier = rows, list(earlier)

    async def get_recent(self, count=50, **_):
        return self.rows

    async def get_by_work_item(self, _item_id):
        return self.earlier


def _item(desc=LONG, ac="criteria"):
    item = WorkItemInfo(id=7, title="t", work_item_type="Task", description=desc,
                        acceptance_criteria=ac)
    item.category = TaskCategory.BACKEND_TASK
    return item


async def test_a_risky_first_run_gets_one_comment_and_is_not_blocked():
    svc, c = _poller()
    c.execution_repo = _Repo(_history(7, 10))
    item = _item()
    await svc._advise_difficulty(item, item)
    await svc._advise_difficulty(item, item)                    # second call: silent
    assert len(c.ado.comments) == 1
    text = c.ado.comments[0][1]
    assert "dự báo" in text and "vẫn tiếp tục chạy" in text


async def test_no_comment_for_an_item_that_already_ran_or_when_nothing_is_wrong():
    svc, c = _poller()
    c.execution_repo = _Repo(_history(7, 10), earlier=[object()])
    await svc._advise_difficulty(_item(), _item())
    assert c.ado.comments == []
    svc2, c2 = _poller()
    c2.execution_repo = _Repo(_history(0, 10))
    await svc2._advise_difficulty(_item(), _item())
    assert c2.ado.comments == []


async def test_advice_can_be_turned_off_and_a_failing_read_costs_nothing():
    svc, c = _poller(difficulty_advice=False)
    c.execution_repo = _Repo(_history(7, 10))
    await svc._advise_difficulty(_item(), _item())
    assert c.ado.comments == []
    svc2, c2 = _poller()                                        # fake repo has no get_recent
    await svc2._advise_difficulty(_item(), _item())             # must not raise
    assert c2.ado.comments == []


# ── the Analytics table that explains the comment ─────────────────────────────


def test_the_table_uses_the_same_thresholds_and_hides_thin_samples():
    from ai_autopilot.dashboard.routes.analytics import _difficulty_rows

    rows = {r["category"]: r for r in _difficulty_rows(
        _history(7, 10, cat="BackendTask") + _history(1, 3, cat="Bug", first=500)
    )}
    be, bug = rows["BackendTask"], rows["Bug"]
    assert be["level"] == "high" and be["rate"] == 70 and be["cause"] == "hết thời gian"
    assert "Tách item" in be["remedy"]
    assert bug["level"] == "unknown" and bug["rate"] is None and not bug["enough"]
    assert _difficulty_rows(_history(7, 10))[0]["category"] == "BackendTask"     # worst first

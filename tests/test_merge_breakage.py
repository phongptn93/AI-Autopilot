"""A merged autopilot PR whose merge commit builds red is told to the item once."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from ai_autopilot import merge_breakage
from ai_autopilot.config import Settings
from ai_autopilot.data.entities import QualityKind
from ai_autopilot.models import WorkItemInfo
from ai_autopilot.services.state_sync import StateSyncService

NOW = datetime.now(UTC)


def _pr(pid, sha="abc", hours_ago=1, branch="refs/heads/feature/be/42-thing"):
    return {"pullRequestId": pid, "sourceRefName": branch,
            "closedDate": (NOW - timedelta(hours=hours_ago)).isoformat(),
            "lastMergeCommit": {"commitId": sha}}


def _build(bid, sha="abc", minutes_ago=30):
    return {"id": bid, "buildNumber": f"2026.{bid}", "sourceVersion": sha,
            "finishTime": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
            "definition": {"name": "CI"}, "_links": {"web": {"href": f"https://x/b/{bid}"}}}


def test_matches_only_on_the_exact_merge_commit():
    hits = merge_breakage.match([_pr(1, "abc"), _pr(2, "def")], [_build(9, "abc"), _build(8, "zzz")])
    assert [(h.pr_id, h.build_id) for h in hits] == [(1, 9)]


def test_newest_failed_build_of_the_commit_wins():
    hits = merge_breakage.match([_pr(1)], [_build(5, minutes_ago=90), _build(6, minutes_ago=10)])
    assert hits[0].build_id == 6


def test_old_or_commitless_merges_are_ignored():
    prs = [_pr(1, hours_ago=100), {"pullRequestId": 2, "closedDate": NOW.isoformat()}, _pr(3)]
    kept = merge_breakage.recent_merges(prs, since=NOW - timedelta(hours=48))
    assert [p["pullRequestId"] for p in kept] == [3]


class _Ado:
    def __init__(self):
        self.comments: list[tuple[int, str]] = []
        self.completed = [_pr(5)]
        self.failed = [_build(9)]
        self.item = WorkItemInfo(id=42, title="t", work_item_type="Task", state="Done",
                                 tags=["autopilot"])

    async def get_repositories(self):
        return [{"id": "r1"}]

    async def get_completed_pull_requests(self, repo_id):
        return self.completed

    async def get_pull_request_work_items(self, repo_id, pr_id):
        return [42]

    async def get_work_item(self, wid):
        return self.item

    async def get_builds_since(self, since, *, result="", top=300):
        return self.failed

    async def get_build_timeline(self, build_id):
        return {"records": [{"type": "Task", "result": "failed", "name": "dotnet build",
                             "log": {"id": 3}, "issues": [
                                 {"type": "error", "message": "error CS1002: ; expected"}]}]}

    async def get_build_log_tail(self, build_id, log_id, lines=120):
        return "error CS1002: ; expected"

    async def update_state(self, wid, state):
        return True

    async def add_tag(self, wid, tag):
        return None

    async def add_comment(self, wid, content):
        self.comments.append((wid, content))


class _Events:
    def __init__(self):
        self.rows: list[dict] = []

    async def recent(self, limit=200, kind="", **kw):
        return [SimpleNamespace(pr_id=r["pr_id"]) for r in self.rows if r["kind"] == kind]


class _Repo:
    def __init__(self, events):
        self._e = events

    async def record(self, **kw):
        self._e.rows.append(kw)


def _svc(**cfg):
    events = _Events()
    c = SimpleNamespace(config=Settings(auto_transition_enabled=True, trigger_tag="autopilot",
                                        **cfg),
                        ado=_Ado(), quality_events=events, quality_repo=_Repo(events))
    return StateSyncService(c), c


async def test_red_build_is_commented_once_and_recorded():
    svc, c = _svc()
    await svc._scan()
    red = [x for x in c.ado.comments if "Build đỏ" in x[1]]
    assert len(red) == 1 and red[0][0] == 42 and "#5" in red[0][1]
    assert c.quality_events.rows[0]["kind"] == QualityKind.POST_MERGE_RED
    await svc._scan()                                   # same PR, same build → silent
    assert len([x for x in c.ado.comments if "Build đỏ" in x[1]]) == 1


async def test_restart_does_not_repeat_the_comment():
    svc, c = _svc()
    await svc._scan()
    fresh = StateSyncService(c)                         # new process, same database
    c.ado.comments.clear()
    await fresh._scan()
    assert not [x for x in c.ado.comments if "Build đỏ" in x[1]]


async def test_green_or_unrelated_builds_say_nothing():
    svc, c = _svc()
    c.ado.failed = [_build(9, sha="other")]
    await svc._scan()
    assert not [x for x in c.ado.comments if "Build đỏ" in x[1]]


async def test_flag_off_and_dry_run_are_silent():
    for cfg in ({"post_merge_build_watch": False}, {"dry_run": True}):
        svc, c = _svc(**cfg)
        await svc._scan()
        assert not [x for x in c.ado.comments if "Build đỏ" in x[1]], cfg


async def test_a_failing_build_read_never_breaks_the_scan():
    svc, c = _svc()

    async def boom(*a, **k):
        raise RuntimeError("ado down")

    c.ado.get_builds_since = boom
    await svc._scan()                                   # must not raise

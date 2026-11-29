"""Which merged autopilot PR broke the build on the target branch.

Pure and deterministic — no I/O, no model. A PR's merge commit is what the target
branch's CI builds, so a FAILED build whose ``sourceVersion`` equals a recently merged
autopilot PR's ``lastMergeCommit`` is that PR's build going red. Matching on the exact
commit is deliberate: "the build that failed around then" would blame a PR for someone
else's push.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ai_autopilot.ci_triage import _dt


@dataclass(frozen=True)
class Breakage:
    pr: dict[str, Any]
    build: dict[str, Any]

    @property
    def pr_id(self) -> int:
        return int(self.pr.get("pullRequestId") or 0)

    @property
    def build_id(self) -> int:
        return int(self.build.get("id") or 0)


def merge_commit(pr: dict[str, Any]) -> str:
    return str((pr.get("lastMergeCommit") or {}).get("commitId") or "")


def recent_merges(prs: list[dict[str, Any]], *, since: datetime) -> list[dict[str, Any]]:
    """Completed PRs closed at/after ``since`` that carry a merge commit."""
    out = []
    for pr in prs:
        closed = _dt(pr.get("closedDate"))
        if closed is not None and closed >= since and merge_commit(pr):
            out.append(pr)
    return out


def match(prs: list[dict[str, Any]], failed_builds: list[dict[str, Any]]) -> list[Breakage]:
    """Each PR whose merge commit has a failed build, paired with the NEWEST such build."""
    by_commit: dict[str, dict[str, Any]] = {}
    for b in failed_builds:
        sha = str(b.get("sourceVersion") or "")
        if not sha:
            continue
        prev = by_commit.get(sha)
        if prev is None or (_dt(b.get("finishTime")) or datetime.min.replace(tzinfo=UTC)) > (
                _dt(prev.get("finishTime")) or datetime.min.replace(tzinfo=UTC)):
            by_commit[sha] = b
    return [Breakage(pr, by_commit[merge_commit(pr)]) for pr in prs
            if merge_commit(pr) in by_commit]


def window_start(hours: int) -> datetime:
    return datetime.now(UTC) - timedelta(hours=max(1, hours))

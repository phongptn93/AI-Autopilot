"""How likely is this item to be a hard one — judged from what happened to its kind before.

Most of the money the autopilot loses is spent on items that were never going to work in a
single run: too big, too vague. By the time a run has timed out or failed the gate, the
tokens are gone. This reads the run history for the item's *category* and says, before the
run starts, whether that kind of item usually struggles — and what usually goes wrong.

Pure on purpose (rows in → estimate out), like ``north_star``. Two honesty rules:

* **No history, no verdict.** Under :data:`MIN_ITEMS` finished items of the same category the
  level is ``unknown`` — never ``low``. "We have not seen enough" is a different sentence
  from "this is easy", and a number from three samples is a guess wearing a percentage.
* **Advisory only.** It names a risk and a lever; it never blocks, reorders or fails a run.

A text check on the item itself (empty description, no acceptance criteria) is kept apart
from the history, because it is a fact about *this* item and needs no sample to be true.
"""

from __future__ import annotations

import statistics
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

from ai_autopilot.north_star import classify_failure, failure_remedy

#: Fewer finished items than this in a category → the history says nothing.
MIN_ITEMS = 5
#: Share of items that struggled (any failed run, or a retry) at which a category is risky.
HIGH_RATE = 50
MEDIUM_RATE = 25
#: A description shorter than this, with no acceptance criteria, is too thin to build from.
THIN_DESCRIPTION_CHARS = 80

LEVELS = ("unknown", "low", "medium", "high")


@dataclass
class Profile:
    category: str
    items: int = 0           # items with at least one FINISHED run
    struggled: int = 0       # …of which had a failed run or a retry
    seconds: list[float] = field(default_factory=list)
    causes: Counter = field(default_factory=Counter)

    @property
    def rate(self) -> int | None:
        return round(100 * self.struggled / self.items) if self.items else None

    @property
    def median_seconds(self) -> float | None:
        return statistics.median(self.seconds) if self.seconds else None

    @property
    def top_cause(self) -> str:
        return self.causes.most_common(1)[0][0] if self.causes else ""


@dataclass
class Estimate:
    level: str = "unknown"
    reasons: list[str] = field(default_factory=list)
    advice: list[str] = field(default_factory=list)
    vague: bool = False

    @property
    def worth_saying(self) -> bool:
        """Only a high-risk history, or an item too thin to build from, is worth a comment."""
        return self.level == "high" or self.vague


def _status(run) -> str:
    st = getattr(run, "status", "")
    return str(getattr(st, "value", st) or "")


def build_profiles(runs: Iterable) -> dict[str, Profile]:
    """One :class:`Profile` per category, from execution rows (any order)."""
    by_item: dict[int, list] = {}
    for r in runs:
        by_item.setdefault(int(getattr(r, "work_item_id", 0) or 0), []).append(r)

    out: dict[str, Profile] = {}
    for item_runs in by_item.values():
        finished = [r for r in item_runs if getattr(r, "completed_at", None) is not None]
        if not finished:
            continue            # still running: its outcome is not known yet
        cat = str(getattr(finished[0], "category", "") or "Unknown")
        prof = out.setdefault(cat, Profile(cat))
        prof.items += 1
        failed = [r for r in finished if _status(r) == "Failed"]
        retried = any(int(getattr(r, "retry_count", 0) or 0) for r in item_runs)
        if failed or retried:
            prof.struggled += 1
        for r in failed:
            prof.causes[classify_failure(getattr(r, "error", None))] += 1
        for r in finished:
            secs = float(getattr(r, "duration_seconds", 0) or 0)
            if secs > 0:
                prof.seconds.append(secs)
    return out


def is_vague(description: str | None, acceptance_criteria: str | None) -> str:
    """Why this item is too thin to build from, or "" when it is not."""
    desc = (description or "").strip()
    ac = (acceptance_criteria or "").strip()
    if not desc and not ac:
        return "không có mô tả và không có tiêu chí nghiệm thu"
    if not ac and len(desc) < THIN_DESCRIPTION_CHARS:
        return f"mô tả chỉ {len(desc)} ký tự và không có tiêu chí nghiệm thu"
    return ""


def estimate(
    category: str, description: str | None, acceptance_criteria: str | None,
    profiles: dict[str, Profile],
) -> Estimate:
    est = Estimate()
    prof = profiles.get(category)
    if prof is None or prof.items < MIN_ITEMS:
        seen = prof.items if prof else 0
        est.reasons.append(
            f"chưa đủ lịch sử cho loại '{category}' ({seen}/{MIN_ITEMS} item) — không đoán"
        )
    else:
        rate = prof.rate or 0
        est.level = "high" if rate >= HIGH_RATE else "medium" if rate >= MEDIUM_RATE else "low"
        est.reasons.append(
            f"{prof.struggled}/{prof.items} item loại '{category}' từng lỗi hoặc phải chạy lại "
            f"({rate}%)"
        )
        cause = prof.top_cause
        if cause and est.level in ("high", "medium"):
            est.reasons.append(f"lý do thường gặp: {cause}")
            remedy = failure_remedy(cause)
            if remedy:
                est.advice.append(remedy)

    why = is_vague(description, acceptance_criteria)
    if why:
        est.vague = True
        est.reasons.append(f"item này thiếu thông tin: {why}")
        est.advice.append("Bổ sung tiêu chí nghiệm thu trước khi chạy để agent không phải đoán.")
        if est.level == "low":
            est.level = "medium"        # a clean history does not rescue an empty brief
    return est

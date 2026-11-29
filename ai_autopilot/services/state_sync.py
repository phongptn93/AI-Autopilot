"""Auto state transitions: merged PR → work-item state, deploy, and parent roll-up.

Opt-in (``auto_transition_enabled``). All three are best-effort and idempotent:

- **Merge → state**: when a PR the autopilot opened is completed (merged), move
  its work item to the merge state and mark it done. The item is the one ADO has
  LINKED to the PR, falling back to an id in the branch name — reading the name alone
  dropped every branch not shaped ``<id>-slug`` without a word in the log.
- **Deploy → state**: a fresh successful deploy build advances the items sitting in
  their merge state. The "last build seen" watermark is PERSISTED — held in memory it
  was re-baselined on every restart, so a deploy that succeeded while the autopilot
  was down was swallowed and the items it shipped stayed in their merge state.
- **Parent roll-up**: the parent follows its least-advanced child, per the
  ``"Child = Parent"`` map.

Every target state is resolved **per work-item type** through ``ai_autopilot.flows``
(falling back to the flat settings), because an ADO state belongs to a type: setting
``Ready to Deploy`` on a Requirement is rejected outright. A rejected transition now
stops the rest of its outcome — tagging an item done and commenting "marked it done"
when the state never moved left the board lying and the poller skipping the item
forever.

Only touches work items carrying a trigger tag, and never writes in ``dry_run``. A
merged PR that advances nothing says so once per PR, aggregated into one line per
scan: the gates all fail by returning early, and their silence is what makes "it was
merged and the card never moved" impossible to answer from the log.
"""

from __future__ import annotations

import asyncio
import contextlib
import html

from ai_autopilot import ci_triage, merge_breakage
from ai_autopilot.config import matches_user
from ai_autopilot.container import Container
from ai_autopilot.data.entities import QualityKind
from ai_autopilot.flows import (
    resolve_rollup,
    resolve_state,
    resolve_tag,
    rollup_entries,
    should_comment,
    stage_configured,
)
from ai_autopilot.logging_config import describe_exc, get_logger
from ai_autopilot.models import WorkItemInfo
from ai_autopilot.services.pr_feedback import is_bot_branch, parse_work_item_id

_POLL_INTERVAL_SECONDS = 90

# Watermark name in ``sync_markers``. Persisted rather than in-memory: see _check_deploys.
_DEPLOY_MARKER = "last_deploy_build"


def items_awaiting_deploy(tagged: list[WorkItemInfo], cfg: object, scope=None) -> list[int]:
    """Ids of tagged items sitting in their own merge state (merged, awaiting deploy).

    Resolved per item: with per-type flows the "merged" state differs by work-item type
    (``Ready to Deploy`` for a Task, ``Implement Done`` for a Requirement), so a single
    state comparison would only ever find one type's items. ``scope`` (optional) narrows
    the config to the item's own project first, for instances serving several.
    """
    out: list[int] = []
    for item in tagged:
        item_cfg = scope(item) if scope else cfg
        target = resolve_state(item_cfg, "on_merge", item.work_item_type).strip().lower()
        if target and (item.state or "").strip().lower() == target:
            out.append(item.id)
    return out


def already_at_or_past_merge(state: str, cfg: object, work_item_type: str = "") -> bool:
    """True if an item is already at or past the merge state — i.e. its state is this
    type's merge state, its deploy state, or any ``done_states`` entry.

    The merge→state transition must never pull such an item BACKWARD. A merged PR
    stays ``completed`` forever, so without this guard a restart (which clears the
    in-memory dedup) re-applies the merge state to items that had already advanced
    (e.g. an item at "Ready to Testing" yanked back to "Ready to Deploy")."""
    s = (state or "").strip().lower()
    if not s:
        return False
    advanced = {
        resolve_state(cfg, "on_merge", work_item_type),
        resolve_state(cfg, "on_deploy", work_item_type),
        *(getattr(cfg, "done_states", None) or []),
    }
    return s in {x.strip().lower() for x in advanced if x and x.strip()}


def parse_rollup_map(entries: list[str]) -> list[tuple[str, str]]:
    """Parse ``["Child = Parent", ...]`` into ordered (child_state, parent_state)
    pairs. An entry without ``=``/``:`` maps a state to itself (same name)."""
    pairs: list[tuple[str, str]] = []
    for entry in entries:
        sep = "=" if "=" in entry else (":" if ":" in entry else "")
        child, parent = (entry.split(sep, 1) if sep else (entry, entry))
        child, parent = child.strip(), parent.strip()
        if child and parent:
            pairs.append((child, parent))
    return pairs


# How far through a workflow each ADO state category sits. This is the progression the
# roll-up ranks children by, and it comes from the PROCESS TEMPLATE rather than from us:
# every template assigns each of its states to one of these, which is exactly the
# "how far along is this" question a roll-up asks.
#
# It replaces ranking by the order the lines happened to be written in. That order came
# from the editor, and the editor sorted the child states ALPHABETICALLY — so the
# alphabet was the workflow. On a real board that made "Deferred" (last letter-wise) the
# most advanced state a child could be in, so a child parked there never held its parent
# back, and "Awaiting Clarification" outranked "Approved". Nobody wrote that rule; it
# fell out of `sorted()`.
_CATEGORY_RANK = {
    "proposed": 0,
    "inprogress": 1,
    "resolved": 2,
    "completed": 3,
}
# Not a rank at all. A cancelled or deferred child is not slow work, it is work that is
# no longer in the flow, and ranking it either way is wrong: rank it low and one
# abandoned child pins the parent open forever; rank it high and it silently counts as
# finished.
_CATEGORY_OUT_OF_FLOW = "removed"


def _out_of_flow(state: str, categories: dict[str, str] | None) -> bool:
    """Is this child state one the process template puts OUTSIDE the workflow?"""
    if not categories:
        return False
    return (categories.get(state.strip(), "") or "").strip().lower() == _CATEGORY_OUT_OF_FLOW


def _in_flow_children(
    children: list[WorkItemInfo], categories: dict[str, str] | None
) -> list[WorkItemInfo]:
    return [c for c in children if not _out_of_flow(c.state or "", categories)]


def unmapped_child_states(
    children: list[WorkItemInfo], pairs: list[tuple[str, str]],
    categories: dict[str, str] | None = None,
) -> list[str]:
    """Child states the roll-up map doesn't cover — the reason a roll-up does nothing.

    A single missing line silently disables roll-up for the whole parent (see
    ``parent_rollup_target``), and until this was surfaced there was no way to tell an
    incomplete map from a parent that was simply up to date.

    Out-of-flow states are not reported: the roll-up skips those children, so naming
    them here would send somebody off to map a state that is deliberately ignored.
    """
    known = {child.strip().lower() for child, _ in pairs}
    return sorted({
        (c.state or "").strip() for c in _in_flow_children(children, categories)
        if (c.state or "").strip() and (c.state or "").strip().lower() not in known
    })


def parent_rollup_target(
    children: list[WorkItemInfo], pairs: list[tuple[str, str]],
    categories: dict[str, str] | None = None,
) -> str | None:
    """Parent's target state = the parent-state mapped from the LEAST-advanced child.

    "One child is still Active, so the parent is still Active; every child is Closed, so
    the parent is Closed" — the rule reads off the slowest child, not off a state every
    child happens to share.

    ``pairs`` is the child→parent map. ``categories`` maps a state name to its ADO state
    category and is what ORDERS the children; pass it whenever it can be read. Without
    it this falls back to the order the lines are written in, which is what shipped
    before and is only right by accident — see ``_CATEGORY_RANK``.

    Returns None — leave the parent alone — when:
      * there are no children, or no map;
      * a child sits in a state the map does not cover, because a child whose stage is
        unknown could be the slowest one and advancing past it would be a guess
        (``unmapped_child_states`` names it);
      * every child is out of flow, because then there is nothing to roll up. That is
        NOT the same as "all done", and reporting the parent finished because its only
        children were cancelled is how a parent closes with its work still undone.
    """
    if not children or not pairs:
        return None
    in_flow = _in_flow_children(children, categories)
    if not in_flow:
        return None
    order = {child.strip().lower(): (i, parent) for i, (child, parent) in enumerate(pairs)}
    best: tuple[tuple[int, int], str] | None = None   # (rank, parent state) of the slowest
    for child in in_flow:
        state = (child.state or "").strip()
        entry = order.get(state.lower())
        if entry is None:
            return None  # a child outside the map → leave the parent alone
        row_index, parent_state = entry
        if categories:
            # Category first, the author's own line order only as a tie-break WITHIN a
            # category — two InProgress states still need an order, and the person who
            # wrote the map is the one who knows it.
            cat = (categories.get(state, "") or "").strip().lower()
            rank = (_CATEGORY_RANK.get(cat, 0), row_index)
        else:
            rank = (row_index, 0)
        if best is None or rank < best[0]:
            best = (rank, parent_state)
    return best[1] if best else None


class StateSyncService:
    def __init__(self, c: Container) -> None:
        self._c = c
        self._config = c.config
        self._log = get_logger("services.state_sync")
        self._merged: set[int] = set()   # PR ids already transitioned
        self._parent_targets: dict[int, str] = {}  # parent id → last state we rolled it to
        # Newest deploy build seen. None = "not known yet" and is NOT the same as 0:
        # it is what makes the first sighting a baseline instead of a transition.
        # Per deploy scope (pipeline+branch), restored from disk in _run. One number for
        # the whole instance let a build on one workspace's branch advance another
        # workspace's items — see _check_deploys.
        self._last_deploy_build: dict[str, int] = {}
        self._task: asyncio.Task | None = None
        # Merged PRs this loop walked past, already explained once. Every gate below
        # used to return in silence, so "it was merged and the card never moved" left
        # nothing in the log to read — the question could only be answered by reading
        # the source. A marker set keeps the steady state quiet (a shared repo is full
        # of completed PRs that are none of our business) while still answering it.
        self._skipped: set[int] = set()
        self._skipped_new: list[tuple[str, str]] = []
        # Deploy scopes that have already complained about finding no build: once each,
        # not every 90s, and not once for the instance — two workspaces can be wrong for
        # two different reasons and each has to say so.
        self._warned_no_builds: set[str] = set()
        # Persisted dedup (survives restarts). Optional so tests can omit it.
        self._sync_repo = getattr(c, "sync_repo", None)

    def start(self) -> None:
        if not self._config.auto_transition_enabled:
            self._log.info("auto state transitions disabled")
            return
        self._task = asyncio.create_task(self._run(), name="state-sync")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def _ado(self, item_or_project=None):
        """The ADO client that owns this item. The machine's own unless a workspace
        declared its own organization.

        Work-item writes MUST go through this: an item discovered in a second
        organization whose state is then updated on the first either 404s or — far
        worse, and the reason this is not a nicety — lands on a same-named project in
        the wrong org. Repository, build and pull-request calls deliberately stay on
        the default connection; cross-org PRs are a separate question this does not
        pretend to answer.
        """
        project = getattr(item_or_project, "project", item_or_project) or ""
        resolve = getattr(self._c, "ado_for", None)
        return resolve(str(project)) if resolve is not None else self._c.ado

    async def _run(self) -> None:
        self._log.info("state-sync started — merged PRs → state, parent roll-up")
        await self._restore()
        while True:
            try:
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                await self._scan()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._log.error("state-sync cycle failed", error=describe_exc(exc))

    async def _restore(self) -> None:
        """Reload from disk everything this loop must not forget across a restart.

        Both memories exist for the same reason and fail in opposite directions: without
        the merged-PR set a restart re-applies the merge state to items that have since
        moved ON; without the deploy watermark it re-baselines and swallows the deploy
        that shipped while it was down.
        """
        if self._sync_repo is None:
            return
        with contextlib.suppress(Exception):
            self._merged = await self._sync_repo.seen_merged_prs()
            self._log.info("state-sync: restored merged-PR memory", count=len(self._merged))
        with contextlib.suppress(Exception):
            for key, _scoped in self._deploy_scopes():
                mark = await self._sync_repo.get_marker(self._marker_name(key))
                if mark is None and self._marker_name(key) != _DEPLOY_MARKER:
                    # A scope that has never run gets seeded from the instance-wide
                    # watermark this install used before deploys were tracked per scope.
                    # Without that it would baseline on its next scan — which is safe —
                    # but seeding also stops it treating a months-old build as new if its
                    # pipeline has not run since.
                    mark = await self._sync_repo.get_marker(_DEPLOY_MARKER)
                if mark is not None:
                    self._last_deploy_build[key] = mark
            if self._last_deploy_build:
                self._log.info("state-sync: restored deploy watermark",
                               scopes=len(self._last_deploy_build),
                               builds=sorted(self._last_deploy_build.values()))

    async def _scan(self) -> None:
        c, cfg = self._c, self._config
        # A. merged PRs → transition the work item.
        completed: list[tuple[str, dict]] = []
        for repo in await c.ado.get_repositories():
            repo_id = repo.get("id")
            if not repo_id:
                continue
            for pr in await c.ado.get_completed_pull_requests(repo_id):
                await self._handle_merged_pr(repo_id, pr)
                completed.append((repo_id, pr))
        self._flush_skipped()
        await self._watch_merged_builds(completed)
        # B. parent roll-up: sweep the parents of every tagged item.
        # Gated on the flat map OR any flow's own lines — an installation that configured
        # roll-up only per type must not find the whole sweep switched off.
        if cfg.parent_rollup_map or rollup_entries(cfg):
            try:
                tagged = await c.ado.get_all_tagged_work_items()
            except Exception as exc:  # noqa: BLE001
                self._log.warning("state-sync: fetch tagged failed", error=describe_exc(exc))
                tagged = []
            # A parent lives in the same project as its children — ADO cannot link a
            # hierarchy across projects — so the child's project is the parent's, and
            # it is the only thing here that knows which organization to ask.
            seen_parents: dict[int, str] = {}
            for child in tagged:
                if child.parent_id:
                    seen_parents.setdefault(child.parent_id, child.project or "")
            for parent_id, project in seen_parents.items():
                await self._maybe_roll_up_parent(parent_id, project)
        # C. deploy: a fresh successful deploy build → items awaiting deploy are deployed.
        if stage_configured(cfg, "on_deploy") and stage_configured(cfg, "on_merge"):
            await self._check_deploys()
        # D. bound the merged-PR memory (in-RAM set + persisted table) so neither
        # grows unbounded over the project's life. ADO only re-surfaces recent
        # completed PRs, so keeping the newest _MERGED_CAP ids is safe.
        await self._bound_merged()

    _MERGED_CAP = 5000

    async def _bound_merged(self) -> None:
        if len(self._merged) > self._MERGED_CAP:
            self._merged = set(sorted(self._merged)[-self._MERGED_CAP:])
        with contextlib.suppress(Exception):  # best-effort — never block the loop
            await self._sync_repo.prune_merged_prs(self._MERGED_CAP)

    def _marker_name(self, key: str) -> str:
        """The ``sync_markers`` row holding one scope's watermark.

        The scope the ROOT config resolves to keeps the original, unsuffixed name — so
        every install that has not split into workspaces reads the watermark it already
        had, and upgrading to per-scope tracking replays nothing. Extra scopes get a row
        of their own.
        """
        if key == self._deploy_key(self._config):
            return _DEPLOY_MARKER
        return f"{_DEPLOY_MARKER}:{key}"

    @staticmethod
    def _deploy_key(scoped) -> str:
        """The pipeline+branch a scope watches, as one stable string.

        Two workspaces that deploy from the same pipeline and branch are one scope —
        they genuinely do ship together, and giving them separate watermarks would make
        the second one advance its items a scan late for no reason.
        """
        branch = (getattr(scoped, "deploy_branch", "")
                  or getattr(scoped, "base_branch", "") or "").strip().lower()
        return f"{getattr(scoped, 'deploy_pipeline_id', 0) or 0}|{branch}"

    def _deploy_scopes(self) -> list[tuple[str, object]]:
        """Every distinct pipeline+branch this instance must watch, with its config.

        The root config plus one per enabled workspace. Derived from configuration, not
        from the items currently awaiting a deploy: a scope with nothing waiting still
        has to move its watermark, or the next build to arrive would look "new" relative
        to an ancient one and ship a batch of items that merged long after it.
        """
        cfg = self._config
        candidates = [cfg]
        for ws in (getattr(cfg, "workspaces", None) or []):
            if not getattr(ws, "enabled", True):
                continue
            projects = getattr(ws, "ado_projects", None) or []
            if projects:
                # One project is enough: a workspace's overrides are the same for every
                # project routed to it.
                candidates.append(cfg.scoped_for_project(projects[0]))
        out: list[tuple[str, object]] = []
        seen: set[str] = set()
        for scoped in candidates:
            key = self._deploy_key(scoped)
            if key not in seen:
                seen.add(key)
                out.append((key, scoped))
        return out

    async def _check_deploys(self) -> None:
        """Advance items that shipped — per deploy scope, not per instance.

        This used to ask for builds ONCE, on the root config's pipeline and branch, and
        then advance every tagged item sitting in its merge state regardless of which
        project it belonged to. On an instance serving two workspaces that is wrong in
        both directions at once, and the damaging direction is the silent one:

          * the second workspace's branch was never queried, so its deploys were never
            seen; and
          * a build on the FIRST workspace's branch marked the second workspace's items
            "Deployed" — and commented "🚀 Deployed — deploy pipeline succeeded" on them.

        Measured on a two-workspace config (A on `development`, B on `main`): one build
        on `development` moved both items, and `main` was never asked about. A board
        saying "shipped" about code that never shipped is worse than a board that lags,
        because nobody goes looking for it.
        """
        for key, scoped in self._deploy_scopes():
            await self._check_deploy_scope(key, scoped)

    async def _check_deploy_scope(self, key: str, cfg) -> None:
        c = self._c
        branch = cfg.deploy_branch or cfg.base_branch
        builds = await c.ado.get_successful_builds(cfg.deploy_pipeline_id, branch)
        ids = [b.get("id") for b in builds if isinstance(b.get("id"), int)]
        if not ids:
            # Once per scope, then quiet. A deploy stage configured against the wrong
            # branch or a pipeline that has never gone green looks identical to "nothing
            # shipped today", and the items simply queue up in their merge state.
            if key not in self._warned_no_builds:
                self._warned_no_builds.add(key)
                self._log.info(
                    "deploy stage found no successful build", branch=branch,
                    pipeline=cfg.deploy_pipeline_id or "any",
                    hint="check the deploy branch and pipeline id under 🔀 Tự chuyển state",
                )
            return
        self._warned_no_builds.discard(key)
        newest = max(ids)
        last = self._last_deploy_build.get(key)
        if last is None:
            # Baseline: a fresh install must not replay every old build. Persisted, so
            # this happens ONCE in the life of the instance and not once per restart.
            await self._remember_deploy(key, newest)
            self._log.info("deploy watermark baselined", build=newest, branch=branch)
            return
        if newest <= last:
            return  # no new successful build since last check
        await self._remember_deploy(key, newest)
        tagged = await c.ado.get_all_tagged_work_items()
        # Only the items whose OWN project resolves to this scope. Without this filter
        # the loop below is the false-transition described in _check_deploys.
        tagged = [
            item for item in tagged
            if self._deploy_key(self._cfg_for(item)) == key
        ]
        awaiting = set(items_awaiting_deploy(tagged, cfg, self._cfg_for))
        if not awaiting:
            self._log.info(
                "deploy succeeded, no item was awaiting it", build=newest,
                hint="an item advances on deploy only while it sits in its merge state",
            )
        for item in tagged:
            if item.id not in awaiting or not self._assignee_ok(item):
                continue
            item_cfg = self._cfg_for(item)
            target = resolve_state(item_cfg, "on_deploy", item.work_item_type)
            if not target:
                continue  # this type's flow doesn't track deploys
            if cfg.dry_run:
                self._log.info("[DRY-RUN] would mark deployed", id=item.id, state=target)
                continue
            if not await self._ado(item).update_state(item.id, target):
                # Same reasoning as the merge path: don't comment "Deployed" on an item
                # that is still sitting in the merge state.
                self._log.error("deploy transition failed", id=item.id, state=target,
                                type=item.work_item_type, build=newest)
                continue
            if should_comment(item_cfg, "on_deploy", item.work_item_type):
                await self._ado(item).add_comment(
                    item.id, "<div><b>🚀 Deployed</b> — deploy pipeline succeeded.</div>"
                )
            self._log.info("marked deployed", id=item.id, state=target, build=newest)

    async def _remember_deploy(self, key: str, build_id: int) -> None:
        """Move one scope's deploy watermark, in memory and on disk.

        Both writes matter: the in-memory one stops this process transitioning twice,
        the persisted one stops the NEXT process baselining over a deploy it never saw.
        """
        self._last_deploy_build[key] = build_id
        if self._sync_repo is not None:
            with contextlib.suppress(Exception):  # best-effort — never block the loop
                await self._sync_repo.set_marker(self._marker_name(key), build_id)

    def _cfg_for(self, item: WorkItemInfo):
        """Config as the item's OWN project sees it.

        State names are a property of the project's process, so an instance serving two
        projects resolves two different vocabularies for the same stage. Resolving from
        the root config here would send one project's state names to the other, where
        ADO rejects them (and the item silently stops advancing)."""
        return self._config.scoped_for_project(getattr(item, "project", "") or "")

    def _has_trigger_tag(self, item: WorkItemInfo) -> bool:
        item_tags = {t.lower() for t in item.tags}
        return any(t.lower() in item_tags for t in self._config.effective_trigger_tags)

    def _assignee_ok(self, item: WorkItemInfo) -> bool:
        """The auto-transition assignee gate: the item must be assigned to the configured
        person. Blank config → any assignee.

        Delegates to ``matches_user`` instead of doing its own substring test — this was a
        second copy of the same rule, so the "a lone first name claims a colleague's items"
        problem had to be fixed in two places or not at all.
        """
        return matches_user(
            item.assigned_to_email, item.assigned_to, self._config.auto_transition_assignee
        )

    def _skip(self, pr_id: int, source: str, why: str,
              item_id: int | None = None, note: str = "") -> None:
        """Note that a merged PR was walked past, and why — once per PR.

        A skip here is the whole failure mode: the PR is merged, the branch is gone,
        and the card sits where it was. Every one of these returns used to be silent,
        which is why "it merged and nothing moved" could be asked twice about two
        different items and answered neither time.

        ``why`` is the KIND of skip and must not name the item: the summary groups by
        it, and an id baked into the string makes every entry unique, so the list grows
        one line per PR — which is the wall this summary exists to replace. The id goes
        in ``item_id``, and anything specific to it in ``note``.
        """
        if pr_id in self._skipped:
            return
        if len(self._skipped) > 500:  # a marker set, not storage
            self._skipped.clear()
        self._skipped.add(pr_id)
        self._skipped_new.append(
            (source.removeprefix("refs/heads/") or "?", why, item_id, note)
        )

    def _flush_skipped(self) -> None:
        """One line per scan for the merged PRs that moved no card, not one per PR.

        Grouped by kind and capped on both axes: the first scan after a restart sees
        the whole backlog (hundreds of merged PRs), and a summary that grows with it
        is the wall again in one line instead of many.
        """
        if not self._skipped_new:
            return
        groups: dict[str, list[str]] = {}
        for _branch, why, item_id, note in self._skipped_new:
            label = f"#{item_id}{note}" if item_id is not None else ""
            groups.setdefault(why, []).append(label)
        reasons = []
        for why in sorted(groups):
            ids = [i for i in groups[why] if i]
            if not ids:
                reasons.append(f"{why} ({len(groups[why])} PR)")
                continue
            shown = ", ".join(ids[:5]) + ("…" if len(ids) > 5 else "")
            reasons.append(f"{why} ({len(ids)}): {shown}")
        # The same branch can be merged more than once; three copies of it in a
        # six-slot sample says less than three different ones.
        seen: list[str] = []
        for branch, *_ in self._skipped_new:
            if branch not in seen:
                seen.append(branch)
        self._log.info(
            "merged PRs that advanced no work item",
            count=len(self._skipped_new),
            branches=seen[:6] + (["…"] if len(seen) > 6 else []),
            reasons=reasons,
            hint="a merged PR only moves a card when its branch prefix is ours, a work "
                 "item is linked to it, and that item carries a trigger tag",
        )
        self._skipped_new.clear()

    async def _work_item_for(self, repo_id: str, pr_id: int, source: str) -> int | None:
        """The work item this merged PR is about — ADO's link first, branch name second.

        The link is the fact: someone attached it and ADO keeps it. The branch name is
        only a convention, and one the autopilot cannot rely on here — the agent names
        its own branches, a person may rename before merging, and a stacked or squashed
        branch need not carry an id at all. Reading the name alone dropped every such
        PR in silence, which is the state flow never firing on work that shipped.

        Same order as the PR babysitter's ``_work_item_for``: the two must agree, or a
        PR the bot talks on is a PR whose card it then refuses to move. The client memoises
        the lookup, so the two loops cost one request between them rather than one each.
        """
        with contextlib.suppress(Exception):
            linked = await self._c.ado.get_pull_request_work_items(repo_id, pr_id)
            if linked:
                return linked[0]
        return parse_work_item_id(source)

    _WATCH_HOURS = 48
    _red_told: set[int]

    async def _watch_merged_builds(self, completed: list[tuple[str, dict]]) -> None:
        """Comment once when the build of an autopilot PR's merge commit failed.

        Advisory: a failure to read builds, classify or comment is logged and dropped —
        it must never hold up the state transitions this scan exists for.
        """
        cfg, c = self._config, self._c
        if not getattr(cfg, "post_merge_build_watch", False) or cfg.dry_run or not completed:
            return
        try:
            since = merge_breakage.window_start(self._WATCH_HOURS)
            repo_of = {pr.get("pullRequestId"): rid for rid, pr in completed}
            mine = [pr for _, pr in completed
                    if is_bot_branch(pr.get("sourceRefName", ""), tuple(cfg.bot_branch_prefixes))]
            recent = merge_breakage.recent_merges(mine, since=since)
            if not recent:
                return
            failed = await c.ado.get_builds_since(since, result="failed")
            if not failed:
                return
            hits = merge_breakage.match(recent, failed)
            if not hits:
                return
            told = getattr(self, "_red_told", None)
            if told is None:
                told = self._red_told = {
                    e.pr_id for e in await c.quality_events.recent(
                        limit=500, kind=QualityKind.POST_MERGE_RED)}
            for hit in hits:
                if hit.pr_id in told:
                    continue
                told.add(hit.pr_id)
                await self._tell_build_red(repo_of.get(hit.pr_id, ""), hit)
        except Exception as exc:  # noqa: BLE001 — advisory
            self._log.warning("state-sync: post-merge build watch failed",
                              error=describe_exc(exc))

    async def _tell_build_red(self, repo_id: str, hit: merge_breakage.Breakage) -> None:
        c = self._c
        pr = hit.pr
        work_item_id = await self._work_item_for(
            repo_id, hit.pr_id, pr.get("sourceRefName", ""))
        fb = ci_triage.from_build(hit.build)
        timeline = await c.ado.get_build_timeline(fb.build_id)
        step, errors, log_id = ci_triage.failing_record(timeline)
        tail = await c.ado.get_build_log_tail(fb.build_id, log_id) if log_id else ""
        category, hint, evidence = ci_triage.classify(step, errors, tail)
        fb.category = category
        cause = ci_triage.LABELS.get(category, "Chưa rõ")
        await c.quality_repo.record(
            work_item_id=work_item_id or 0, kind=QualityKind.POST_MERGE_RED,
            pr_id=hit.pr_id, actor="autopilot",
            detail=f"{cause} · build {fb.number} · bước: {step or '?'}",
        )
        if work_item_id is None:
            return
        item = await c.ado.get_work_item(work_item_id)
        if item is None:
            return
        link = f' (<a href="{html.escape(fb.url)}">{html.escape(fb.number)}</a>)' if fb.url else ""
        body = (
            f"<div><b>🚨 Build đỏ sau khi merge PR #{hit.pr_id}</b>{link}<br>"
            f"Pipeline <b>{html.escape(fb.pipeline)}</b> thất bại ở bước "
            f"<b>{html.escape(step or 'không rõ')}</b>.<br>"
            f"Nguyên nhân có vẻ là: <b>{html.escape(cause)}</b>"
            + (f" — <i>{html.escape(evidence)}</i>" if evidence else "")
            + f"<br>Bước tiếp: {html.escape(hint)}<br>"
            "<small>Autopilot chỉ báo, không tự revert.</small></div>"
        )
        await self._ado(item).add_comment(work_item_id, body)
        self._log.info("state-sync: merged PR's build is red", pr=hit.pr_id,
                       id=work_item_id, cause=cause)

    async def _handle_merged_pr(self, repo_id: str, pr: dict) -> None:
        c, cfg = self._c, self._config
        pr_id = pr.get("pullRequestId")
        source = pr.get("sourceRefName", "")
        if pr_id is None or pr_id in self._merged:
            return
        if not is_bot_branch(source, tuple(cfg.bot_branch_prefixes)):
            self._skip(pr_id, source, "branch prefix is not one of "
                       + ", ".join(cfg.bot_branch_prefixes))
            return
        work_item_id = await self._work_item_for(repo_id, pr_id, source)
        # ADO's link beats the branch name, and when the two disagree the log has to
        # SAY so: a line naming branch "bugfix/8951-…" and then work item #8955 reads
        # like a bug in the resolver, when in fact it is a PR linked to a different
        # item than its branch was named for — which is itself worth someone's eye.
        named = parse_work_item_id(source)
        via = ""
        if work_item_id is not None and named is not None and named != work_item_id:
            via = f" (branch says #{named})"
        if work_item_id is None:
            self._skip(pr_id, source, "no work item linked to the PR, and none in the "
                       "branch name")
            return
        item = await c.ado.get_work_item(work_item_id)
        if item is None:
            self._skip(pr_id, source, "work item could not be read", work_item_id, via)
            return
        if not self._has_trigger_tag(item):
            self._skip(pr_id, source, "carries no trigger tag ("
                       + ", ".join(cfg.effective_trigger_tags) + ")", work_item_id, via)
            return
        if not self._assignee_ok(item):
            self._skip(pr_id, source,
                       f"not assigned to {cfg.auto_transition_assignee}",
                       work_item_id, via)
            return
        # Never pull an item BACKWARD: if it's already at/after the merge state
        # (merged / deployed / done), just remember the PR and leave it alone. This
        # keeps the transition idempotent even when the in-memory dedup was lost.
        item_cfg = self._cfg_for(item)
        if already_at_or_past_merge(item.state, item_cfg, item.work_item_type):
            await self._remember(pr_id, work_item_id, item.state or "")
            return
        target = resolve_state(item_cfg, "on_merge", item.work_item_type)
        if not target:
            # Tag-only is a legitimate flow, but it looks identical from the board to a
            # flow that is simply unconfigured — the item is marked done and never moves.
            # Name the type, because the stage is set per type and the one that is blank
            # is rarely the one being looked at.
            self._log.info(
                "merge sets no state for this type — tagging only", id=work_item_id,
                pr=pr_id, type=item.work_item_type,
                hint="set '🔀 PR merged' for this work-item type at /dashboard/flow",
            )
        if cfg.dry_run:
            self._merged.add(pr_id)
            self._log.info("[DRY-RUN] would transition on merge", id=work_item_id, pr=pr_id,
                           state=target, type=item.work_item_type)
            return
        if target and not await self._ado(item).update_state(work_item_id, target):
            # The state move FAILED — almost always because `target` isn't a state of
            # this item's type. Stop here: tagging it done and commenting "autopilot
            # marked it done" on an item that never moved makes the board and the
            # comment lie, and the done tag then makes the poller skip it forever.
            # Not remembering the PR means a corrected flow gets a second chance.
            self._log.error(
                "merge transition failed — not marking done", id=work_item_id, pr=pr_id,
                state=target, type=item.work_item_type,
                hint="state must exist on this work-item type — check /dashboard/flow",
            )
            return
        await self._ado(item).add_tag(
            work_item_id,
            resolve_tag(item_cfg, "on_merge", item.work_item_type, cfg.processed_tag),
        )
        if should_comment(cfg, "on_merge", item.work_item_type):
            await self._ado(item).add_comment(
                work_item_id, "<div><b>🔀 PR merged</b> — autopilot marked it done.</div>"
            )
        await self._remember(pr_id, work_item_id, target)
        self._log.info("transitioned on merge", id=work_item_id, pr=pr_id, state=target,
                       type=item.work_item_type)

    async def _remember(self, pr_id: int, work_item_id: int, state: str) -> None:
        """Record a PR as handled — in memory and (best-effort) persisted."""
        self._merged.add(pr_id)
        if self._sync_repo is not None:
            with contextlib.suppress(Exception):
                await self._sync_repo.mark_merged_pr(pr_id, work_item_id, state)

    async def _maybe_roll_up_parent(self, parent_id: int, project: str = "") -> None:
        c, cfg = self._c, self._config
        children = await self._ado(project).get_children(parent_id)
        if not children:
            return
        # The parent is fetched BEFORE computing the target: roll-up lines live on the
        # parent's own flow (the state they set is the parent's), so its type is needed
        # to know which map applies.
        parent = await self._ado(project).get_work_item(parent_id)
        if parent is None or not self._assignee_ok(parent):
            return
        pairs = parse_rollup_map(resolve_rollup(self._cfg_for(parent), parent.work_item_type))
        if not pairs:
            return
        # The state categories order the children. Best-effort and memoised by the client
        # — without them the ranking falls back to the order the map was written in,
        # which is worse but is what this did before, so an unreachable ADO degrades
        # rather than changes the answer.
        categories: dict[str, str] = {}
        with contextlib.suppress(Exception):
            categories = await self._ado(project).get_state_categories()
        # Parent = the parent-state mapped from its least-advanced child still in flow.
        target = parent_rollup_target(children, pairs, categories)
        if target is None:
            # An unmapped child state stops the roll-up. Name it: an incomplete map was
            # indistinguishable from "parent already up to date", which is how a map with
            # one wrong line stayed broken indefinitely.
            missing = unmapped_child_states(children, pairs, categories)
            if missing:
                self._log.info(
                    "parent roll-up held — child states not in the map", id=parent_id,
                    type=parent.work_item_type, states=missing,
                    hint="add a line per child state at /dashboard/flow",
                )
            return
        if self._parent_targets.get(parent_id) == target:
            return  # already rolled to this state
        self._parent_targets[parent_id] = target
        if (parent.state or "").strip().lower() == target.strip().lower():
            return  # already there
        if cfg.dry_run:
            self._log.info("[DRY-RUN] would roll up parent", id=parent_id, state=target)
            return
        if not await self._ado(project).update_state(parent_id, target):
            self._log.error("parent roll-up failed", id=parent_id, state=target,
                            type=parent.work_item_type)
            self._parent_targets.pop(parent_id, None)  # retry next cycle once fixed
            return
        if should_comment(cfg, "rollup", parent.work_item_type):
            await c.ado.add_comment(
                parent_id,
                f"<div><b>↔ Parent updated</b> — moved to <b>{target}</b> as its children "
                f"progressed.</div>",
            )
        self._log.info("rolled up parent", id=parent_id, state=target)

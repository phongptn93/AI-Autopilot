"""Background poller (ported from ``AdoPollerService``).

Polls ADO for tagged work items, classifies/prioritises them, and drives each one
through the execute → notify → persist pipeline with retry/backoff, RBAC, schedule
windows, requirement decomposition, and the approval gate — all preserved from the
.NET version.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from html import escape as html_escape

from ai_autopilot import (
    claims,
    code_health,
    markdown_lite,
    metrics,
    regression_scope,
    risk,
    spec_readiness,
    traceability,
    trust,
)
from ai_autopilot.board import handoff_states
from ai_autopilot.config import find_bot_mention, match_command, matches_any_user
from ai_autopilot.container import Container
from ai_autopilot.data import PipelineState, QualityKind
from ai_autopilot.execution.feedback_handler import resolve_command
from ai_autopilot.execution.pr_scorer import RunScore, ScoreInput, score_badge_html, score_run
from ai_autopilot.execution.sdlc_plan import (
    entry_tags,
    handoff_state,
    handoff_tag,
    profile_for_state,
    profile_pins,
    profile_stages,
    profile_tag,
    resolve_profile_name,
    resolve_stages,
    role_opens_pr,
    run_now_tags,
    working_state_for,
)
from ai_autopilot.execution.test_gate import TestGate
from ai_autopilot.logging_config import describe_exc, get_logger
from ai_autopilot.models import ExecutionResult, TaskCategory, WorkItemInfo
from ai_autopilot.outcomes import all_outcome_tags, apply_outcome, outcome_policy
from ai_autopilot.routing import plan_schedule, sort_by_priority
from ai_autopilot.routing.planning_groups import group_by_links
from ai_autopilot.services.deferred_verification import DeferredVerificationService
from ai_autopilot.services.planning_analyzer import run_due_plans
from ai_autopilot.services.poller_qc import QcReporting
from ai_autopilot.services.pr_feedback import is_bot_branch, item_context, parse_pr_url
from ai_autopilot.services.spec_guard import SpecGuard

# An ADO pull-request URL, e.g.
# https://dev.azure.com/org/Project/_git/Micro-Frontend/pullrequest/2470
# The repo NAME is captured on purpose: the git REST endpoints accept a name wherever
# they accept a repository id, so no extra lookup is needed to reach the PR.


def _scheduler_snapshot(items: list[WorkItemInfo], plan: object, at: datetime) -> dict:
    """A JSON-friendly snapshot of one scheduling decision for the Planning UI:
    the wave dispatched now (priority order) and the items held, each with a reason."""
    by_id = {i.id: i for i in items}

    def row(i: WorkItemInfo) -> dict:
        return {
            "id": i.id, "title": i.title, "category": str(i.category), "priority": i.priority,
            "predecessors": sorted(i.predecessor_ids), "related": sorted(i.related_ids),
        }

    deferred = []
    for iid, reason in plan.deferred.items():
        it = by_id.get(iid)
        deferred.append({"id": iid, "title": it.title if it else "", "reason": reason})
    return {
        "at": at,
        "candidates": len(items),
        "ready": [row(i) for i in plan.ready],
        "deferred": deferred,
    }


def _symmetrize(related: dict[int, set[int]]) -> dict[int, set[int]]:
    """Make a Related map undirected — if A links B, B also links A. ADO stores the
    link on both items, but symmetrising is cheap insurance for partial fetches."""
    out: dict[int, set[int]] = {k: set(v) for k, v in related.items()}
    for a, peers in related.items():
        for b in peers:
            out.setdefault(b, set()).add(a)
    return out


def _add_sibling_conflicts(items: list[WorkItemInfo], related: dict[int, set[int]]) -> None:
    """Heuristic: candidates sharing a Parent and repo-category likely touch the same
    code, so mark them mutually Related (soft conflict). Mutates ``related``."""
    groups: dict[tuple[int, object], list[int]] = {}
    for it in items:
        if it.parent_id is None:
            continue
        groups.setdefault((it.parent_id, it.category), []).append(it.id)
    for ids in groups.values():
        if len(ids) < 2:
            continue
        for a in ids:
            related.setdefault(a, set()).update(x for x in ids if x != a)


class AdoPollerService(QcReporting):
    def __init__(self, c: Container) -> None:
        self._c = c
        self._config = c.config
        self._log = get_logger("services.poller")
        # Post-run obligations: the PR names its work item, and decisions the agent had
        # to make on the team's behalf reach a human.
        self._spec_guard = SpecGuard(c)
        # Cases that need a deployed build: recorded at the end of a run, handed to QC
        # when the item reaches a deploy/testing state.
        self._deferred = DeferredVerificationService(
            getattr(c, "deferred_repo", None), c.config, self._provider
        )
        self._processed: dict[int, datetime] = {}
        # Interactive mode: live Remote-Control sessions awaiting their result.json.
        self._live: dict[int, int] = {}  # work_item_id → execution record id
        self._live_dirs: dict[int, str] = {}  # work_item_id → run dir (worktree scratch)
        # work_item_id → the role this session was briefed for. Remembered rather than
        # re-derived: dispatch moves the item to the stage's WORKING state, so by the
        # time the session finishes its queue state is gone and the state can no
        # longer say which role just ran.
        self._live_profiles: dict[int, str] = {}
        # item id → its project, so a later id-only path (finalising a live session,
        # dropping the live tag) can still reach the tracker the item came from.
        self._item_projects: dict[int, str] = {}
        # Items wearing the live tag that this process cannot account for. Announced
        # once each: a session whose console outlived a restart is normal and will
        # finish, but one whose process died never writes a result — and the poller
        # skips the live tag, so the item goes quiet for good with nothing said.
        self._stranded: set[int] = set()
        # Live sessions we have already warned about going quiet. The warning fires
        # once per episode: the watchdog runs every poll, and a session that is
        # genuinely stuck would otherwise repeat the same line into the log until the
        # ceiling, burying everything else at exactly the moment the log is read.
        self._quiet_warned: set[int] = set()
        # Dependency scheduling: ids we've already told the human are deferred, so we
        # comment "waiting for #X" once per episode rather than every poll cycle.
        self._deferred_notified: set[int] = set()
        # Items already given (or spared) the pre-run difficulty comment.
        self._difficulty_advised: set[int] = set()
        # Batched runs: lead item id → the whole linked cluster it stands for this
        # cycle. Populated by _schedule, consumed (and cleared) by _dispatch.
        self._batch_of: dict[int, list[WorkItemInfo]] = {}
        # Comment-reaction loop: last human comment id handled per item (baseline), a
        # per-item round cap, comments to apply after an in-flight run finishes, and the
        # ids with a run currently in flight (so we defer rather than interrupt).
        self._comment_seen: dict[int, int] = {}
        self._comment_rounds: dict[int, int] = {}
        self._comment_capped: set[int] = set()   # items we've told the human hit the cap
        self._pending_comment: dict[int, str] = {}
        self._inflight: set[int] = set()
        # Set while the machine is on its way down (a self-update). Nothing new is picked
        # up, but whatever is already running is left alone to finish — a restart marks
        # every RUNNING execution FAILED "Interrupted (process restarted)", so cutting in
        # loses the work AND writes a lie into its history.
        self.draining: bool = False
        # Set by an operator — on the central's Fleet page or on this machine's own.
        # Same effect as draining (nothing new is picked up, running work finishes) but
        # reversible and with nothing waiting on it. Held in memory on purpose: a
        # restart is somebody touching the machine, and a pause that outlived it would
        # leave a host silently idle with nobody remembering why.
        self.paused: bool = False
        self.paused_reason: str = ""
        # What THIS run of an item was allowed to do (trust ladder / plan-first), kept
        # from dispatch until its result is handled. An interactive session finishes
        # polls later, and by then the scope's level may have moved — the result must be
        # judged by the rung the run was GIVEN, not the one it would get now. Absent =
        # the machine's configured autonomy, exactly as before the ladder existed.
        self._run_rung: dict[int, trust.Rung] = {}
        # Items whose current run is plan-only (no code, hold for approval afterwards).
        self._plan_only: set[int] = set()
        # Last trust level logged per scope, so a level CHANGE is said once, not per run.
        self._trust_seen: dict[tuple[str, str], int] = {}
        # Circuit breaker: FAILED runs in a row on this machine (needs-human is neutral).
        self._consecutive_failures: int = 0
        self._gate = asyncio.Semaphore(c.config.max_concurrent)
        self._task: asyncio.Task | None = None
        self._comment_task: asyncio.Task | None = None
        # Item runs started outside the poll loop (webhook, restart, plan approval,
        # human reply). Held here so they are not garbage-collected mid-run and so
        # stop() can cancel them — otherwise shutdown orphans them.
        self._bg: set[asyncio.Task] = set()

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="ado-poller")
        self._comment_task = asyncio.create_task(self._comment_run(), name="ado-comment-loop")

    def _log_trigger_amendments(self) -> None:
        """Say, once at startup, where the poll query differs from ``trigger_states``.

        A wired role states its own autonomy and that statement wins — ``auto`` adds its
        door, a role explicitly NOT auto removes it. Deliberate, but it happens on a
        different page from the one listing trigger states, so the Settings page goes on
        naming a state the poller no longer touches. Anyone reading the log to work out
        why an item in that state is never picked up found nothing at all.
        """
        cfg = self._config
        configured = [(s or "").strip() for s in cfg.trigger_states if (s or "").strip()]
        effective = [(s or "").strip() for s in cfg.effective_trigger_states if (s or "").strip()]
        low = {s.lower() for s in effective}
        dropped = [s for s in configured if s.lower() not in low]
        added = [s for s in effective if s.lower() not in {c.lower() for c in configured}]
        if not dropped and not added:
            return
        self._log.info(
            "poll states amended by the role wiring",
            configured=configured, polled=effective,
            dropped=dropped, added=added,
            hint="a role that is not 'starts itself' removes its door from the query; "
                 "an auto one adds it — see /dashboard/roles",
        )

    async def stop(self) -> None:
        tasks = [t for t in (self._task, self._comment_task, *self._bg) if t is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def _spawn(self, item: WorkItemInfo) -> asyncio.Task:
        """Run ``_process(item)`` in the background, keeping a reference to it."""
        task = asyncio.create_task(self._process(item), name=f"process-{item.id}")
        self._bg.add(task)

        def _done(t: asyncio.Task) -> None:
            self._bg.discard(t)
            if not t.cancelled() and (exc := t.exception()) is not None:
                self._log.error("background item run crashed", id=item.id,
                                error=describe_exc(exc))

        task.add_done_callback(_done)
        return task

    async def _comment_run(self) -> None:
        """Dedicated loop for ``/command`` comments — its own fast cadence, decoupled from
        the heavier work-item poll so commands are picked up within
        ``comment_poll_interval_seconds`` regardless of ``poll_interval_seconds``."""
        cfg = self._config
        await self._await_credentials()
        while True:
            try:
                await asyncio.sleep(cfg.comment_poll_interval_seconds or 15)
                await self._reconcile_human_replies()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._log.error("comment loop failed", error=describe_exc(exc))

    async def _await_credentials(self) -> None:
        """Block until this machine can reach a tracker — however long that takes.

        A first-run machine has no credentials yet: that is the entire premise of the
        setup wizard, which writes them into the LIVE config so nothing needs
        restarting. This loop used to `return` instead, killing itself for the lifetime
        of the process — so finishing the wizard produced a configured machine that
        polled nothing, and the only cure was the restart the wizard exists to avoid.

        Announced once, and once more when it clears: an operator who has just typed a
        PAT wants to see the machine notice.
        """
        cfg = self._config
        if cfg.has_tracker_auth:
            return
        self._log.warning(
            "no tracker credentials yet — waiting, nothing is being polled. "
            "Finish /dashboard/setup (or set AUTOPILOT_ADO_PAT / a Jira workspace token); "
            "polling starts on its own, no restart needed.",
            recheck_seconds=max(5, min(int(cfg.poll_interval_seconds or 30), 60)),
        )
        # Credentials arrive through the dashboard (a config mutation, no event to await).
        while not cfg.has_tracker_auth:  # noqa: ASYNC110
            await asyncio.sleep(max(5, min(int(cfg.poll_interval_seconds or 30), 60)))
        self._log.info(
            "tracker credentials configured — polling starts now",
            org=cfg.ado_organization, projects=cfg.effective_ado_projects,
        )

    async def _run(self) -> None:
        cfg = self._config
        self._log.info(
            "ADO Autopilot started",
            org=cfg.ado_organization,
            projects=cfg.effective_ado_projects,
            workspaces=[w.label for w in cfg.effective_workspaces],
            trigger_tag=cfg.trigger_tag,
            poll_interval=cfg.poll_interval_seconds,
            dry_run=cfg.dry_run,
        )
        self._log_trigger_amendments()

        await self._await_credentials()

        # Live interactive sessions first: they outlive the process, and their runs are
        # NOT interrupted — reload them so fail_running leaves those rows open.
        kept = await self._restore_live_sessions()
        # Resume: re-queue any runs left mid-flight by a previous (crashed) process.
        requeued = await self._c.state_repo.requeue_in_progress()
        orphaned = await self._c.execution_repo.fail_running(keep=kept)
        if requeued or orphaned:
            self._log.info("resumed interrupted runs", requeued=requeued, orphaned=orphaned)
        # Best-effort: clean worktree scratch dirs orphaned by a crash.
        with contextlib.suppress(Exception):
            await self._c.executor.prune_orphans()

        while True:
            try:
                if self.draining:
                    # Taking one more item here would restart on top of it.
                    self._log.info("poll skipped — draining for an update",
                                   in_flight=len(self._inflight), live=len(self._live))
                elif self.paused:
                    self._log.debug("poll skipped — paused", reason=self.paused_reason)
                else:
                    await self._poll_and_process()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._log.error("poll cycle failed", error=describe_exc(exc))

            cutoff = datetime.now(UTC) - timedelta(hours=1)
            self._processed = {k: v for k, v in self._processed.items() if v >= cutoff}
            # Bound the comment-reaction bookkeeping. Unlike _processed these have no
            # timestamp, and they only grow (one entry per distinct item ever seen),
            # so cap them as a memory backstop — dropping the oldest-inserted keys
            # once far past any realistic active-item count. Keeps a long-running
            # poller from leaking over weeks.
            self._bound_tracking()
            await asyncio.sleep(cfg.poll_interval_seconds)

    @property
    def is_idle(self) -> bool:
        """Is nothing being worked on right now?

        Both sets matter and they mean different things: ``_inflight`` is headless runs
        this process is awaiting, ``_live`` is interactive sessions whose result file has
        not landed yet. Asking about only the first would call a machine idle while a
        console is still open on a work item.
        """
        return not self._inflight and not self._live

    def _bound_tracking(self, cap: int = 5000) -> None:
        """Trim the per-item comment-loop caches to their most-recently-inserted
        ``cap`` keys (insertion order). A no-op until a cache exceeds the cap."""
        def trim_dict(d: dict) -> dict:
            return dict(list(d.items())[-cap:]) if len(d) > cap else d

        def trim_set(s: set) -> set:
            return set(list(s)[-cap:]) if len(s) > cap else s

        self._comment_seen = trim_dict(self._comment_seen)
        self._comment_rounds = trim_dict(self._comment_rounds)
        self._pending_comment = trim_dict(self._pending_comment)
        self._comment_capped = trim_set(self._comment_capped)
        self._deferred_notified = trim_set(self._deferred_notified)
        self._difficulty_advised = trim_set(self._difficulty_advised)
        self._run_rung = trim_dict(self._run_rung)
        self._plan_only = trim_set(self._plan_only)

    async def _process_webhook_items(self) -> None:
        """Start the items ADO hooks queued — those that pass the trigger rules.

        A hook fires for ANY update in the project, and anyone who can reach the
        endpoint can post an id, so an item must pass the same rules the poll query
        applies (tag, state, owner, project) rather than merely exist.
        """
        from ai_autopilot import trigger_check

        c = self._c
        webhook_ids = c.webhook_queue.drain()
        if not webhook_ids:
            return
        self._log.info("processing webhook items", count=len(webhook_ids))
        for wi in await c.ado.get_work_items_by_ids(webhook_ids):
            if wi.id in self._processed or c.retry_policy.is_exhausted(wi.id):
                continue
            if not trigger_check.explain(wi, self._config).picked:
                self._log.info("webhook item does not match the trigger rules — ignored",
                               id=wi.id, state=wi.state)
                continue
            self._spawn(wi)

    async def _poll_and_process(self) -> None:
        c, cfg = self._c, self._config

        # Finalise any interactive sessions that have written their result.
        await self._finalize_live_sessions()

        # Fire any Planning-workbench runs whose scheduled time has come.
        with contextlib.suppress(Exception):
            await run_due_plans(c)

        # Anything held overnight goes out as soon as the notification window opens —
        # BEFORE the schedule check, or a team whose work window opens later would get
        # yesterday's summary hours late (or not at all on a day with no new work).
        with contextlib.suppress(Exception):
            await c.notifier.flush_quiet()

        if not c.schedule.is_within_window():
            self._log.debug("outside schedule window — skipping")
            return

        # Webhook-triggered items first.
        await self._process_webhook_items()

        # A hold a person released on the board (the hold tag removed in ADO) must
        # release here too — otherwise the item sits in "Needs human" forever.
        await self._reconcile_released_holds()
        # "Queued" rows nothing will ever pick up (see _reconcile_stale_queue).
        with contextlib.suppress(Exception):
            await self._reconcile_stale_queue()

        # Reopen items a human dragged back to a trigger state (clears skip tags),
        # so the pending query below picks them up again this cycle.
        await self._reconcile_reopened()

        # Force a clean re-run for items a human tagged for restart: wipe SDLC
        # progress and dispatch immediately (from any state) — see method docstring.
        await self._reconcile_restart_requests()
        await self._reconcile_stage_entries()
        # A plan a person approved (plan-approved tag on a held plan-pending item) starts
        # its build run here — the approval is a tag, so it needs no other door.
        await self._reconcile_plan_approvals()
        # Hand cases that waited for a deploy to QC, now that the build is out.
        await self._deferred.reconcile()

        self._log.debug("polling ADO for pending work items")
        items = await self._from_every_provider("get_pending_work_items")

        skip_tags = {
            cfg.processed_tag.lower(), cfg.review_tag.lower(),
            cfg.escalation_tag.lower(), cfg.live_tag.lower(),
        } - {""}
        new_items = [
            i
            for i in items
            if i.id not in self._processed
            and not any(t.lower() in skip_tags for t in i.tags)
            and not c.retry_policy.is_backoff_active(i.id)
            and not c.retry_policy.is_exhausted(i.id)
        ]

        if not new_items:
            self._log.debug("no new work items found")
            return

        for item in new_items:
            c.router.classify(item)

        ready = await self._schedule(new_items)

        metrics.set_poll_items_found(len(new_items))
        self._log.info(
            "found new work items", count=len(new_items), dispatching=len(ready)
        )

        await asyncio.gather(*(self._dispatch(item) for item in ready))

    async def _schedule(self, new_items: list[WorkItemInfo]) -> list[WorkItemInfo]:
        """Order the cycle's candidates by the ADO link graph (P1).

        Returns the items to dispatch *this* cycle. Deferred items are left
        un-processed so the next poll re-evaluates them — waves form across cycles.
        Falls back to plain priority order if scheduling is disabled or the link
        fetch fails (offline / bad PAT), so a graph hiccup never stalls the board.
        """
        c, cfg = self._c, self._config
        if not cfg.dependency_scheduling_enabled or not new_items:
            return sort_by_priority(new_items, cfg.hotfix_tags)

        candidate_ids = {i.id for i in new_items}
        try:
            preds, related = await c.ado.get_work_item_links(list(candidate_ids))
        except Exception as exc:  # noqa: BLE001 — never let scheduling break the poll
            self._log.warning("link-graph fetch failed — plain priority order",
                              error=describe_exc(exc))
            return sort_by_priority(new_items, cfg.hotfix_tags)

        related = _symmetrize(related)
        if cfg.sibling_conflict_scheduling:
            _add_sibling_conflicts(new_items, related)
        # Feed AI-confirmed hidden conflicts (from Planning Analyze) back in as
        # Related soft-conflicts, so the autopilot avoids running them concurrently.
        if cfg.scheduler_use_ai_conflicts:
            try:
                ai_edges = await c.ai_conflict_repo.related_edges(
                    list(candidate_ids), cfg.scheduler_ai_conflict_min_score
                )
                for a, peers in ai_edges.items():
                    related.setdefault(a, set()).update(peers)
            except Exception as exc:  # noqa: BLE001 — never let this break the poll
                self._log.warning("ai-conflict edges fetch failed", error=describe_exc(exc))

        # Attach links to the items (handy for the dashboard) and work out which
        # predecessors are still open (block their successors).
        for item in new_items:
            item.predecessor_ids = sorted(preds.get(item.id, set()))
            item.related_ids = sorted(related.get(item.id, set()))

        # Batching (opt-in): collapse each linked cluster to a single LEAD, so the
        # scheduler reasons about the cluster as one unit — its predecessors and
        # conflicts are the union of its members', minus the edges inside it. The
        # lead is later dispatched as one batched run that opens a PR per member.
        new_items, preds, related = self._collapse_batches(new_items, preds, related)

        live_ids = set(self._live)
        active_ids = candidate_ids | live_ids
        # Predecessors that aren't candidates/in-flight: fetch their state; anything
        # not in a done state (or unfetchable) still blocks — safest for ordering.
        all_pred = set().union(*preds.values()) if preds else set()
        unknown = all_pred - candidate_ids - live_ids
        if unknown:
            done_states = {s.lower() for s in cfg.done_states}
            linked = await c.ado.get_work_items_by_ids(list(unknown))
            fetched = {wi.id: (wi.state or "") for wi in linked}
            active_ids |= {i for i, st in fetched.items() if st.lower() not in done_states}
            active_ids |= unknown - set(fetched)  # couldn't fetch → assume still open

        plan = plan_schedule(
            new_items,
            predecessors=preds,
            related=related,
            active_ids=active_ids,
            busy_ids=live_ids,
            max_dispatch=cfg.scheduler_max_dispatch or None,
            hotfix_tags=cfg.hotfix_tags,
        )

        # Publish the decision for the Planning dashboard (ready order + why deferred).
        snapshot = _scheduler_snapshot(new_items, plan, datetime.now(UTC))
        self._c.scheduler_view = snapshot
        # Persist a bounded history of *interesting* cycles (something was deferred)
        # so the dashboard shows the recent trend across restarts. Best-effort.
        if plan.deferred and cfg.scheduler_history_limit > 0:
            with contextlib.suppress(Exception):
                await self._c.scheduler_history_repo.record(
                    snapshot["at"], snapshot["candidates"],
                    [i.id for i in plan.ready], snapshot["deferred"],
                    keep=cfg.scheduler_history_limit,
                )

        # Tell the human (once per episode) why an item is waiting.
        for item in plan.ready:
            self._deferred_notified.discard(item.id)
        if plan.deferred:
            self._log.info("deferred by dependency scheduler", deferred=plan.deferred)
        for item_id, reason in plan.deferred.items():
            if item_id in self._deferred_notified or cfg.dry_run:
                continue
            self._deferred_notified.add(item_id)
            with contextlib.suppress(Exception):
                await self._provider(item.project).add_comment(
                    item_id, f"<div>⏸️ <b>Autopilot hoãn:</b> {reason}.</div>"
                )

        return plan.ready

    def _batching_allowed(self) -> bool:
        """Batching only applies to the headless agent path.

        Interactive mode gives the human ONE steerable session per item, and the
        SDLC loop drives one item through stages with its own per-item state — in
        both, a shared run has nowhere to report to.
        """
        cfg = self._config
        return bool(
            cfg.batch_related_enabled
            and cfg.batch_max_items > 1
            and cfg.workspace_directory      # legacy path is per-item by construction
            and cfg.execution_mode != "interactive"
            and not cfg.sdlc_loop_enabled
        )

    def _collapse_batches(
        self,
        items: list[WorkItemInfo],
        preds: dict[int, set[int]],
        related: dict[int, set[int]],
    ) -> tuple[list[WorkItemInfo], dict[int, set[int]], dict[int, set[int]]]:
        """Replace each linked cluster with its lead; record the cluster in ``_batch_of``.

        Returns the rewritten ``(items, predecessors, related)`` for ``plan_schedule``.
        Clusters that are too big to batch are left completely untouched, so they
        keep the existing one-item-per-wave behaviour.
        """
        self._batch_of = {}
        if not self._batching_allowed():
            return items, preds, related

        groups = group_by_links(items, preds, related)
        by_id = {i.id: i for i in items}
        cap = self._config.batch_max_items
        # Predecessor chains first: their ORDER is the stacking order. Related
        # clusters have no inherent order, so priority decides.
        clusters: list[list[int]] = []
        taken: set[int] = set()
        for chain in groups["serial"]:
            if 1 < len(chain) <= cap and not (set(chain) & taken):
                clusters.append(chain)
                taken.update(chain)
        for cluster in groups["conflicts"]:
            if 1 < len(cluster) <= cap and not (set(cluster) & taken):
                ordered = [i.id for i in sort_by_priority([by_id[x] for x in cluster])]
                clusters.append(ordered)
                taken.update(ordered)

        if not clusters:
            return items, preds, related

        out_items: list[WorkItemInfo] = []
        out_preds = {k: set(v) for k, v in preds.items()}
        out_related = {k: set(v) for k, v in related.items()}
        collapsed: set[int] = set()
        for cluster in clusters:
            members = [by_id[x] for x in cluster]
            lead = members[0]
            inside = set(cluster)
            # The lead inherits every link the cluster has to the OUTSIDE world, so a
            # batch still waits for an external predecessor and still conflicts with
            # an external Related item.
            out_preds[lead.id] = set().union(*(preds.get(x, set()) for x in cluster)) - inside
            out_related[lead.id] = set().union(*(related.get(x, set()) for x in cluster)) - inside
            self._batch_of[lead.id] = members
            collapsed |= inside - {lead.id}
            self._log.info(
                "batching linked cluster", lead=lead.id, members=cluster, size=len(cluster)
            )
        out_items = [i for i in items if i.id not in collapsed]
        return out_items, out_preds, out_related

    async def _dispatch(self, item: WorkItemInfo) -> None:
        """Run one ready unit: a batched cluster if this item leads one, else itself."""
        members = self._batch_of.pop(item.id, None)
        if members and len(members) > 1:
            await self._process_batch(members)
            return
        await self._process(item)

    def _provider(self, project: str = ""):
        """The tracker for this project, tolerating a container that has none.

        The registry lives on the real container; a caller that hands this service a
        smaller object (a test double, a plugin) still gets the single ADO client —
        which is exactly what "no second tracker is configured" means.
        """
        resolve = getattr(self._c, "provider_for", None)
        return resolve(project) if resolve is not None else self._c.ado

    def _provider_for_id(self, item_id: int):
        """The tracker that owns this id — remembered from when the item was picked up.

        Some paths only ever have an id (a live session being finalised, a tag being
        dropped). Falling back to ADO is right for every install that has no second
        tracker, and for the rest the memo is written the moment the item is processed.
        """
        return self._provider(self._item_projects.get(item_id, ""))

    async def _from_every_provider(self, method: str, *args) -> list[WorkItemInfo]:
        """Run one discovery query on ADO and on every other tracker, then concatenate.

        A machine can serve an ADO project and a Jira project at once — an item's
        tracker is a property of its workspace, not of the machine — so "what is
        waiting for me" has to be asked of each. One tracker being unreachable costs
        its own items for this cycle and nothing else, which is why each call is
        isolated rather than gathered into one failure.
        """
        c = self._c
        out: list[WorkItemInfo] = []
        seen: set[int] = set()
        for provider in [c.ado, *dict.fromkeys((getattr(c, "providers", None) or {}).values())]:
            try:
                for item in await getattr(provider, method)(*args):
                    if item.id not in seen:
                        seen.add(item.id)
                        out.append(item)
            except Exception as exc:  # noqa: BLE001 — one tracker must not blind the rest
                self._log.warning(
                    "work-item query failed", provider=type(provider).__name__,
                    query=method, error=describe_exc(exc),
                )
        return out

    def _matched_tag(self, item: WorkItemInfo) -> str | None:
        """The first effective trigger tag this item carries (for dashboard filtering)."""
        item_tags = {t.lower() for t in item.tags}
        for tag in self._config.effective_trigger_tags:
            if tag.lower() in item_tags:
                return tag
        return None

    async def _apply_outcome(self, item: WorkItemInfo, outcome: str) -> bool:
        """Apply the configured ADO tag + state for a pipeline outcome — clearing any other
        outcome tag first so the board never shows a stale one (see ``apply_outcome``).
        Applies in every execution mode; blank tag/state or ``dry_run`` → skipped.

        Takes the ITEM rather than its id so the work-item type is always available to
        pick the per-type flow. An id-only signature let a call site silently fall back
        to the flat project-wide state, which is the bug this indirection prevents.

        Resolved against the item's OWN project: state names come from that project's
        process, so on an instance serving two projects the root vocabulary would be
        wrong for one of them (see ``Settings.scoped_for_project``).

        Returns False when ADO refused the state — the item is still tagged (that tag is
        what stops a second run) but it has NOT moved, so the board shows it where it was.
        """
        cfg = self._config.scoped_for_project(item.project)
        moved = await apply_outcome(
            self._provider(item.project), cfg, item.id, outcome,
            item.work_item_type, log=self._log,
        )
        # Keep the in-memory item in step with the board. Everything downstream of a
        # stage — above all the Teams card — reads ``item.state``, which was whatever
        # the poll saw BEFORE the run, so a finished item was still announced as "New".
        if moved and not cfg.dry_run:
            _, state = outcome_policy(cfg, outcome, item.work_item_type)
            if state:
                item.state = state
        return moved

    async def _reconcile_reopened(self) -> None:
        """Reopen items a human dragged back to a trigger state: clear their skip
        tags so they re-enter the pipeline.

        Loop-safe: only acts on trigger states the autopilot never sets itself
        (its output states are excluded), and only on items carrying a skip tag.

        A state that means SOMEONE ELSE has the item is never a reopen signal, even
        when it is also a trigger state. Moving a finished bug to "Ready for Testing"
        hands it to QC; it does not send it back to the bot. Without this, adding such
        a state to trigger_states silently strips autopilot-done from every finished
        item already parked there and reworks the lot — and then fights the person
        putting them back, because each restore looks like another reopen. That is not
        hypothetical: it happened to #8526 and #8107, twice each, seconds apart.
        """
        c, cfg = self._c, self._config
        if cfg.dry_run or not cfg.reprocess_on_reopen:
            return
        output = {s.lower() for s in (
            cfg.state_in_progress, cfg.state_in_review, cfg.state_needs_human,
            cfg.resolved_state, cfg.state_report, cfg.state_failed,
        ) if s}
        # Parking spots for other roles: states a human uses to mean "done" and the
        # board's hand-off columns. Both say the item moved ON, not back.
        output |= {s.lower() for s in cfg.done_states if s}
        for handoff in (cfg.board_review_state, cfg.board_deploy_state,
                        getattr(cfg, "board_testing_state", None)):
            output |= handoff_states(handoff)
        reopen_states = {s.lower() for s in cfg.effective_trigger_states} - output
        skip_tags = {t.lower() for t in (
            cfg.processed_tag, cfg.review_tag, cfg.escalation_tag, cfg.failed_tag,
        ) if t}
        if not reopen_states or not skip_tags:
            return
        try:
            tagged = await self._from_every_provider("get_all_tagged_work_items")
        except Exception as exc:  # noqa: BLE001
            self._log.warning("reopen reconcile: fetch failed", error=describe_exc(exc))
            return
        for item in tagged:
            held = [t for t in item.tags if t.lower() in skip_tags]
            if (item.state or "").lower() not in reopen_states or not held:
                continue
            for tag in held:
                await self._provider(item.project).remove_tag(item.id, tag)
            await c.state_repo.set(item.id, PipelineState.QUEUED, title=item.title)
            # Record BEFORE clearing: record_success wipes the in-memory attempt count,
            # and a reopen is the strongest rework signal there is — a human looked at
            # the result and sent it back.
            await c.quality_repo.record(
                work_item_id=item.id, kind=QualityKind.REOPENED,
                actor="human", detail=f"reopened from state {item.state!r}; cleared {held}",
            )
            c.retry_policy.record_success(item.id)  # fresh retries on reopen
            self._processed.pop(item.id, None)
            await self._provider(item.project).add_comment(
                item.id,
                "<div><b>🔄 Reopened</b> — moved back to a trigger state; cleared "
                "autopilot tags and will reprocess.</div>",
            )
            self._log.info("reopened item", id=item.id, state=item.state, cleared=held)

    def forget(self, item_id: int) -> None:
        """Drop what this process remembers about an item — the per-cycle dedup and the
        retry budget — so a person's "run it again" is not silently ignored by either."""
        self._processed.pop(item_id, None)
        self._c.retry_policy.record_success(item_id)

    async def _reconcile_released_holds(self) -> None:
        """Items held as "Needs human" whose hold tag a person removed in ADO.

        The hold lives in two places — the tag on the item and the pipeline state here —
        and only the tag is visible to people, so only the tag gets removed. The state
        then kept the item in the Needs-human column, the queue page and every digest
        indefinitely. The tag is the source of truth; the state follows it:

        - done tag, or a done / resolved state → Done
        - review tag → In review
        - otherwise → Queued, with fresh retries (removing the hold means "carry on")
        """
        c, cfg = self._c, self._config
        hold = (cfg.escalation_tag or "").lower()
        if not hold:
            return
        held = [s for s in await c.state_repo.all() if s.state == PipelineState.NEEDS_HUMAN]
        if not held:
            return
        try:
            items = await c.ado.get_work_items_by_ids([s.work_item_id for s in held])
        except Exception as exc:  # noqa: BLE001
            self._log.warning("released-hold reconcile: fetch failed", error=describe_exc(exc))
            return
        done_states = {x.strip().lower() for x in [*cfg.done_states, cfg.resolved_state] if x}
        for item in items:
            tags = {t.lower() for t in item.tags}
            if hold in tags:
                continue
            state_now = (item.state or "").strip().lower()
            if (cfg.processed_tag or "").lower() in tags or state_now in done_states:
                new_state = PipelineState.DONE
            elif (cfg.review_tag or "").lower() in tags:
                new_state = PipelineState.IN_REVIEW
            else:
                new_state = PipelineState.QUEUED
                self.forget(item.id)
            await c.state_repo.set(item.id, new_state, title=item.title)
            self._log.info("hold released in ADO — state follows", id=item.id,
                           state=new_state.value)

    async def _reconcile_restart_requests(self) -> None:
        """Force a CLEAN re-run for items a human tagged with ``restart_tag``.

        Reopen (above) *resumes* an item mid-loop — right when a human fixed a
        blocker and wants it to carry on. Restart is the opposite intent: the run
        went wrong and the human wants it redone from scratch. So this wipes the
        item's saved SDLC progress (→ starts at stage 0), clears any skip tags,
        resets the retry budget, and dispatches it immediately — from ANY state
        (Done, in review, held...), not only trigger states. The fresh run reads the
        item's latest comments, which is where the human writes what to do differently.

        Loop-safe: the restart tag is removed before dispatch, and the item is marked
        processed for this cycle so the pending query below can't double-dispatch it.
        """
        c, cfg = self._c, self._config
        tag = cfg.restart_tag
        if cfg.dry_run or not tag:
            return
        try:
            tagged = await self._from_every_provider("get_all_tagged_work_items")
        except Exception as exc:  # noqa: BLE001
            self._log.warning("restart reconcile: fetch failed", error=describe_exc(exc))
            return
        tag_l = tag.lower()
        skip_tags = {t.lower() for t in (
            cfg.processed_tag, cfg.review_tag, cfg.escalation_tag, cfg.failed_tag, cfg.live_tag,
        ) if t}
        for item in tagged:
            if tag_l not in {t.lower() for t in item.tags} or item.id in self._live:
                continue  # not requested, or a live session — don't yank it
            await self._provider(item.project).remove_tag(item.id, tag)
            for held in [t for t in item.tags if t.lower() in skip_tags]:
                await self._provider(item.project).remove_tag(item.id, held)
            # Wipe SDLC progress → a true restart, not a resume. Best-effort: a
            # missing/absent row (non-SDLC item) is fine.
            with contextlib.suppress(Exception):
                await c.sdlc_state_repo.clear(item.id)
            c.retry_policy.record_success(item.id)  # fresh retry budget
            await c.state_repo.set(item.id, PipelineState.QUEUED, title=item.title)
            self._processed[item.id] = datetime.now(UTC)  # block same-cycle re-pick
            await self._provider(item.project).add_comment(
                item.id,
                "<div><b>♻️ Restart requested</b> — cleared SDLC progress; reprocessing "
                "from scratch using your latest comments.</div>",
            )
            self._log.info("restart requested", id=item.id, state=item.state)
            self._spawn(item)

    def has_live_session(self, item_id: int) -> bool:
        """Is THIS process actually running an interactive session for the item?

        The live tag alone cannot answer it: a run killed with its process leaves the
        tag behind forever. Only the in-memory table knows, which is why the board's
        Run button has to ask rather than read the tag.
        """
        return item_id in self._live

    async def _reconcile_stage_entries(self) -> None:
        """Start items whose stage was released by hand (the board's ▶ Run).

        A queue state marked ``auto=false`` is deliberately absent from the poll
        query, so a manual start cannot go through the state: moving the item into a
        trigger state to make it pollable would erase the one thing that says which
        role is due, and the run would fall back to the default profile — QC pressing
        Run would get the whole pipeline. The tag is found by a tag-only query, so the
        item starts exactly where it stands, in the role its state names.
        """
        c, cfg = self._c, self._config
        if cfg.dry_run:
            return
        # tag -> role it forces (None = the shared tag: the state picks). The same map a
        # dashboard explains triggers from, so what is shown is exactly what is swept.
        run_now = run_now_tags(cfg)
        if not run_now:
            return
        # A role's EXPLICIT entry_tag is the only unleased kind: it is per-machine
        # configuration, typed on this machine's Roles page. The shared tag and the
        # derived `<shared>:<role>` tags exist identically on every machine of a fleet
        # (every machine knows the built-in roles), so two can take the same item.
        own_tags = set(entry_tags(cfg))
        # Query by the RUN-NOW tags themselves. This used to read the trigger-tag query,
        # which quietly halved what the tag means: an item the autopilot was not already
        # holding never appeared in the result set, so tagging it did nothing at all —
        # no pickup, no error, nothing in the log. And an item nobody is holding is
        # precisely what a person reaches for this tag for (#9004). Every tag is listed
        # on its own because WIQL's `[System.Tags] CONTAINS` matches WHOLE tags: the
        # shared tag does not find `autopilot-run:qc`.
        lookup = list(run_now)
        try:
            tagged = await self._from_every_provider("get_work_items_tagged_any", lookup)
        except Exception as exc:  # noqa: BLE001
            self._log.warning("stage entry reconcile: fetch failed", error=describe_exc(exc))
            return
        picks: list[tuple[WorkItemInfo, dict[str, str], str]] = []
        for item in tagged:
            held = {(t or "").strip().lower(): t for t in item.tags}
            hits = [t for t in held if t in run_now]
            # A tag that names a role is the more specific instruction; with both the
            # shared tag and a role tag on one item, the role tag must not lose to
            # whichever ADO happened to list first.
            hit = next((t for t in hits if run_now[t]), hits[0] if hits else None)
            if hit is None or item.id in self._live or item.id in self._processed:
                continue
            picks.append((item, held, hit))
        # Claims run concurrently — each waits out the settle period, and doing them one
        # after another would stall the poll by that much per item.
        contested = ([i for i, _h, hit in picks if hit not in own_tags]
                     if self._lease_active() else [])
        if contested:
            won = await asyncio.gather(*(self._claim_run_now(i) for i in contested))
            lost = {i.id for i, ok in zip(contested, won, strict=True) if not ok}
            picks = [p for p in picks if p[0].id not in lost]
        for item, held, hit in picks:
            # one-shot: the run-now tag is consumed on pickup
            await self._provider(item.project).remove_tag(item.id, held[hit])
            item.tags = [t for t in item.tags if t != held[hit]]
            # A role's OWN run-now tag names the role — that is the only reason to give a
            # role one rather than use the shared tag. The map was built and then used for
            # nothing but matching, so the role it named was dropped on the floor and the
            # run fell back to whatever the item's STATE resolved to: on a state no role
            # waits in, that is `sdlc_default_profile`, i.e. tagging one role's run-now tag
            # ran the WHOLE pipeline. The shared tag keeps its documented meaning — it is
            # the state that picks the role — and pins nothing.
            role = run_now.get(hit) or ""
            if role:
                await self._pin_profile(item, role)
            await c.state_repo.set(item.id, PipelineState.QUEUED, title=item.title)
            self._processed[item.id] = datetime.now(UTC)  # block same-cycle re-pick
            self._log.info(
                "stage entry released", id=item.id, state=item.state, tag=held[hit],
                profile=role or profile_for_state(item.state or "", cfg) or "(default)",
                pinned=bool(role),
            )
            self._spawn(item)

    async def _pin_profile(self, item: WorkItemInfo, role: str) -> None:
        """Stamp which role this run is, exclusively — the same act as the board's ▶ Run.

        Written to ADO so the answer survives a restart mid-run, and mirrored into the
        in-memory item because the dispatch that follows reads ``item.tags`` and would
        otherwise need a re-fetch to see a tag this process just added. Only ONE may
        stick: two pins would let the engine run whichever it saw first.
        """
        cfg = self._config
        wanted = profile_tag(role, cfg)
        for stale in profile_pins(item.tags, cfg):
            if stale.strip().lower() == wanted.lower():
                continue
            with contextlib.suppress(Exception):   # best-effort: the new pin still lands
                await self._provider(item.project).remove_tag(item.id, stale)
            item.tags = [t for t in item.tags if t != stale]
        if any(t.strip().lower() == wanted.lower() for t in item.tags):
            return
        await self._provider(item.project).add_tag(item.id, wanted)
        item.tags = [*item.tags, wanted]

    # ── lease on the shared run-now tag ──────────────────────────────────────

    # Work-item claims are scoped to an episode (see claims.current_episode), so the key
    # itself does not need to vary — it only has to differ from other claim kinds.
    _RUN_NOW_KEY = "runnow"

    def _lease_active(self) -> bool:
        """Should a shared-tag pickup be claimed first? "auto" = only in a fleet: a
        standalone machine has nobody to race, and a claim comment there is just noise."""
        cfg = self._config
        mode = (getattr(cfg, "run_now_lease", "auto") or "auto").strip().lower()
        if mode == "off":
            return False
        if mode == "on":
            return True
        return bool((getattr(cfg, "fleet_role", "") or "").strip())

    async def _claim_run_now(self, item: WorkItemInfo) -> bool:
        """Is this machine the one that starts ``item``? The same protocol as the PR
        conflict claim — post a marked comment, wait for the others', earliest wins —
        on the work item, since that is the only state the machines share.

        Every doubt resolves to "do not act": an unreadable comment list, or our own
        claim not showing up on re-read, means we cannot know who won, and a missed
        pickup is retried on the next tag while a double run is two PRs for one item.
        """
        cfg = self._config
        me = claims.safe_key(claims.machine_name(cfg))
        key = self._RUN_NOW_KEY
        provider = self._provider(item.project)
        try:
            existing = claims.claims_in_comments(
                claims.current_episode(await provider.get_work_item_comments(item.id)), key)
            if existing:
                owner = claims.winner(existing)
                if owner != me:
                    self._log.info("run-now item already claimed by another machine",
                                   id=item.id, by=owner)
                return owner == me
            await provider.add_comment(
                item.id,
                f"<div>🔒 Máy <b>{html_escape(me)}</b> nhận chạy item này — các máy "
                f"autopilot khác sẽ bỏ qua.<br/><sub>{claims.marker(key, me)}</sub></div>",
            )
            settle = max(0, int(getattr(cfg, "run_now_claim_settle_seconds", 6) or 0))
            if settle:
                await asyncio.sleep(settle)
            found = claims.claims_in_comments(
                claims.current_episode(await provider.get_work_item_comments(item.id)), key)
        except Exception as exc:  # noqa: BLE001 — cannot tell who owns it: do not act
            self._log.warning("run-now claim failed — not acting", id=item.id,
                              error=describe_exc(exc))
            return False
        if not found:
            self._log.warning("run-now claim not visible on re-read — not acting", id=item.id)
            return False
        owner = claims.winner(found)
        if owner != me:
            self._log.info("run-now claim lost — another machine was first",
                           id=item.id, by=owner)
        return owner == me

    # ── plan first ──────────────────────────────────────────────────────────

    def _plan_mode(self, item: WorkItemInfo) -> str:
        """"plan" (run plan-only), "approved" (build, following the approved plan) or ""
        (not a plan-first item). Read from the tags every time rather than remembered,
        so a restart between the plan and its approval changes nothing."""
        cfg = self._config
        tags = {(t or "").strip().lower() for t in item.tags}
        first = (cfg.plan_first_tag or "").strip().lower()
        qualifies = bool(first and first in tags)
        floor = float(cfg.plan_first_min_points or 0)
        if not qualifies and floor > 0:
            # WorkItemInfo carries no Story Points / Effort today; read them if a provider
            # ever attaches them, otherwise only the tag can qualify an item.
            points = getattr(item, "story_points", None) or getattr(item, "effort", None)
            with contextlib.suppress(TypeError, ValueError):
                qualifies = points is not None and float(points) >= floor
        if not qualifies:
            return ""
        approved = (cfg.plan_approved_tag or "").strip().lower()
        return "approved" if approved and approved in tags else "plan"

    def _plan_notes(self) -> tuple[str, str]:
        approved = self._config.plan_approved_tag or "plan-approved"
        plan_only = (
            "## 📝 PLAN-ONLY RUN — write the plan, change nothing\n"
            "This item is marked plan-first: a person approves the approach before any "
            "code is written. In THIS run:\n"
            "- Write an implementation plan in Markdown with these sections: **Scope** "
            "(in / out), **Files & areas** to touch, **Approach**, **Risks**, **Test "
            "plan**, **Open questions**.\n"
            "- Put the WHOLE plan in the result file's `plan` field (a Markdown string). "
            "Do NOT post it yourself — not on the work item, not on any PR: AI Autopilot "
            "posts it on the work item for you. You may not have an Azure DevOps tool or "
            "Work Items access in this session, and that is expected, not a blocker.\n"
            "- Make NO code changes, create no branch, and open NO pull request.\n"
            "- Write the result file with status=completed, the plan in `plan`, and an "
            f"EMPTY artifacts list. A person approves by adding the tag `{approved}`; the "
            "build run starts after that."
        )
        follow = (
            "## ✅ Approved plan — follow it\n"
            "A person approved an implementation plan for this item. It is in the work "
            "item's comments (the plan the autopilot posted before the "
            f"`{approved}` tag was added). Implement THAT plan; where you must depart "
            "from it, record a deviation saying where and why."
        )
        return plan_only, follow

    async def _reconcile_plan_approvals(self) -> None:
        """Start the build run of every held plan a person approved.

        Approval is one tag, added on the board or by the Decision Inbox, so it works
        without anyone also having to remember to clear the hold. The item is waiting
        under the hold tag (that is what stopped it being re-picked after the plan), so
        this releases it the way ▶ Run would: pending + hold tags off, fresh retries,
        dispatched now.
        """
        c, cfg = self._c, self._config
        approved = (cfg.plan_approved_tag or "").strip()
        pending = (cfg.plan_pending_tag or "").strip()
        if cfg.dry_run or not approved or not pending:
            return
        try:
            tagged = await self._from_every_provider("get_work_items_tagged_any", [approved])
        except Exception as exc:  # noqa: BLE001
            self._log.warning("plan approval reconcile: fetch failed", error=describe_exc(exc))
            return
        hold = {(t or "").strip().lower() for t in (cfg.escalation_tag, pending) if t}
        for item in tagged:
            tags = {(t or "").strip().lower() for t in item.tags}
            # Not gated on _processed: the plan run itself stamped it, and an approval
            # given within the hour must not wait for that stamp to age out.
            if pending.lower() not in tags or item.id in self._live or item.id in self._inflight:
                continue
            if self._lease_active() and not await self._claim_run_now(item):
                continue
            try:
                for t in [t for t in item.tags if (t or "").strip().lower() in hold]:
                    await self._provider(item.project).remove_tag(item.id, t)
                item.tags = [t for t in item.tags if (t or "").strip().lower() not in hold]
                self.forget(item.id)
                await c.state_repo.set(item.id, PipelineState.QUEUED, title=item.title)
                self._processed[item.id] = datetime.now(UTC)  # block same-cycle re-pick
                await self._provider(item.project).add_comment(
                    item.id,
                    "<div><b>▶️ Kế hoạch đã được duyệt</b> — bắt đầu triển khai theo kế "
                    "hoạch trong comment.</div>",
                )
            except Exception as exc:  # noqa: BLE001 — one item must not stop the sweep
                self._log.warning("plan approval release failed", id=item.id,
                                  error=describe_exc(exc))
                continue
            self._log.info("plan approved — build run starting", id=item.id)
            self._spawn(item)

    # ── autonomy for one run: plan-first + trust ladder ─────────────────────

    async def _decide_autonomy(
        self, item: WorkItemInfo, *, ladder: bool = True,
    ) -> tuple[trust.Rung | None, str]:
        """``(rung, brief_note)`` for this run. ``None`` rung = the machine's own
        autonomy, unchanged — what every path got before these gates existed.

        Never raises: a broken history query falls back to the configured autonomy and
        says so, because losing a run to an analytics read is the wrong trade.
        """
        cfg = self._config
        try:
            mode = self._plan_mode(item)
        except Exception as exc:  # noqa: BLE001
            self._log.warning("plan-first check failed — running normally", id=item.id,
                              error=describe_exc(exc))
            mode = ""
        plan_note, follow_note = self._plan_notes()
        if mode == "plan":
            self._plan_only.add(item.id)
            self._run_rung[item.id] = trust.rung(0)
            self._log.info("plan-first: plan-only run", id=item.id)
            return self._run_rung[item.id], plan_note
        self._plan_only.discard(item.id)
        note = ""
        if mode == "approved":
            note = follow_note
            pending = (cfg.plan_pending_tag or "").strip()
            stale = [t for t in item.tags
                     if pending and (t or "").strip().lower() == pending.lower()]
            for t in stale:
                with contextlib.suppress(Exception):   # best-effort; the run goes ahead
                    await self._provider(item.project).remove_tag(item.id, t)
            item.tags = [t for t in item.tags if t not in stale]
        rung: trust.Rung | None = None
        if ladder and cfg.trust_ladder_enabled:
            try:
                level, reason = await trust.level_for(self._c, item)
                rung = trust.rung(level)
                await self._note_trust(item, level, reason)
            except Exception as exc:  # noqa: BLE001
                self._log.warning("trust ladder unavailable — using configured autonomy",
                                  id=item.id, error=describe_exc(exc))
        if rung is None:
            self._run_rung.pop(item.id, None)
        else:
            self._run_rung[item.id] = rung
        return rung, note

    async def _note_trust(self, item: WorkItemInfo, level: int, reason: str) -> None:
        """Log a scope's level when it CHANGES (once), and record the rung on the run."""
        scope = trust.scope_of(item)
        if self._trust_seen.get(scope) != level:
            self._log.info(
                "trust level", project=scope[0] or "(none)", category=scope[1],
                level=level, label=trust.LEVEL_LABELS.get(level, ""),
                previous=self._trust_seen.get(scope), reason=reason,
            )
            self._trust_seen[scope] = level
        quality = getattr(self._c, "quality_repo", None)
        if quality is not None:
            with contextlib.suppress(Exception):   # analytics must never cost a run
                await quality.record(work_item_id=item.id, kind=trust.TRUST_LEVEL_KIND,
                                     value=level, actor="autopilot", detail=reason)

    def _autonomy_kwargs(self, rung: trust.Rung | None, note: str = "") -> dict:
        """Executor kwargs. ``brief_note`` only when there is one, so an executor (or a
        test double) that predates it is called exactly as before."""
        cfg = self._config
        kw: dict = {
            "autonomy": rung.autonomy if rung else cfg.autonomy_level,
            "draft_pr": rung.draft_pr if rung else cfg.pr_is_draft,
        }
        if note:
            kw["brief_note"] = note
        return kw

    def _review_first(self, item_id: int) -> bool:
        """Does a PR from this run wait for a person (review outcome, no hand-off)?"""
        r = getattr(self, "_run_rung", {}).get(item_id)
        return r.review_first if r is not None else self._config.pr_is_draft

    def _run_autonomy(self, item_id: int) -> str:
        r = getattr(self, "_run_rung", {}).get(item_id)
        return r.autonomy if r is not None else self._config.autonomy_level

    def _is_my_user(self, email: str | None, name: str | None) -> bool:
        """True if the identity is one THIS machine acts for — its owner, or anyone listed
        in ``command_users``. Blank owner and empty list = anyone.

        Ownership only (which items this stream picks up). For "may this person command
        me", call :meth:`_may_command` — that one honours ``commands_from_anyone``."""
        return matches_any_user(email, name, self._config.effective_command_users)

    def _may_command(self, email: str | None, name: str | None) -> bool:
        """True if the identity may issue /commands and @mentions to this machine.

        Same roster as :meth:`_is_my_user` unless ``commands_from_anyone`` is on, in which
        case everyone may command while ownership stays scoped to the roster."""
        return matches_any_user(email, name, self._config.command_allowlist)

    def _owns_item(self, item: WorkItemInfo) -> bool:
        """True if this machine's stream owns the item — mirrors the main poll's candidate
        rule: it carries one of this machine's trigger tags, OR the shared assignee-trigger
        tag AND is assigned to this machine's user."""
        cfg = self._config
        tags = {t.lower() for t in item.tags}
        if {t.lower() for t in cfg.effective_trigger_tags} & tags:
            return True
        atag = (cfg.assignee_trigger_tag or "").strip().lower()
        return bool(
            atag and atag in tags and self._is_my_user(item.assigned_to_email, item.assigned_to)
        )

    async def _reconcile_human_replies(self) -> None:
        """Pick up command comments on this machine's items and act on them.

        Trigger = an explicit ``comment_command`` (e.g. ``/ai fix the null check``) **or an
        @mention of the bot** — not any comment, so this stays intentional and light.

        The @mention half was missing: the same "@AI Autopilot xem lại chỗ này" that works
        on a pull request did nothing on a work item, because this path only ever called
        ``match_command`` (which requires a LEADING /command) and never received the bot
        identity. Mentions now go through ``resolve_command``, the shared helper whose whole
        purpose is that the advisory default for a bare mention can't be honoured in one
        caller and forgotten in another — this was the caller that forgot it.

        Scoping is multi-machine safe:
          • per-machine   — only items this machine's stream OWNS (``_owns_item``);
          • per-commenter — only commands from the user this machine acts for (``_is_my_user``);
          • idempotent    — the watermark is the id of the item's last BOT comment, so once
            the bot has replied a command is never re-run (durable across restarts);
          • bounded       — ``max_comment_rounds`` caps a runaway exchange (one-time notice);
          • cheap         — a cadence gate plus the ownership filter keep the fetch off the
            whole board.
        An in-flight run is never interrupted; its follow-up is deferred (see ``_process``).
        """
        c, cfg = self._c, self._config
        if cfg.dry_run or not cfg.comment_reprocess_enabled or not cfg.comment_commands:
            return
        try:
            tagged = await self._from_every_provider("get_all_tagged_work_items")
        except Exception as exc:  # noqa: BLE001
            self._log.warning("comment reconcile: fetch failed", error=describe_exc(exc))
            return
        # None when comment_mention_enabled is off — the same switch the PR path uses, so
        # mentions are enabled or disabled everywhere at once.
        bot = await c.mention_identity()
        for item in tagged:
            if item.id in self._live or not self._owns_item(item):
                continue  # not this machine's stream — or a live session steers it directly
            try:
                comments = await self._provider(item.project).get_work_item_comments(item.id)
            except Exception as exc:  # noqa: BLE001
                self._log.warning(
                    "comment reconcile: comments fetch failed", id=item.id, error=describe_exc(exc)
                )
                continue
            # Watermark = last BOT comment id → a command is "handled" once the bot has
            # replied after it (durable across restarts). _comment_seen dedups per session.
            bot_ids = [cm["id"] for cm in comments if cm.get("is_bot")]
            baseline = self._comment_seen.get(item.id, max(bot_ids) if bot_ids else 0)
            # Unhandled commands from THIS machine's user, oldest→newest. A comment counts
            # when it names a /command OR @mentions the bot.
            cmds: list[tuple[int, str, bool]] = []
            for cm in comments:
                if (
                    cm["id"] <= baseline
                    or cm.get("is_bot")
                    or not self._may_command(cm.get("created_by_email"), cm.get("created_by"))
                ):
                    continue
                instr = match_command(cm["text"], cfg.comment_commands)
                via_mention = False
                if instr is None and bot is not None:
                    instr = find_bot_mention(cm["text"], bot)
                    via_mention = instr is not None
                if instr:
                    cmds.append((cm["id"], instr, via_mention))
            if not cmds:
                continue
            self._comment_seen[item.id] = cmds[-1][0]
            # A bare @mention carries no command, but everything downstream is keyed on
            # one — so infer it and fold it into the text, exactly as the PR path does.
            parts: list[str] = []
            for cid, instr, via_mention in cmds:
                if via_mention:
                    # Read with what came before it, the bot's own replies included —
                    # "@bot sai rồi" means nothing without the reply it answers.
                    cmd = {"instruction": instr, "via_mention": True,
                           "thread_context": item_context(comments, cid)}
                    advisory = await resolve_command(cfg, cmd)
                    if cmd.get("skip"):
                        continue
                    instr = cmd["instruction"]
                    self._log.info("work-item @mention resolved", id=item.id,
                                   advisory=advisory, instruction=instr[:120])
                parts.append(instr)
            if not parts:
                continue
            instruction = "\n\n".join(parts)
            rounds = self._comment_rounds.get(item.id, 0) + 1
            if rounds > cfg.max_comment_rounds:
                # Tell the human ONCE that we've stopped, and how to force a fresh run.
                if item.id not in self._comment_capped and cfg.restart_tag:
                    self._comment_capped.add(item.id)
                    with contextlib.suppress(Exception):
                        await self._provider(item.project).add_comment(
                            item.id,
                            f"<div>⏸️ <b>Autopilot đã đạt {cfg.max_comment_rounds} vòng xử lý "
                            f"lệnh</b> cho item này. Gắn tag <code>{cfg.restart_tag}</code> để "
                            "buộc chạy lại từ đầu.</div>",
                        )
                self._log.info("comment reconcile: max rounds reached", id=item.id, rounds=rounds)
                continue
            self._comment_rounds[item.id] = rounds
            if item.id in self._inflight:
                # Don't interrupt a run in flight — apply this once it completes.
                self._pending_comment[item.id] = instruction
                self._log.info("/ai command queued (item in flight)", id=item.id)
                continue
            await self._dispatch_with_comment(item, instruction)

    async def _reconcile_stale_queue(self) -> None:
        """Settle "Queued" rows that no poll will ever pick up.

        A row becomes Queued in several places — most often at startup, when every run
        that was In progress is re-queued "to resume". Nothing re-dispatches it; the
        normal poll picks it up only if the item still qualifies. When the work was
        finished some other way meanwhile (a person merged the PR, the item moved on),
        it never qualifies again, and the Now page listed it under "Sắp chạy" for
        months.

        So a Queued row older than ``queue_stale_minutes`` is checked against the
        tracker with the SAME rules the trigger check explains: still eligible → left
        alone; finished (outcome tag, or a closed state) → Done; anything else →
        Needs human, with the reason, because then a person has to decide.
        """
        c, cfg = self._c, self._config
        now = datetime.now(UTC)
        last = getattr(self, "_queue_reconciled_at", None)
        if last is not None and (now - last).total_seconds() < 600:
            return
        self._queue_reconciled_at = now
        stale_after = timedelta(minutes=int(getattr(cfg, "queue_stale_minutes", 30) or 30))
        stale = []
        for st in await c.state_repo.all():
            if st.state != PipelineState.QUEUED or st.work_item_id in self._inflight \
                    or st.work_item_id in self._live:
                continue
            at = st.updated_at if st.updated_at.tzinfo else st.updated_at.replace(tzinfo=UTC)
            if now - at >= stale_after:
                stale.append(st)
        if not stale:
            return
        from ai_autopilot import trigger_check

        items = {i.id: i for i in await c.ado.get_work_items_by_ids(
            [s.work_item_id for s in stale])}
        done_tags = {t.lower() for t in (cfg.processed_tag, cfg.review_tag) if t}
        closed = {"done", "closed", "resolved", "removed", "completed", "released"}
        for st in stale:
            item = items.get(st.work_item_id)
            if item is None:
                await c.state_repo.set(st.work_item_id, PipelineState.DONE,
                                       detail="Không còn trên tracker — gỡ khỏi hàng đợi.")
                continue
            report = trigger_check.explain(item, cfg)
            if report.picked:
                continue                       # genuinely up next
            tags = {t.lower() for t in item.tags}
            if tags & done_tags or (item.state or "").strip().lower() in closed:
                await c.state_repo.set(item.id, PipelineState.DONE, title=item.title,
                                       detail=f"Đã xong ngoài hàng đợi (state «{item.state}»).")
                reason = "finished"
            else:
                first = next((x for x in report.checks if x.ok is False), None)
                why = f"{first.label}: {first.detail}" if first else report.headline
                await c.state_repo.set(
                    item.id, PipelineState.NEEDS_HUMAN, title=item.title,
                    detail=("Nằm trong hàng đợi nhưng không còn đủ điều kiện nhận việc — "
                            + why)[:1900])
                reason = "not-eligible"
            self._log.info("stale queue entry settled", id=item.id, outcome=reason,
                           state=item.state)

    async def _dispatch_with_comment(self, item: WorkItemInfo, comment: str) -> None:
        """Re-enter an autopilot-owned item to act on a fresh human comment: clear its
        skip tags (keep the trigger tag → still owned), re-queue, and dispatch with the
        comment injected into the agent brief."""
        c, cfg = self._c, self._config
        skip_tags = {t.lower() for t in (
            cfg.processed_tag, cfg.review_tag, cfg.escalation_tag, cfg.failed_tag,
        ) if t}
        for held in [t for t in item.tags if t.lower() in skip_tags]:
            await self._provider(item.project).remove_tag(item.id, held)
        item.tags = [t for t in item.tags if t.lower() not in skip_tags]
        c.retry_policy.record_success(item.id)  # fresh retry budget for the follow-up
        await c.state_repo.set(item.id, PipelineState.QUEUED, title=item.title)
        # Mark processed for THIS cycle so the pending query later in _poll_and_process
        # can't ALSO dispatch it (a concurrent double-run) — which happens when the
        # item's ADO state is itself a trigger state (e.g. a held needs_human item whose
        # state is "Active"). _process overwrites this stamp when it starts.
        self._processed[item.id] = datetime.now(UTC)
        item.pending_comment = comment
        await self._provider(item.project).add_comment(
            item.id,
            "<div><b>💬 Got your comment</b> — reprocessing with your latest guidance.</div>",
        )
        self._log.info("reprocessing on human comment", id=item.id)
        self._spawn(item)

    async def _process(self, item: WorkItemInfo) -> None:
        c, cfg = self._c, self._config
        if item.project:
            self._item_projects[item.id] = item.project
        if item.id in self._inflight:
            return  # already running — guard against a concurrent dispatch (double-run)
        self._inflight.add(item.id)
        try:
            async with self._gate:
                try:
                    self._processed[item.id] = datetime.now(UTC)

                    classified = c.router.classify(item)
                    classified = await c.plugins.run_pre_processors(classified)
                    self._log.info(
                        "processing", item=str(item), category=str(classified.category)
                    )

                    if not c.rbac.is_user_allowed(item):
                        self._log.warning("rbac denied user", id=item.id, user=item.created_by)
                        return

                    # AI-native: hand the item to the agent and let it reason end-to-end.
                    # Legacy (hardcoded classify→skill→git): only when no workspace is set.
                    if cfg.workspace_directory:
                        await self._process_agent(item, classified)
                    else:
                        await self._process_legacy(item, classified)
                except Exception as exc:  # noqa: BLE001
                    self._log.error("error processing", id=item.id, error=describe_exc(exc))
                    await c.notifier.notify_error(item, str(exc))
        finally:
            self._inflight.discard(item.id)
        # A human commented while this run was in flight — apply it now as a follow-up
        # pass (on top of what just ran) rather than interrupting mid-run.
        follow = self._pending_comment.pop(item.id, None)
        if follow is not None and not cfg.dry_run:
            await self._dispatch_with_comment(item, follow)

    async def _process_batch(self, items: list[WorkItemInfo]) -> None:
        """Run a linked cluster as ONE agent run, then report PER ITEM.

        The run is shared; everything the board sees is not. Each item keeps its own
        execution record, state, tags, comment, retry budget and metrics — so a batch
        where 2 of 3 PRs land leaves the third FAILED and retryable on its own, and a
        human reading any one work item sees only its own outcome.
        """
        c, cfg = self._c, self._config
        fresh = [i for i in items if i.id not in self._inflight]
        if len(fresh) != len(items):
            # Part of the cluster is already running (webhook / comment re-entry):
            # don't take the whole cluster hostage — let this cycle skip it.
            self._log.info(
                "batch skipped — member already in flight", ids=[i.id for i in items]
            )
            return
        ids = [i.id for i in items]
        self._inflight.update(ids)
        try:
            async with self._gate:
                now = datetime.now(UTC)
                records: dict[int, int] = {}
                try:
                    for item in items:
                        self._processed[item.id] = now
                        classified = c.router.classify(item)
                        await c.plugins.run_pre_processors(classified)
                        if not c.rbac.is_user_allowed(item):
                            self._log.warning(
                                "rbac denied user — batch aborted", id=item.id, user=item.created_by
                            )
                            return
                        await c.state_repo.set(
                            item.id, PipelineState.IN_PROGRESS, title=item.title
                        )
                        await self._apply_outcome(item, "in_progress")
                        await c.notifier.notify_started(item, "agent-batch")
                        records[item.id] = await c.execution_repo.start_execution(
                            item, "agent-batch", trigger_tag=self._matched_tag(item)
                        )
                        # A batch runs at the machine's autonomy (one brief, one rung);
                        # drop whatever an earlier solo run of this item was given.
                        self._run_rung.pop(item.id, None)
                        self._plan_only.discard(item.id)

                    self._log.info("processing batch", ids=ids)
                    results = await c.executor.run_agent_batch(
                        items, autonomy=cfg.autonomy_level, draft_pr=cfg.pr_is_draft
                    )

                    for item in items:
                        result = results.get(item.id)
                        if result is None:  # executor contract says never, be safe anyway
                            result = ExecutionResult.fail(
                                item.id, "agent-batch", "batch returned no result for this item"
                            )
                        await c.execution_repo.complete_execution(records[item.id], result)
                        if result.cost_tokens:
                            await c.cost_tracker.track(records[item.id], result.cost_tokens)
                            metrics.record_cost(result.cost_tokens)
                        await self._handle_agent_result(item, result)
                        await c.plugins.run_post_processors(item, result)
                        status = (
                            "NEEDS_HUMAN" if result.needs_human
                            else ("SUCCESS" if result.success else "FAILED")
                        )
                        metrics.record_task(status.lower(), str(item.category), "agent-batch")
                        metrics.record_duration(str(item.category), result.duration_seconds)
                        self._log.info("batch member finished", id=item.id, status=status)
                except Exception as exc:  # noqa: BLE001 — one crash must not strand the cluster
                    self._log.error("error processing batch", ids=ids, error=describe_exc(exc))
                    for item in items:
                        await c.notifier.notify_error(item, str(exc))
        finally:
            for iid in ids:
                self._inflight.discard(iid)
        # Comments that arrived mid-run are applied per item, one normal run each.
        for item in items:
            follow = self._pending_comment.pop(item.id, None)
            if follow is not None and not cfg.dry_run:
                await self._dispatch_with_comment(item, follow)

    async def _process_agent(self, item: WorkItemInfo, classified: WorkItemInfo) -> None:
        """Control plane around the agent: track, run, read structured result, react."""
        c, cfg = self._c, self._config

        await self._advise_difficulty(item, classified)

        # Execution MODE decides who does the work; the SDLC relay decides WHICH work.
        # They used to be one switch: the engine is headless, and it pre-empted
        # interactive — so turning the relay on to get per-role runs quietly took away
        # the Remote-Control session the team steers, which is the opposite trade for
        # a team that works BY steering. The session now carries the role's stages in
        # its brief (see _build_brief), so it can answer both.
        if cfg.execution_mode == "interactive":
            if len(self._live) >= cfg.max_concurrent:
                self._processed.pop(item.id, None)  # at capacity — retry next cycle
                return
            rung, note = await self._decide_autonomy(classified)
            await self._dispatch_interactive(item, rung=rung, note=note)
            return

        # Headless: the closed-loop engine runs the stages itself. It takes its autonomy
        # from configuration, not from a per-run argument, so the trust ladder does not
        # reach it — only plan-first does, by sending the plan-only run down the plain
        # agent path below (a plan needs no stages).
        rung, note = await self._decide_autonomy(classified, ladder=not cfg.sdlc_loop_enabled)
        if cfg.sdlc_loop_enabled and item.id not in self._plan_only:
            await self._process_sdlc(item, classified)
            return

        await c.state_repo.set(item.id, PipelineState.IN_PROGRESS, title=item.title)
        await self._apply_outcome(item, "in_progress")
        await c.notifier.notify_started(item, "agent")
        record_id = await c.execution_repo.start_execution(
            item, "agent", trigger_tag=self._matched_tag(item)
        )

        result = await c.executor.run_agent(item, **self._autonomy_kwargs(rung, note))

        await c.execution_repo.complete_execution(record_id, result)
        if result.cost_tokens:
            await c.cost_tracker.track(record_id, result.cost_tokens)
            metrics.record_cost(result.cost_tokens)

        await self._handle_agent_result(item, result)
        await c.plugins.run_post_processors(item, result)

        status = (
            "NEEDS_HUMAN" if result.needs_human else ("SUCCESS" if result.success else "FAILED")
        )
        metrics.record_task(status.lower(), str(classified.category), "agent")
        metrics.record_duration(str(classified.category), result.duration_seconds)
        self._log.info(
            "finished", id=item.id, status=status, duration=round(result.duration_seconds, 1)
        )

    async def _process_sdlc(self, item: WorkItemInfo, classified: WorkItemInfo) -> None:
        """Run the item through the closed-loop SDLC engine, then hand it off.

        Reuses the headless bookkeeping and ``_handle_agent_result`` for terminal
        state/tags, then overrides the ADO state with the profile's handoff state so
        the NEXT machine's role (its ``trigger_states``) picks the item up."""
        c = self._c

        # Decide the ROLE first, while the item is still standing in its door state.
        # The very next line moves it to the working state ("Active"), and a state no
        # role waits in resolves to the default profile — so resolving any later meant
        # the door was already gone: QC's item ran the default pipeline while every
        # record said "qc". Resolved once, carried everywhere below.
        profile = resolve_profile_name(
            item.tags, item.work_item_type, self._config, state=item.state or ""
        )
        self._live_profiles[item.id] = profile

        await c.state_repo.set(item.id, PipelineState.IN_PROGRESS, title=item.title)
        await self._apply_outcome(item, "in_progress")
        await c.notifier.notify_started(item, "sdlc")
        record_id = await c.execution_repo.start_execution(
            item, "sdlc", trigger_tag=self._matched_tag(item), profile=profile,
        )

        result = await c.sdlc_engine.run(item, profile=profile)

        await c.execution_repo.complete_execution(record_id, result)
        if result.cost_tokens:
            await c.cost_tracker.track(record_id, result.cost_tokens)
            metrics.record_cost(result.cost_tokens)

        await self._handle_agent_result(item, result)
        await self._apply_sdlc_handoff(item, result, self._live_profiles.pop(item.id, profile))
        await c.plugins.run_post_processors(item, result)

        status = (
            "NEEDS_HUMAN" if result.needs_human else ("SUCCESS" if result.success else "FAILED")
        )
        metrics.record_task(status.lower(), str(classified.category), "sdlc")
        metrics.record_duration(str(classified.category), result.duration_seconds)
        self._log.info(
            "sdlc finished", id=item.id, status=status, duration=round(result.duration_seconds, 1)
        )

    def _warn_unowned_branch(self, item: WorkItemInfo, result: ExecutionResult) -> None:
        """Say NOW when a run named a branch the control plane will not own.

        Ownership is the branch prefix and nothing else, so a branch outside it means
        the merged PR never advances the item and /commands on that PR are ignored —
        both of which only show up later, as "it merged and nothing moved". Cheap to
        say here, and here is where someone can still rename the branch.
        """
        branch = (getattr(result, "branch_name", "") or "").strip()
        prefixes = tuple(
            str(x).strip() for x in (self._config.bot_branch_prefixes or []) if str(x).strip()
        )
        if not branch or not prefixes or is_bot_branch(branch, prefixes):
            return
        self._log.warning(
            "branch is outside the autopilot's prefixes — its PR will not advance the item",
            id=item.id, branch=branch, prefixes=list(prefixes),
            hint=f"rename it to {prefixes[0]}{item.id}-<slug> before the PR merges",
        )

    async def _apply_sdlc_handoff(
        self, item: WorkItemInfo, result: ExecutionResult, profile: str = ""
    ) -> None:
        """On a successful run, mark the hand-off for the next role: the profile's ADO
        state and/or its tag (unless a draft PR awaits review first).

        ``profile`` is passed when the caller already knows which role ran; only fall
        back to resolving it when it does not.
        """
        cfg = self._config
        if cfg.dry_run or not result.success or result.needs_human:
            return
        name = profile or resolve_profile_name(
            item.tags, item.work_item_type, cfg, state=item.state or ""
        )
        state = handoff_state(name, cfg)
        tag = handoff_tag(name, cfg)
        if not state and not tag:
            return
        # A draft PR shouldn't auto-advance to the next role before human review.
        # "Draft" here means "this run's PR waits for a person", which the trust ladder
        # decides per run; without a rung it is the machine's pr_is_draft as before.
        draft_block = (bool(result.pr_url) and self._review_first(item.id)
                       and not cfg.sdlc_advance_on_draft)
        if draft_block:
            self._log.info("sdlc handoff held (draft PR)", id=item.id,
                           would_be=state or tag)
            return
        # State FIRST, and its result is read: a hand-off state that does not exist on
        # this work-item type is refused by ADO, and tagging the next role's lane over a
        # state that never moved hands the item on in name only — the lane claims it,
        # the board still shows it where it was, and the role it was handed to is looking
        # at a column it is not in.
        if state and not await self._provider(item.project).update_state(item.id, state):
            self._log.error(
                "sdlc handoff state refused — item not handed on", id=item.id,
                profile=name, state=state, type=item.work_item_type,
                hint=f"'{state}' must exist on work-item type '{item.work_item_type}'",
            )
            return
        # A hand-off to ANOTHER role means the item is not finished — it is queued for
        # somebody else — so the outcome tag this run just applied has to come off.
        # The poller skips every item carrying one, so with the tag left on, the relay
        # set the state, the board showed the right column, and nothing ever ran there:
        # the chain stopped dead after its first leg and looked like a configuration
        # mistake. Cleared only when a role really does wait in the target state; a
        # hand-off nobody waits for is a deliberate parking spot and stays done.
        next_role = profile_for_state(state, cfg) if state else ""
        if next_role and next_role != name:
            for stale in all_outcome_tags(cfg):
                await self._provider(item.project).remove_tag(item.id, stale)
        if tag:
            # The tag is what a board lane claims, so the next role sees the item in
            # its own queue rather than having to know which state means "mine".
            await self._provider(item.project).add_tag(item.id, tag)
        # The role pin is spent: it said which role THIS run was, and that run has just
        # handed the item on. Nothing ever cleared it, so one press of ▶ Run (or a
        # per-role run-now tag) silently outranked the item's STATE for the rest of its
        # life — the item would land on the next role's door and be picked up as the OLD
        # role again, forever. That is the #8526 shape with a tag in place of a state,
        # and it is invisible: the board shows the right column either way.
        spent = profile_pins(item.tags, cfg)
        for pin in spent:
            with contextlib.suppress(Exception):     # best-effort; the hand-off stands
                await self._provider(item.project).remove_tag(item.id, pin)
        item.tags = [t for t in item.tags if t not in spent]
        self._log.info("sdlc handoff", id=item.id, profile=name, state=state, tag=tag,
                       to=next_role or "(nobody waits — parked)", released=spent or None)

    async def _dispatch_interactive(
        self, item: WorkItemInfo, *, rung: trust.Rung | None = None, note: str = "",
    ) -> None:
        """Launch a Remote-Control session for the item; finalise later from its result.

        ``rung``/``note`` come from ``_decide_autonomy``; omitted, the session gets the
        machine's configured autonomy exactly as before."""
        c, cfg = self._c, self._config
        plan_only = rung is not None and item.id in self._plan_only
        if rung is None:
            # Called without a decision (a direct caller): nothing from an earlier run of
            # this item may leak into how this one is judged.
            self._run_rung.pop(item.id, None)
            self._plan_only.discard(item.id)
        # Which role is this? On a central machine every role runs in one process, so
        # it cannot be a property of the machine, and it is not a property of the
        # work-item type either (a Bug is a Bug at every step). Where the item STANDS
        # is the only thing that records it — so the ADO state picks the profile, and
        # the session is briefed on that role's steps alone.
        # Unwired install → no profile → the whole-item brief it has always had.
        # With the relay on, the profile is resolved the same way the engine would
        # (tag > machine pin > state > work-item type > default), so an interactive
        # run does the SAME stages a headless one would have. With it off, only an
        # explicitly wired state scopes the run — otherwise the brief is the whole
        # item, exactly as before.
        if cfg.sdlc_loop_enabled:
            profile = resolve_profile_name(
                item.tags, item.work_item_type, cfg, state=item.state or ""
            )
            stages = resolve_stages(item.tags, item.work_item_type, cfg, state=item.state or "")
        else:
            profile = profile_for_state(item.state or "", cfg)
            stages = profile_stages(profile, cfg) if profile else None
        if plan_only:
            # A plan is not one role's steps and opens nothing: the brief's plan-only
            # section is the whole job.
            stages = None
        launched, session, run_dir = await c.executor.dispatch_interactive(
            item, stages=stages,
            # Whether this role opens a PR at all. Its stages already said so — only the
            # `pr` stage produces one — but nothing read that, so a QC run was briefed to
            # open a pull request and duly did.
            opens_pr=False if plan_only else (role_opens_pr(profile, cfg) if profile else True),
            **self._autonomy_kwargs(rung, note),
        )
        if not launched:
            await self._handle_agent_result(
                item, ExecutionResult.fail(item.id, "interactive", "failed to launch session")
            )
            return
        self._live_dirs[item.id] = run_dir
        # Mark it live so a restart doesn't re-dispatch (and re-open) a duplicate session.
        if cfg.live_tag and not cfg.dry_run:
            await self._provider(item.project).add_tag(item.id, cfg.live_tag)
        await c.state_repo.set(
            item.id, PipelineState.IN_PROGRESS, title=item.title, detail=f"live session: {session}"
        )
        await self._apply_outcome(item, "in_progress")
        # Two roles working at once on one machine both reading "Active" is a board
        # that cannot say who is holding the item. A wired stage names its own
        # working state ("In Testing"), which is applied over the global one.
        working = working_state_for(profile, cfg) if profile else ""
        if working and not cfg.dry_run:
            await self._provider(item.project).update_state(item.id, working)
        record_id = await c.execution_repo.start_execution(
            item, f"interactive:{session}", trigger_tag=self._matched_tag(item),
            profile=profile,
        )
        await self._track_live(item.id, record_id, run_dir, profile or "")
        # Say WHAT this session was sent to do. The relay means a run is no longer
        # "the whole item" — it is one role's steps — and a reader of the work item
        # cannot see that anywhere else. Without it the same sentence appears whether
        # the session is running a single QC check or the entire pipeline.
        scope = ""
        if stages:
            steps = " → ".join(st.name for st in stages)
            scope = (
                f"<br/>Running <b>{profile}</b>: <code>{steps}</code>"
                "<br/><i>Only these steps — a later role picks the item up from its "
                "own board.</i>"
            )
        if plan_only:
            scope = ("<br/>📝 <b>Chế độ lập kế hoạch</b>: phiên này chỉ đăng kế hoạch triển "
                     "khai, không sửa code, không mở PR.")
        await self._provider(item.project).add_comment(
            item.id,
            "<div><b>🎮 Live session started</b><br/>Remote Control enabled — open claude.ai "
            f"and attach to session <code>{session}</code> to watch or steer it."
            f"{scope}</div>",
        )
        # Broadcast the start to Teams/Zalo/email as every other execution mode does. This
        # path only ever wrote the ADO comment above, so on an interactive machine a
        # "completed" card arrived with no "started" card before it. `post_comment=False`
        # because the comment right above already says it, with the session id.
        await c.notifier.notify_started(item, f"interactive:{session}", post_comment=False)
        self._log.info(
            "interactive session dispatched", id=item.id, session=session,
            profile=profile or "(whole item)",
            stages=[st.name for st in stages] if stages else [],
        )

    async def _fill_changed_files(self, result) -> None:
        """Give an interactive result the file list its PR(s) actually changed.

        A live session commits and pushes by itself, so the executor never sees the diff
        and the result arrived with no files — which the run score read as "no file
        changed" (scope 0/15) and, with the rest of its signals, held a PR that fixed a
        build for a human. The PR is the record of what changed; ask it. Best-effort:
        a failed lookup leaves the result as it was."""
        if result.files_changed or not result.success:
            return
        urls = list(dict.fromkeys([*(result.pr_urls or []), result.pr_url or ""]))
        files: list[str] = []
        for url in (u for u in urls if u):
            with contextlib.suppress(Exception):
                files += await self._c.ado.pull_request_changed_files(url)
        if files:
            result.files_changed = list(dict.fromkeys(files))

    async def _gate_interactive(self, item: WorkItemInfo, result, run_dir: str) -> None:
        """The relay's test gate, for a session a person steered.

        The closed loop's gates used to be headless-only, so an interactive relay
        handed work to QC whether or not its tests passed — the one check that most
        decides whether the next role is wasting its time. A steered session cannot be
        revised from here (a person is driving it), but it CAN be stopped from passing
        broken work on: a red suite turns the run into "needs a human", with the
        failing tests in the comment, and the hand-off does not happen.

        Only with the relay on and ``sdlc_interactive_gate`` set; the gate itself
        follows ``test_gate_enabled`` and its skip rules exactly as the headless loop
        does, so "no runner here" is a pass, not a block.
        """
        cfg = self._config
        if not (cfg.sdlc_loop_enabled and cfg.sdlc_interactive_gate):
            return
        if not result.success or result.needs_human:
            return
        try:
            verdict = await TestGate(cfg).run(run_dir)
        except Exception as exc:  # noqa: BLE001 — a broken gate must not lose the run
            self._log.warning("interactive test gate errored", id=item.id,
                              error=describe_exc(exc))
            return
        if verdict.passed:
            if verdict.ran:
                self._log.info("interactive test gate passed", id=item.id,
                               summary=verdict.summary)
            return
        failing = "".join(f"<li><code>{html_escape(f)}</code></li>" for f in verdict.failures[:15])
        result.needs_human = True
        result.error = (
            f"Cổng kiểm thử chặn chuyển vai: {html_escape(verdict.summary or '')}"
            + (f"<ul>{failing}</ul>" if failing else "")
            + "Sửa test rồi chạy lại item (hoặc gắn lại tag chạy) để chuyển sang vai kế tiếp."
        )
        self._log.warning("interactive test gate blocked the hand-off", id=item.id,
                          summary=verdict.summary, failures=len(verdict.failures))

    async def _finalize_live_sessions(self) -> None:
        """Finalise interactive sessions whose result.json has appeared."""
        c, cfg = self._c, self._config
        for item_id, record_id in list(self._live.items()):
            run_dir = self._live_dirs.get(item_id, cfg.workspace_directory)
            item = await self._provider_for_id(item_id).get_work_item(item_id)
            if item is None:
                await self._untrack_live(item_id)
                # The work item is gone — nothing can reuse this session any more.
                await c.executor.close_interactive(run_dir, item_id)
                await c.executor.release_scratch(self._live_dirs.pop(item_id, None))
                continue
            result = c.executor.finalize_interactive(item, run_dir)
            if result is None:
                # Still running — or wedged, which from here looks identical. The
                # watchdog is the only thing that can tell them apart.
                await self._watch_live_session(item, run_dir, record_id)
                continue
            self._quiet_warned.discard(item_id)
            await self._fill_changed_files(result)
            await self._gate_interactive(item, result, run_dir)
            await c.execution_repo.complete_execution(record_id, result)
            if result.cost_tokens:
                await c.cost_tracker.track(record_id, result.cost_tokens)
                metrics.record_cost(result.cost_tokens)
            await self._remove_live_tag(item_id)
            await self._handle_agent_result(item, result)
            # Hand on to the next role. _process_sdlc did this for the headless engine
            # only, so once a role's stages could run in a STEERED session the relay
            # stopped one step short: the work was done and the item sat in this
            # role's state, where the next role's board never looks.
            await self._apply_sdlc_handoff(item, result, self._live_profiles.pop(item_id, ""))
            self._processed[item_id] = datetime.now(UTC)
            await self._untrack_live(item_id)
            closed = await self._close_live_session(item_id, run_dir)
            scratch = self._live_dirs.pop(item_id, None)
            if closed:
                await c.executor.release_scratch(scratch)
            self._log.info(
                "interactive session finalized",
                id=item_id,
                status="SUCCESS" if result.success else "FAILED",
            )
        await self._finalize_orphan_sessions()

    # Quiet enough to mention in the log, not enough to act on. Deliberately the same
    # number the In-flight page paints a row red at, so the page and the log never
    # disagree about which runs are the ones worth looking at.
    _QUIET_WARN_SECONDS = 180

    async def _watch_live_session(
        self, item: WorkItemInfo, run_dir: str, record_id: int
    ) -> None:
        """Notice a live session that has stopped producing anything, and end it.

        A headless run has always had a ceiling (``task_timeout_minutes``). An
        interactive one had none: the only thing that finalised it was its own result
        file, and a wedged session never writes one — so an MCP call that never
        returned, or a console that died with the process that launched it, held the
        item's live tag and its worktree indefinitely while the board showed it as
        being worked on. Nobody was told, because from this side "busy" and "wedged"
        produce exactly the same silence.

        The measure is SILENCE, not elapsed time. Long runs are normal and a human
        steering from Remote Control is allowed to think; what is never normal is a
        session that has produced nothing for an hour.
        """
        cfg = self._config
        quiet = self._c.executor.interactive_quiet_seconds(run_dir, item.id)
        if quiet is None:
            return  # no session recorded here — nothing to judge
        limit = max(0, cfg.interactive_idle_timeout_minutes) * 60
        if limit and quiet >= limit:
            await self._give_up_on_live_session(item, run_dir, record_id, quiet)
            return
        if quiet < self._QUIET_WARN_SECONDS:
            self._quiet_warned.discard(item.id)
            return
        if item.id not in self._quiet_warned:
            self._quiet_warned.add(item.id)
            last, _ = self._c.executor.interactive_last_activity(run_dir)
            self._log.warning(
                "live session has gone quiet", id=item.id, quiet_s=int(quiet),
                last=last[:160] or "(nothing recorded)",
                gives_up_in_s=int(limit - quiet) if limit else None,
                hint="watch it at /dashboard/now, or attach to the session to steer it",
            )

    async def _give_up_on_live_session(
        self, item: WorkItemInfo, run_dir: str, record_id: int, quiet: float
    ) -> None:
        """Close a session that is past the silence ceiling and release its item.

        The scratch worktree is deliberately KEPT. What this knows is that the session
        stopped talking — not that its work was worthless — and the branch, the build
        state and the conversation are all still in there. Releasing it would turn a
        stalled run into a repeat of the whole run; keeping it means ▶ Run resumes.
        """
        c, cfg = self._c, self._config
        last, _ = c.executor.interactive_last_activity(run_dir)
        reason = (
            f"Live session produced nothing for {int(quiet // 60)} minutes "
            f"(ceiling: interactive_idle_timeout_minutes = "
            f"{cfg.interactive_idle_timeout_minutes}), so it was closed. "
            + (f"Last thing it did: {last[:200]}. " if last else
               "It never recorded an action — the console most likely died at startup. ")
            + "Its worktree was kept, so pressing Run on the board resumes from where "
              "it stopped rather than starting again."
        )
        await c.executor.close_interactive(run_dir, item.id)
        result = ExecutionResult.fail(item.id, "interactive", reason)
        await c.execution_repo.complete_execution(record_id, result)
        await self._remove_live_tag(item.id)
        await self._untrack_live(item.id)
        self._live_dirs.pop(item.id, None)
        self._quiet_warned.discard(item.id)
        # Routed through the normal failure path so this reaches a person the same way
        # every other failure does — retry budget, escalation, ADO comment, notifier —
        # rather than being a silent log line about an item that just stopped moving.
        await self._handle_agent_result(item, result)
        self._processed[item.id] = datetime.now(UTC)
        self._log.warning("live session gave up - closed and released", id=item.id,
                          quiet_s=int(quiet), last=last[:160])

    async def _track_live(self, item_id: int, record_id: int, run_dir: str,
                          profile: str) -> None:
        """Register a live session in memory AND in the DB (see ``LiveSession``)."""
        self._live[item_id] = record_id
        if profile:
            self._live_profiles[item_id] = profile
        repo = getattr(self._c, "live_session_repo", None)
        if repo is not None:
            try:
                await repo.put(item_id, record_id, run_dir, profile)
            except Exception as exc:  # noqa: BLE001 — memory still holds it, as before
                self._log.warning("live session not persisted", id=item_id,
                                  error=describe_exc(exc))

    async def _untrack_live(self, item_id: int) -> None:
        self._live.pop(item_id, None)
        self._live_profiles.pop(item_id, None)
        repo = getattr(self._c, "live_session_repo", None)
        if repo is not None:
            try:
                await repo.delete(item_id)
            except Exception as exc:  # noqa: BLE001
                self._log.warning("live session row not removed", id=item_id,
                                  error=describe_exc(exc))

    async def _restore_live_sessions(self) -> set[int]:
        """Reload the live sessions a previous process left; their record ids."""
        repo = getattr(self._c, "live_session_repo", None)
        if repo is None:
            return set()
        try:
            rows = await repo.all()
        except Exception as exc:  # noqa: BLE001
            self._log.warning("live sessions not restored", error=describe_exc(exc))
            return set()
        for row in rows:
            self._live[row.work_item_id] = row.record_id
            if row.run_dir:
                self._live_dirs[row.work_item_id] = row.run_dir
            if row.profile:
                self._live_profiles[row.work_item_id] = row.profile
        if rows:
            self._log.info("restored live interactive sessions", count=len(rows),
                           ids=sorted(r.work_item_id for r in rows))
        return {r.record_id for r in rows if r.record_id}

    async def _close_live_session(self, item_id: int, run_dir: str) -> bool:
        """Shut the item's Remote-Control console now that it is finalised.

        The CLI is a REPL: it writes ``result.json`` and then sits idle forever, so
        nothing closes the console on its own. Whether *now* is the right moment is
        the operator's call (``interactive_close_on``) — under the default
        ``pr_closed`` the console and its scratch stay alive while the PR is open, so
        review feedback can be worked in the SAME session; the PR monitor closes it
        when the PR merges. Returns True when the scratch may also be released.
        """
        if self._config.interactive_close_on != "result":
            return False
        try:
            await self._c.executor.close_interactive(run_dir, item_id)
        except Exception as exc:  # noqa: BLE001 — never block finalise on cleanup
            self._log.warning("could not close interactive session",
                              id=item_id, error=describe_exc(exc))
        return True

    async def _remove_live_tag(self, item_id: int) -> None:
        cfg = self._config
        if cfg.live_tag and not cfg.dry_run:
            await self._provider_for_id(item_id).remove_tag(item_id, cfg.live_tag)

    async def _finalize_orphan_sessions(self) -> None:
        """Interactive sessions tagged live but not tracked in-memory (e.g. after a
        restart) — finalise from their deterministic scratch once the result lands."""
        c, cfg = self._c, self._config
        if not cfg.live_tag:
            return
        try:
            tagged = await self._from_every_provider("get_all_tagged_work_items")
        except Exception as exc:  # noqa: BLE001
            self._log.warning("orphan finalize: fetch failed", error=describe_exc(exc))
            return
        live = cfg.live_tag.lower()
        # Buffered: a restart strands every item a previous process was holding, so this
        # produced one near-identical warning per item at exactly the moment the log is
        # being read for why the restart happened.
        newly_stranded: list[int] = []
        for item in tagged:
            if item.id in self._live or live not in {t.lower() for t in item.tags}:
                continue
            run_dir = c.executor.interactive_scratch_dir(item.id)
            result = c.executor.finalize_interactive(item, run_dir)
            if result is None:
                # Either the console is still working, or it died with the process
                # that launched it and will never write a result. This side cannot
                # tell the two apart — but silence is the wrong answer to both,
                # because the live tag makes the poller skip the item forever and
                # pressing ▶ Run on it does nothing visible.
                if item.id not in self._stranded:
                    self._stranded.add(item.id)
                    newly_stranded.append(item.id)
                continue
            await self._remove_live_tag(item.id)
            self._stranded.discard(item.id)
            # Record it. This path used to notify and update ADO without ever opening a
            # row, so a session that outlived a restart finished in silence as far as
            # every number is concerned: no History entry, no tokens counted, and —
            # because "is this PR ours" is answered from the work items we have runs
            # for — its pull request missing from the merge rate and the cost per
            # shipped PR. The card's "Duration 00:00" was the visible corner of it:
            # with no row, nothing backfilled the time either.
            await self._fill_changed_files(result)
            record_id = await c.execution_repo.start_execution(
                item, "interactive:(recovered)", trigger_tag=self._matched_tag(item),
                started_at=datetime.now(UTC) - timedelta(seconds=result.duration_seconds),
            )
            await c.execution_repo.complete_execution(record_id, result)
            if result.cost_tokens:
                await c.cost_tracker.track(record_id, result.cost_tokens)
                metrics.record_cost(result.cost_tokens)
            await self._handle_agent_result(item, result)
            self._processed[item.id] = datetime.now(UTC)
            # Inside the loop, where `item` and `run_dir` are THIS session's. They used
            # to sit after it, under `if newly_stranded:` — reading whatever the last
            # iteration happened to leave behind. Since `newly_stranded` only fills from
            # sessions that are still RUNNING, the console it closed and the worktree it
            # deleted were usually a live session's, taking unfinished work with them;
            # and the orphan actually finalised here was never closed or released at all.
            if await self._close_live_session(item.id, run_dir):
                await c.executor.release_scratch(run_dir)
            self._log.info("orphan interactive session finalized", id=item.id)
        if newly_stranded:
            # The remedy moved and this line did not follow it. ▶ Run has released a
            # stranded live tag since it learned to ask the poller whether a session is
            # REALLY running — the tag cannot answer that, only the in-memory table can.
            # Naming the restart tag instead sent people to something heavier than the
            # job needs: it releases the item by WIPING its SDLC progress and starting
            # the whole profile again.
            self._log.warning(
                "items tagged live with no session in this process",
                count=len(newly_stranded), ids=sorted(newly_stranded)[:12],
                tag=cfg.live_tag,
                hint="press ▶ Run on the board — it checks whether a session is really "
                     f"running and clears the tag when none is. ({cfg.restart_tag} also "
                     "releases it, but wipes the item's SDLC progress.)",
            )

    @staticmethod
    def _spec_conformance(
        item: WorkItemInfo | None, result: ExecutionResult
    ) -> float | None:
        """Share of the item's acceptance criteria covered by a passing test case.

        None whenever it cannot be said honestly: the item names no criteria, or the run
        wrote and ran no cases. Cases and results are joined on title, because the agent
        writes a case once and reports its outcome separately.
        """
        if item is None:
            return None
        acs = spec_readiness.numbered_acs_from_html(item.acceptance_criteria or "")
        if not acs:
            return None
        cases: dict[str, dict[str, str]] = {}
        for c in result.test_cases or []:
            cases[c.title.strip().lower()] = {"title": c.title, "ac": c.ac, "outcome": ""}
        for r in result.test_results or []:
            key = r.title.strip().lower()
            row = cases.setdefault(key, {"title": r.title, "ac": r.ac, "outcome": ""})
            row["outcome"] = r.outcome
            row["ac"] = row["ac"] or r.ac
        if not cases:
            return None
        return traceability.conformance(traceability.coverage(acs, list(cases.values())))

    def _score_run(
        self, result: ExecutionResult, item: WorkItemInfo | None = None
    ) -> RunScore | None:
        """Grade a successful run from its objective signals (None if disabled)."""
        cfg = self._config
        if not cfg.pr_scoring_enabled:
            return None
        inp = ScoreInput(
            completed=result.success,
            has_pr=bool(result.pr_url or result.pr_urls),
            files_changed=len(result.files_changed),
            needs_human=result.needs_human,
            had_error=bool(result.error),
            ci_passed=result.tests_passed,  # auto-test-gate result (None = not run)
            # The role's own stages say whether a PR was ever on the table. Without this
            # the rubric asks a QC run the dev question and holds it for a human when the
            # answer is no — which it always is. `result.profile` is stamped at the top of
            # _handle_agent_result, before this runs; an unwired install has none and
            # keeps the old whole-item assumption.
            expected_pr=role_opens_pr(result.profile, cfg) if result.profile else True,
            # The QC verdict. Until this was passed, a run that executed cases and found
            # failures reached exactly the same gate as one that found none — so the item
            # was tagged handled and the only trace of the defect was a comment.
            tests_failed=sum(
                1 for r in (result.test_results or []) if getattr(r, "outcome", "") == "fail"
            ),
            tests_blocked=sum(
                1 for r in (result.test_results or []) if getattr(r, "outcome", "") == "blocked"
            ),
            spec_conformance=self._spec_conformance(item, result),
        )
        return score_run(
            inp, auto_min=cfg.pr_score_auto_min, review_min=cfg.pr_score_review_min,
            conformance_min=cfg.spec_conformance_min,
        )

    async def _add_reviewers(self, item: WorkItemInfo, result: ExecutionResult) -> None:
        """Put the work item's assignee (and any configured extras) on the PR as reviewers.

        Runs for BOTH draft and normal PRs: a draft is exactly the case where someone has
        to be told to look. Every PR of the run is covered, not just the first — a
        multi-repo item opens one per repo and the reviewer is needed on each. Entirely
        best-effort: the PRs are already open, so a failed reviewer add is logged and
        swallowed rather than turning a good run into a failure.
        """
        cfg = self._config
        await self._post_ownership_hints(item, result)
        await self._post_regression_scope(item, result)
        ids: list[str] = []
        if cfg.pr_add_assignee_as_reviewer and item.assigned_to_id:
            ids.append(item.assigned_to_id)
        ids += [i.strip() for i in (cfg.pr_extra_reviewer_ids or []) if (i or "").strip()]
        if not ids or cfg.dry_run:
            if ids and cfg.dry_run:
                self._log.info("[DRY-RUN] would add PR reviewers", id=item.id, count=len(ids))
            return
        urls = list(dict.fromkeys([u for u in [result.pr_url, *result.pr_urls] if u]))
        for url in urls:
            target = parse_pr_url(url)
            if target is None:
                # The agent reported a PR we can't address (unexpected url shape) — say so
                # rather than silently doing nothing, since the operator opted into this.
                self._log.warning("add reviewers: unrecognised PR url", id=item.id, url=url)
                continue
            repo, pr_id = target
            for reviewer_id in dict.fromkeys(ids):
                ok = await self._c.ado.add_pull_request_reviewer(
                    repo, pr_id, reviewer_id, required=cfg.pr_reviewers_required
                )
                self._log.info(
                    "PR reviewer added" if ok else "PR reviewer add failed",
                    id=item.id, pr=pr_id, reviewer=reviewer_id,
                )

    async def _post_regression_scope(self, item: WorkItemInfo, result: ExecutionResult) -> None:
        """Tell QC which earlier work this change touches, and which of its cases to rerun.

        Read from the autopilot's own run history (files each run changed) and the
        ``Tested By`` links on ADO. Once per item, on the primary PR: the scope belongs to
        the work item, not to one repo. Advisory — never fails the run.
        """
        cfg = self._config
        if not getattr(cfg, "pr_regression_hints", False) or not result.files_changed:
            return
        target = parse_pr_url(result.pr_url or next(iter(result.pr_urls or []), ""))
        if target is None:
            return
        repo, pr_id = target
        try:
            records = await self._c.execution_repo.get_recent(1000)
            history = regression_scope.history_from_records(records)
            found = regression_scope.related(result.files_changed, history, exclude=item.id)
            if not found:
                return
            links = await self._c.ado.get_linked_ids(
                [r.work_item_id for r in found], regression_scope.TESTED_BY) or {}
            case_ids = sorted({c for ids in links.values() for c in ids})
            titles = {}
            if case_ids:
                titles = {w.id: w.title or "" for w in
                          await self._c.ado.get_work_items_by_ids(case_ids[:100])}
            for r in found:
                r.test_cases = [(cid, titles.get(cid, "")) for cid in sorted(
                    links.get(r.work_item_id, set()))]
            if cfg.dry_run:
                self._log.info("[DRY-RUN] would post regression scope", id=item.id, pr=pr_id)
                return
            await self._c.ado.add_pull_request_comment(
                repo, pr_id, regression_scope.render(found))
        except Exception as exc:  # noqa: BLE001 — advisory, the PR is already open
            self._log.warning("regression scope failed", id=item.id, pr=pr_id,
                              error=describe_exc(exc))

    async def _post_ownership_hints(self, item: WorkItemInfo, result: ExecutionResult) -> None:
        """Tell the reviewers who knows the code this PR changes, and which files are hot.

        A comment, not a reviewer add: git knows authors by email and the reviewers API
        wants an ADO identity GUID, so mapping one to the other would sometimes add the
        wrong person — worse than suggesting the right one by name. Said only when it
        matters (a hotspot is touched, or a touched module has a single owner), as a
        closed thread, and never allowed to fail the run.
        """
        cfg = self._config
        if not getattr(cfg, "pr_ownership_hints", False) or not result.files_changed:
            return
        urls = list(dict.fromkeys([u for u in [result.pr_url, *result.pr_urls] if u]))
        for url in urls:
            target = parse_pr_url(url)
            if target is None:
                continue
            repo, pr_id = target
            try:
                path = code_health.repo_path_for(cfg, repo)
                if not path:
                    continue
                report = await asyncio.to_thread(code_health.cached_analyze, path, 180)
                hints = code_health.review_hints(report, result.files_changed, repo)
                if not hints.worth_saying:
                    continue
                if cfg.dry_run:
                    self._log.info("[DRY-RUN] would post ownership hints", id=item.id, pr=pr_id)
                    continue
                await self._c.ado.add_pull_request_comment(
                    repo, pr_id, code_health.render_hints(hints, report.days))
            except Exception as exc:  # noqa: BLE001 — advisory, the PR is already open
                self._log.warning("ownership hints failed", id=item.id, pr=pr_id,
                                  error=describe_exc(exc))

    async def _record_failed_attempt(self, item: WorkItemInfo, result: ExecutionResult) -> int:
        """Register one failed attempt everywhere it needs to land, and return its number.

        ``RetryPolicy`` alone is an in-memory dict that a restart empties and
        ``record_success`` deletes outright, so the attempt count used to vanish exactly
        when it became interesting. This also writes the durable copies: the execution
        row's ``retry_count`` (the History page's "Retries" column), the Prometheus
        counter, and an append-only quality event.
        """
        c = self._c
        c.retry_policy.record_failure(item.id, result.error or "Unknown error")
        state = c.retry_policy.get_state(item.id)
        attempt = state.retry_count if state else 1
        metrics.RETRY_TOTAL.inc()
        await c.execution_repo.mark_retrying(item.id, attempt)
        await c.quality_repo.record(
            work_item_id=item.id, kind=QualityKind.EXECUTION_RETRY, value=attempt,
            actor="autopilot", detail=(result.error or "Unknown error"),
        )
        return attempt

    # ── autonomy gates on a finished run ────────────────────────────────────

    async def _hold(
        self, item: WorkItemInfo, result: ExecutionResult, *, comment: str, detail: str,
        tag: str = "",
    ) -> None:
        """Hold a finished run for a person: the needs-human outcome, one comment, an
        optional board tag, the usual completion notice.

        The run itself is NOT marked failed — its row was already written as what it
        was. ``needs_human`` is set on the result so everything after this (the SDLC
        hand-off, the run's status in metrics) treats it as waiting, not finished.
        """
        c, cfg = self._c, self._config
        result.needs_human = True
        await c.state_repo.set(item.id, PipelineState.NEEDS_HUMAN, detail=detail[:400])
        await self._apply_outcome(item, "needs_human")
        if tag and not cfg.dry_run:
            try:
                await self._provider(item.project).add_tag(item.id, tag)
                item.tags = [*item.tags, tag]
            except Exception as exc:  # noqa: BLE001 — the hold stands without the tag
                self._log.warning("hold tag not added", id=item.id, tag=tag,
                                  error=describe_exc(exc))
        await self._provider(item.project).add_comment(item.id, comment)
        await c.notifier.notify_completed(item, result)

    def _is_plan_run(self, item: WorkItemInfo, result: ExecutionResult) -> bool:
        """Was this run a plan-only one? Its own record when this process dispatched it;
        the tags otherwise, for a PR-less run only — a plan never opens one, so a run that
        did (a batch member, say) was a build whatever its tags say."""
        try:
            return item.id in getattr(self, "_plan_only", set()) or (
                not (result.pr_url or result.pr_urls) and self._plan_mode(item) == "plan"
            )
        except Exception:  # noqa: BLE001 — a tag read must not decide a run's fate
            return False

    async def _plan_hold(self, item: WorkItemInfo, result: ExecutionResult, badge: str) -> bool:
        """After a plan-only run: mark the plan pending and wait for approval.

        Decided from the run's own record when this process dispatched it, and from the
        tags otherwise — an interactive plan session that outlived a restart is still a
        plan, and handing it on as "done" would skip the approval it exists for.
        """
        cfg = self._config
        if not self._is_plan_run(item, result):
            return False
        getattr(self, "_plan_only", set()).discard(item.id)
        approved = cfg.plan_approved_tag or "plan-approved"
        # The control plane posts the plan — the agent is told not to (see
        # AgentResult.plan). An older agent that still posted it itself leaves `plan`
        # empty; then the closing note below points at the comments as before.
        plan = (getattr(result, "plan", "") or "").strip()
        if plan and not cfg.dry_run:
            try:
                await self._provider(item.project).add_comment(
                    item.id,
                    "<div><b>📝 Kế hoạch triển khai</b> (AI Autopilot)</div>"
                    + markdown_lite.render(plan),
                )
            except Exception as exc:  # noqa: BLE001 — the hold still stands, plan in History
                self._log.warning("plan comment not posted", id=item.id,
                                  error=describe_exc(exc))
        await self._hold(
            item, result, tag=(cfg.plan_pending_tag or "").strip(),
            detail="plan posted — waiting for approval",
            comment=badge
            + "<div><b>📝 Kế hoạch triển khai đã được đăng — chờ duyệt.</b><br/>"
            "Xem kế hoạch ở comment phía trên. Đồng ý thì gắn tag "
            f"<code>{html_escape(approved)}</code>"
            " — autopilot sẽ tự triển khai theo đúng kế hoạch đó. Muốn đổi hướng: comment "
            "góp ý rồi gỡ tag hold để lập lại kế hoạch.</div>",
        )
        self._log.info("plan posted — held for approval", id=item.id)
        return True

    async def _pr_files(self, result: ExecutionResult) -> list[str]:
        """The run's changed files, from the result or else from its PR(s).

        Read-only on purpose: ``_fill_changed_files`` writes the list INTO the result,
        which feeds the run score; the risk gate must not change how a headless run is
        scored just by looking.
        """
        if result.files_changed:
            return list(result.files_changed)
        files: list[str] = []
        for url in dict.fromkeys(u for u in [result.pr_url, *(result.pr_urls or [])] if u):
            with contextlib.suppress(Exception):
                files += await self._c.ado.pull_request_changed_files(url)
        return list(dict.fromkeys(files))

    async def _comment_on_prs(self, result: ExecutionResult, html: str) -> None:
        """Say it where the reviewer looks, too. Best-effort per PR."""
        for url in dict.fromkeys(u for u in [result.pr_url, *(result.pr_urls or [])] if u):
            target = parse_pr_url(url)
            if target is None:
                continue
            try:
                await self._c.ado.add_pull_request_comment(target[0], target[1], html)
            except Exception as exc:  # noqa: BLE001
                self._log.warning("risk PR comment failed", pr=target[1], error=describe_exc(exc))

    async def _risk_hold(self, item: WorkItemInfo, result: ExecutionResult, badge: str) -> bool:
        """Hold a run whose changes are expensive to get wrong (see ``ai_autopilot.risk``).

        Only runs that changed something are judged — a plan or a QC pass has no blast
        radius. Any error here lets the run through: the gate is a second look, and
        losing a finished run to it would be worse than missing one.
        """
        cfg = self._config
        changed = result.pr_url or result.pr_urls or result.files_changed
        if not cfg.risk_gate_enabled or not changed:
            return False
        try:
            files = await self._pr_files(result)
            verdict = risk.classify(files, cfg.risk_patterns, cfg.risk_max_files)
        except Exception as exc:  # noqa: BLE001
            self._log.warning("risk gate errored — not holding", id=item.id,
                              error=describe_exc(exc))
            return False
        if not verdict.high:
            return False
        reasons = "".join(f"<li>{html_escape(r)}</li>" for r in verdict.reasons)
        shown = verdict.files[:20]
        file_list = "".join(f"<li><code>{html_escape(f)}</code></li>" for f in shown)
        extra = len(verdict.files) - len(shown)
        more = f"<li>… và {extra} file khác</li>" if extra > 0 else ""
        summary = (
            "<div><b>🧨 Thay đổi rủi ro cao — cần người duyệt trước khi chuyển tiếp</b>"
            f"<ul>{reasons}</ul>"
            + (f"File liên quan:<ul>{file_list}{more}</ul>" if file_list else "")
            + "PR giữ nguyên. Người duyệt xem kỹ các file trên, rồi tự chuyển item sang "
            "bước tiếp theo (hoặc gỡ tag hold để autopilot tiếp tục).</div>"
        )
        await self._hold(item, result, comment=badge + summary,
                         tag=(cfg.risk_gate_tag or "").strip(),
                         detail="risk gate: " + "; ".join(verdict.reasons))
        if not cfg.dry_run:
            await self._comment_on_prs(result, summary)
        self._log.warning("risky change held for a person", id=item.id,
                          reasons=verdict.reasons, files=len(verdict.files))
        return True

    async def _advise_difficulty(self, item: WorkItemInfo, classified: WorkItemInfo) -> None:
        """Before an item's FIRST run, say so when it is likely to be a hard one.

        Advisory by construction: never raises, never blocks the run, and speaks once per
        item — only for an item with no earlier run, so a restart does not repeat it and a
        retry is not nagged. Silent when there is nothing worth saying: an ``unknown``
        verdict (too little history) stays quiet unless the item itself is too thin.
        """
        cfg = self._config
        if not getattr(cfg, "difficulty_advice", False) or cfg.dry_run:
            return
        if item.id in self._difficulty_advised:
            return
        self._difficulty_advised.add(item.id)
        try:
            from ai_autopilot import difficulty

            earlier = await self._c.execution_repo.get_by_work_item(item.id)
            if earlier:
                return
            profiles = difficulty.build_profiles(
                await self._c.execution_repo.get_recent(count=2000)
            )
            est = difficulty.estimate(
                str(classified.category), item.description, item.acceptance_criteria, profiles,
            )
            if not est.worth_saying:
                return
            lines = "".join(f"<li>{html_escape(r)}</li>" for r in est.reasons)
            tips = "".join(f"<li>{html_escape(a)}</li>" for a in est.advice)
            await self._provider(item.project).add_comment(
                item.id,
                "<div><b>🧭 Autopilot dự báo item này có thể khó</b>"
                f"<ul>{lines}</ul>"
                + (f"<b>Nên thử:</b><ul>{tips}</ul>" if tips else "")
                + "<i>Chỉ là gợi ý từ lịch sử chạy — autopilot vẫn tiếp tục chạy item này.</i>"
                "</div>",
            )
        except Exception as exc:  # noqa: BLE001 — advice must never cost a run
            self._log.warning("difficulty advice failed", id=item.id, error=describe_exc(exc))

    async def _budget_hold(self, item: WorkItemInfo, result: ExecutionResult) -> bool:
        """Hold an item that has spent more than ``item_budget_tokens`` across its runs.

        Summed from the execution rows, so it counts every run on this machine's
        database — including the one that just finished, whose row is written before
        this is called. A failed read lets the run through (no cap is better than a lost
        run).
        """
        cfg = self._config
        cap = int(cfg.item_budget_tokens or 0)
        if cap <= 0:
            return False
        try:
            spent = int(await self._c.execution_repo.tokens_for_item(item.id))
        except Exception as exc:  # noqa: BLE001
            self._log.warning("budget check failed — not holding", id=item.id,
                              error=describe_exc(exc))
            return False
        if spent <= cap:
            return False
        await self._hold(
            item, result, detail=f"token budget exceeded: {spent} > {cap}",
            comment=(
                "<div><b>💸 Vượt ngân sách token của item</b><br/>"
                f"Item này đã dùng <b>{spent:,}</b> token qua mọi lần chạy, vượt ngân sách "
                f"<b>{cap:,}</b> (<code>item_budget_tokens</code>). Autopilot dừng lại để "
                "người xem xét thay vì tự chạy lại. Gỡ tag hold để cho chạy thêm một lần, "
                "hoặc nâng ngân sách trong Settings.</div>"
            ),
        )
        self._log.warning("item over token budget — held", id=item.id, spent=spent, cap=cap)
        return True

    async def _count_for_breaker(self, result: ExecutionResult) -> None:
        """Trip the circuit breaker after ``circuit_breaker_failures`` FAILED runs in a row.

        Needs-human results are neutral: they are the work asking a question, not the
        machine being broken. Tripping uses the same ``paused`` flag the Fleet page sets,
        so resuming is the existing button; the count restarts from zero after a trip.
        """
        cfg = self._config
        if result.needs_human:
            return
        if result.success:
            self._consecutive_failures = 0
            return
        self._consecutive_failures = getattr(self, "_consecutive_failures", 0) + 1
        limit = int(getattr(cfg, "circuit_breaker_failures", 0) or 0)
        if limit <= 0 or self._consecutive_failures < limit or getattr(self, "paused", False):
            return
        n, self._consecutive_failures = self._consecutive_failures, 0
        self.paused = True
        self.paused_reason = f"ngắt mạch: {n} run lỗi liên tiếp"
        self._log.error(
            "circuit breaker tripped — machine paused", failures=n,
            last_error=(result.error or "")[:200],
            hint="fix the cause, then resume the machine (Fleet page or local resume)",
        )
        try:
            from ai_autopilot.fleet import announce  # lazy: fleet pulls in the web layer

            await announce(
                self._c, "⛔ Autopilot tạm dừng (ngắt mạch)",
                f"{n} lần chạy lỗi liên tiếp trên máy "
                f"{claims.machine_name(cfg)} — máy đã tự tạm dừng nhận việc mới. "
                f"Lỗi gần nhất: {(result.error or '(không rõ)')[:300]}. "
                "Sửa nguyên nhân rồi bấm Tiếp tục (Resume) để chạy lại.",
                warning=True,
            )
        except Exception as exc:  # noqa: BLE001 — the pause stands without the notice
            self._log.warning("circuit breaker notice failed", error=describe_exc(exc))

    async def _handle_agent_result(self, item: WorkItemInfo, result: ExecutionResult) -> None:
        c, cfg = self._c, self._config
        # Stamp the role before anything reports this run. Every notification and comment
        # below reads the result, and none of them could say whether the run that just
        # finished was a QC pass or the entire pipeline — the one thing a reader of
        # "✅ Completed #9004" wants to know first.
        if not result.profile:
            result.profile = self._live_profiles.get(item.id) or resolve_profile_name(
                item.tags, item.work_item_type, cfg, state=item.state or ""
            )
        self._warn_unowned_branch(item, result)
        await self._count_for_breaker(result)
        # Before every branch below, because each of them is a way OUT of this method and
        # three of them (needs_human, score-gate escalate, failed) would drop the verdict
        # entirely — and a QC run that escalates BECAUSE a case failed is precisely the
        # run whose results someone needs to read.
        await self._report_test_results(item, result)
        if result.needs_human:
            # The cases exist whether or not the run could finish, and this exit is
            # TERMINAL — the item is held, nobody re-runs it, so leaving them unfiled
            # loses them for good. Not done on the retryable failure below: that run
            # comes back and would file the same cases again, and duplicated Test Case
            # items are worse than late ones.
            await self._file_test_cases(item, result)
            c.retry_policy.record_success(item.id)  # escalated — not a retryable failure
            await c.state_repo.set(item.id, PipelineState.NEEDS_HUMAN, detail=result.error or "")
            # Hold the item (tag) + set state so the poller skips it until a human steps in.
            await self._apply_outcome(item, "needs_human")
            await self._provider(item.project).add_comment(
                item.id,
                "<div><b>🙋 ADO Autopilot — Needs human input</b><br/>"
                f"<p>{result.error or result.output}</p></div>",
            )
            self._log.info("escalated to human", id=item.id)
            return

        if result.success:
            c.retry_policy.record_success(item.id)
            score = self._score_run(result, item)
            # "get a score" gate: a verified-weak run is held for a human rather
            # than silently going to review/done. Skipped in report mode (L1, no PR
            # is expected) and when scoring is disabled.
            if (score and score.gate == "escalate" and self._run_autonomy(item.id) != "report"
                    and not self._is_plan_run(item, result)):
                # Terminal too — same reasoning as the needs_human exit above.
                await self._file_test_cases(item, result)
                # Here rather than beside the verdict comment: this is the exit a failing
                # case now takes (see pr_scorer), it is terminal, and filing on a
                # retryable path would put the same Bug on the board once per attempt.
                bugs = await self._file_bugs(item, result)
                await c.state_repo.set(
                    item.id, PipelineState.NEEDS_HUMAN,
                    detail="; ".join(score.reasons)[:400] or f"run score {score.score}/100",
                )
                await self._apply_outcome(item, "needs_human")
                # Say WHICH reason held it. This was hardcoded to "điểm dưới ngưỡng
                # review", which is now sometimes untrue: a QC run that finds a defect is
                # held on its VERDICT while scoring perfectly well, and telling that
                # reader to go look at a score sends them to the wrong number.
                await self._provider(item.project).add_comment(
                    item.id,
                    score_badge_html(score)
                    + (f"<div><b>🐞 {bugs} Bug</b> đã được tạo và gắn vào work item này."
                       "</div>" if bugs else "")
                    + "<div><b>🙋 Held for human</b> — "
                    + (html_escape("; ".join(score.reasons)) if score.reasons
                       else "điểm dưới ngưỡng review")
                    + ".</div>",
                )
                await c.notifier.notify_completed(item, result)
                self._log.info(
                    "run held for a human", id=item.id, score=score.score,
                    why="; ".join(score.reasons) or "below review threshold",
                )
                return
            badge = score_badge_html(score) if score else ""
            if result.pr_url or result.pr_urls:
                await self._add_reviewers(item, result)
                # Traceability first: the link must exist before anyone is told the PR
                # is ready, or the reviewer opens a PR that names no ticket.
                await self._spec_guard.ensure_pr_links(item, result)
            filed = await self._file_test_cases(item, result)
            if filed:
                badge += (
                    f"<div><b>🧪 {filed} test case</b> đã được tạo trên work item này "
                    "(tab <i>Related Work</i> → <i>Tests</i>).</div>"
                )
            drifts = await self._spec_guard.report_drift(item, result, result.deviations)
            if drifts:
                badge += (
                    f"<div><b>⚠️ {drifts} điểm code khác mô tả</b> — xem comment "
                    "SPEC-DRIFT bên dưới, spec cần cập nhật.</div>"
                )
                if cfg.spec_drift_holds_item:
                    await c.state_repo.set(
                        item.id, PipelineState.NEEDS_HUMAN, detail=f"{drifts} spec drift(s)"
                    )
                    await self._apply_outcome(item, "needs_human")
                    await c.notifier.notify_completed(item, result)
                    self._log.info("held for spec update", id=item.id, drifts=drifts)
                    return
            # The autonomy gates, in order of what a person most needs to hear first:
            # a plan waiting for approval, a change too risky to pass on unseen, an item
            # that has spent its budget. Each holds the item and ends handling here.
            if await self._plan_hold(item, result, badge):
                return
            if await self._risk_hold(item, result, badge):
                return
            if await self._budget_hold(item, result):
                return
            if result.pr_url and self._review_first(item.id):
                given = getattr(self, "_run_rung", {}).get(item.id)
                draft = given.draft_pr if given is not None else cfg.pr_is_draft
                await c.state_repo.set(item.id, PipelineState.IN_REVIEW, pr_url=result.pr_url)
                await self._apply_outcome(item, "review")
                await self._provider(item.project).add_comment(
                    item.id,
                    badge
                    + ("<div><b>🔍 PR created (draft)</b>, awaiting human review.<br/>"
                       if draft else
                       "<div><b>🔍 PR created (ready for review)</b>, awaiting human review.<br/>")
                    + f'PR: <a href="{result.pr_url}">{result.pr_url}</a></div>',
                )
                await c.notifier.notify_completed(item, result)
            elif result.pr_url:
                await c.state_repo.set(item.id, PipelineState.DONE, pr_url=result.pr_url)
                await self._apply_outcome(item, "done")
                if badge:
                    await self._provider(item.project).add_comment(item.id, badge)
                await c.notifier.notify_completed(item, result)
            else:
                # report mode: the agent commented a plan, no PR.
                await c.state_repo.set(item.id, PipelineState.DONE)
                await self._apply_outcome(item, "report")
                # The badge was DROPPED here, which made the two branches above the only
                # ones that could tell you anything — so a run that filed test cases but
                # opened no PR (the normal shape of QC) filed them in silence, and the
                # score of a report-mode run was never shown at all. The badge does not
                # belong to the PR; it belongs to the run.
                if badge:
                    await self._provider(item.project).add_comment(item.id, badge)
                await c.notifier.notify_completed(item, result)
            return

        # Over budget: a failure is not retried. A retry is another full run's worth of
        # tokens on an item that has already cost more than anyone agreed to spend.
        if await self._budget_hold(item, result):
            c.retry_policy.record_success(item.id)   # held, not retryable
            return
        count = await self._record_failed_attempt(item, result)
        await c.state_repo.set(item.id, PipelineState.FAILED, detail=result.error or "")
        exhausted = c.retry_policy.is_exhausted(item.id)
        await c.notifier.notify_completed(item, result)
        if exhausted:
            await self._apply_outcome(item, "failed")
            self._log.error("gave up after retries", id=item.id, count=count)
            await self._provider(item.project).add_comment(
                item.id,
                f"<b>⛔ Autopilot gave up after {count} retries.</b> Last error: {result.error}",
            )
        else:
            self._processed.pop(item.id, None)

    async def _process_legacy(self, item: WorkItemInfo, classified: WorkItemInfo) -> None:
        """Legacy hardcoded flow (classify → fixed skill → Python git/PR)."""
        c, cfg = self._c, self._config
        skill = c.router.route(classified)
        if skill is None:
            self._log.warning("no skill found", item=str(item))
            return
        if not c.rbac.is_skill_allowed(skill):
            self._log.warning("rbac denied skill", skill=skill, id=item.id)
            return

        self._log.info("routing to skill", id=item.id, skill=skill)

        if classified.category == TaskCategory.REQUIREMENT and cfg.auto_decompose:
            await c.decomposer.decompose(classified)
            await self._provider(item.project).add_tag(item.id, cfg.processed_tag)
            self._log.info("decomposed into child tasks", id=item.id)
            return

        # L1 (report): triage only — comment the plan, don't change code.
        if cfg.report_only:
            self._log.info("report-only triage", id=item.id, skill=skill)
            await self._provider(item.project).add_comment(
                item.id,
                "<b>🧭 ADO Autopilot — Triage (report mode)</b><br/>"
                f"Would route to <code>{skill}</code> "
                f"(category: {classified.category}).",
            )
            await self._provider(item.project).add_tag(item.id, cfg.processed_tag)
            return

        await c.notifier.notify_started(item, skill)
        await self._apply_outcome(item, "in_progress")
        record_id = await c.execution_repo.start_execution(
            item, skill, trigger_tag=self._matched_tag(item)
        )

        result = await self._execute(item, skill)

        await c.execution_repo.complete_execution(record_id, result)
        if result.cost_tokens:
            await c.cost_tracker.track(record_id, result.cost_tokens)
            metrics.record_cost(result.cost_tokens)

        await self._handle_result(item, skill, result, classified)
        await c.plugins.run_post_processors(item, result)

        status = "SUCCESS" if result.success else "FAILED"
        metrics.record_task(status.lower(), str(classified.category), skill)
        metrics.record_duration(str(classified.category), result.duration_seconds)
        self._log.info(
            "finished",
            id=item.id,
            status=status,
            duration=round(result.duration_seconds, 1),
            skill=skill,
        )

    async def _execute(self, item: WorkItemInfo, skill: str) -> ExecutionResult:
        cfg = self._config
        if cfg.dry_run:
            self._log.info("[DRY-RUN] would execute", skill=skill, id=item.id)
            result = ExecutionResult.ok(item.id, skill, "[DRY-RUN] Skipped execution")
            result.duration_seconds = 0.1
            return result
        return await self._c.executor.execute(item, skill, draft_pr=cfg.pr_is_draft)

    async def _handle_result(
        self, item: WorkItemInfo, skill: str, result: ExecutionResult, classified: WorkItemInfo
    ) -> None:
        c, cfg = self._c, self._config
        if result.success:
            c.retry_policy.record_success(item.id)
            if result.pr_url or result.pr_urls:
                await self._add_reviewers(item, result)
            if cfg.pr_is_draft and result.pr_url:
                await self._apply_outcome(item, "review")
                await self._provider(item.project).add_comment(
                    item.id,
                    f'<b>🔍 PR created (draft)</b>, awaiting human review.<br/>'
                    f'PR: <a href="{result.pr_url}">{result.pr_url}</a>',
                )
                await c.notifier.notify_completed(item, result)
            else:
                await self._apply_outcome(item, "done" if result.pr_url else "report")
                await c.notifier.notify_completed(item, result)
        else:
            count = await self._record_failed_attempt(item, result)
            exhausted = c.retry_policy.is_exhausted(item.id)
            await c.notifier.notify_completed(item, result)
            if exhausted:
                await self._apply_outcome(item, "failed")
                self._log.error("gave up after retries", id=item.id, count=count)
                await self._provider(item.project).add_comment(
                    item.id,
                    f"<b>⛔ Autopilot gave up after {count} retries.</b> "
                    f"Last error: {result.error}",
                )
            else:
                self._processed.pop(item.id, None)

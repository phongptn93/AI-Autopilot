"""Per-task git scratch space: acquiring, reusing and releasing the worktree an agent works in.

Moved out of ``claude_executor`` verbatim; ``ClaudeExecutor`` inherits it, so every
``self._x`` call site is unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ai_autopilot.logging_config import describe_exc, get_logger
from ai_autopilot.proc import spawn_kwargs, terminate_tree
from ai_autopilot.workspace import discover_repos

_log = get_logger("execution.claude_executor")


if TYPE_CHECKING:
    from ai_autopilot.config import Settings


# Upper bound on one git command. Generous — a first fetch of a large repo is slow —
# but finite: a stalled network or a credential prompt otherwise holds the repo lock
# and a concurrency slot forever, and the whole pipeline queues behind it.
_GIT_TIMEOUT_SECONDS = 900.0


# git must fail rather than ask: there is no one at a terminal to answer.
_GIT_ENV_OVERRIDES = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}


class GitError(RuntimeError):
    """Raised when a git command exits non-zero."""


@dataclass
class _Workspace:
    """An isolated checkout (git worktree or in-place branch) for one execution."""

    repo: str  # the main repository
    path: str  # directory git operates in (the repo / worktree checkout)
    branch: str
    base_branch: str
    is_worktree: bool
    claude_cwd: str = ""  # dir Claude runs in (workspace root); "" → same as path
    keep: bool = False  # cached revise worktree: survive release, reused next round
    resume_from: str = ""  # conversation to continue (interactive session's transcript)


async def _force_rmtree(path: Path, attempts: int = 4) -> bool:
    """Delete a directory tree that resists deletion. Returns True if it's gone.

    Windows needs this: git's object/pack files are marked read-only (so plain
    deletion raises ``Permission denied``), and a process that just exited — the
    Claude CLI, an editor, an AV scanner — can keep handles open for a short
    while. So we retry a few times, clearing the read-only bit across the tree
    between attempts and backing off to let stale handles close. Never raises;
    the caller only cares that scratch dirs don't accumulate.
    """
    for attempt in range(attempts):
        if not path.exists():
            return True
        # Off the event loop: a worktree with node_modules or git packs takes seconds
        # to delete, and the dashboard, Teams bot and poller share this loop.
        try:
            await asyncio.to_thread(shutil.rmtree, path)
            return True
        except OSError:
            # Clear read-only bits (the usual cause) before the next attempt.
            await asyncio.to_thread(_clear_readonly, path)
            await asyncio.sleep(0.4 * (attempt + 1))  # let stale handles close
    if path.exists():
        _log.warning("could not fully delete scratch dir — leaving it behind", path=str(path))
        return False
    return True


def _clear_readonly(path: Path) -> None:
    for root, dirs, files in os.walk(path):
        for name in (*dirs, *files):
            with contextlib.suppress(OSError):
                os.chmod(os.path.join(root, name), stat.S_IWRITE)
    with contextlib.suppress(OSError):
        os.chmod(path, stat.S_IWRITE)


class _TaskReentrantLock:
    """An ``asyncio.Lock`` the task already holding it may take again.

    Other tasks still wait, exactly as before — this only removes self-deadlock, where
    one task nests two sections guarded by the same repo lock. Same surface as
    ``asyncio.Lock`` (``async with``, ``acquire``/``release``, ``locked``), so no call
    site changes. Note it is per TASK: a child task spawned while the lock is held is a
    different owner and waits, as it should.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task | None = None
        self._depth = 0

    async def acquire(self) -> bool:
        me = asyncio.current_task()
        if me is not None and self._owner is me:
            self._depth += 1
            return True
        await self._lock.acquire()
        self._owner, self._depth = me, 1
        return True

    def release(self) -> None:
        if self._depth <= 0:
            raise RuntimeError("release of an unheld lock")
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()

    async def __aenter__(self) -> _TaskReentrantLock:
        await self.acquire()
        return self

    async def __aexit__(self, *exc) -> None:
        self.release()


class ScratchMixin:
    # Provided by ClaudeExecutor. Declared so the type checker knows what this mixin
    # may use from ``self``; nothing is added at runtime.
    if TYPE_CHECKING:
        _ORPHAN_AGE_LIMIT_SECONDS: Any

        _log: Any

        async def _acquire_revise_worktree(self, repo: str, branch: str, base_branch: str, item_id: int, base_dir: str, from_ref: str) -> _Workspace:  # noqa: E501
            ...

        @property
        def _config(self) -> Settings:
            ...

        async def _evict_revise_worktree(self, repo: str, branch: str, item_id: int, base_dir: str) -> None:  # noqa: E501
            ...

        def _repo_lock(self, repo_path: str) -> _TaskReentrantLock:
            ...

        async def _resolve_base_ref(self, repo: str, base_branch: str) -> str | None:
            ...

        def _reusable_session_scratch(self, scratch: str, item_id: int, repos: list[str]) -> bool:
            ...

        def _scratch_base(self) -> str:
            ...

        def _transcript_session_id(self, cwd: str) -> str | None:
            ...

        async def _worktree_holding_branch(self, repo: str, branch: str, exclude: str | None=None) -> str | None:  # noqa: E501
            ...

    async def _acquire_agent_scratch(
        self, item_id: int, repos: list[str], *, stable: bool = False
    ) -> str | None:
        """Build an isolated scratch workspace for one AI-native task.

        ``<base>/agent-<id>-<uuid>`` holds a *copy* of the shared ``.claude`` plus a
        ``git worktree`` of each allowed repo, so Claude (cwd = scratch) edits and
        commits in the worktrees — never touching the user's main checkout — and
        concurrent tasks never collide. Returns the scratch path, or ``None`` to
        fall back to running in the shared workspace (disabled / no repos / error).
        """
        workspace = self._config.workspace_directory
        if not (workspace and self._config.use_worktrees and repos):
            return None
        base_dir = self._scratch_base()
        Path(base_dir).mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 - fast local mkdir
        if stable:  # interactive: deterministic path (reused across restarts)
            scratch = str(Path(base_dir) / f"agent-{item_id}")
            # A scratch this item's own session left behind is not leftover junk — it
            # holds that session's worktree AND (via cwd) its conversation. Re-entering
            # the item (a human comment, an @mention) must land there, or the follow-up
            # starts from zero. Anything else is cleaned as before.
            if self._reusable_session_scratch(scratch, item_id, repos):
                self._log.info("reusing interactive scratch", id=item_id, path=scratch)
                return scratch
            await self.release_scratch(scratch)
        else:  # headless: unique path
            scratch = str(Path(base_dir) / f"agent-{item_id}-{uuid.uuid4().hex[:8]}")
        base_branch = self._config.base_branch
        try:
            Path(scratch).mkdir(parents=True, exist_ok=False)  # noqa: ASYNC240
            # Copy (not link) the shared config so teardown can never delete the
            # real .claude. Exclude its own .git to keep the copy small.
            #
            # And exclude `rules`: the scratch lives UNDER the workspace, so Claude
            # Code already discovers the workspace's rules by walking up from cwd.
            # Copying them in meant every rule file was loaded twice, once from the
            # workspace and once from the scratch's own copy, which on a workspace
            # with two dozen of them filled the context before any code was read and
            # left sessions thrashing on autocompact.
            src_claude = Path(workspace) / ".claude"
            if src_claude.is_dir():
                await asyncio.to_thread(
                    shutil.copytree, src_claude, Path(scratch) / ".claude",
                    ignore=shutil.ignore_patterns(".git", "rules"),
                )
            worktreed: list[str] = []
            for repo in repos:
                src_repo = str(Path(workspace) / repo)
                worktree = str(Path(scratch) / repo)
                # Serialise per-repo so a concurrent task on the same repo doesn't
                # collide on .git locks during fetch / worktree add.
                async with self._repo_lock(src_repo):
                    # --no-recurse-submodules: some repos vendor a private/relative
                    # submodule (e.g. .claude) that isn't reachable from this machine;
                    # recursing turns a fine fetch into a scary code=1 "Could not
                    # access submodule" error. We only need the repo's own refs.
                    await self._git(
                        ["fetch", "--no-recurse-submodules", "origin"], src_repo, check=False
                    )
                    # Repos may use different base branches. An explicit per-repo
                    # override is taken first — guessing from `origin/HEAD` is right
                    # until the day a split BE/FE makes it quietly wrong — and only
                    # then do the fallbacks apply. Skip the repo rather than abort the
                    # whole scratch when nothing usable exists.
                    repo_base = self._config.branch_for_repo(repo) or base_branch
                    base_ref = await self._resolve_base_ref(src_repo, repo_base)
                    if base_ref is None:
                        self._log.warning(
                            "scratch: skipping repo — no usable base branch",
                            id=item_id, repo=repo, base=repo_base,
                        )
                        continue
                    await self._git(["worktree", "add", "--detach", worktree, base_ref], src_repo)
                    worktreed.append(repo)
            if not worktreed:  # nothing isolated → fall back to the shared workspace
                self._log.warning("scratch: no repos worktreed — using shared workspace",
                                  id=item_id)
                await self.release_scratch(scratch)
                return None
            self._log.info("created agent scratch", id=item_id, path=scratch, repos=worktreed)
            return scratch
        except Exception as exc:  # noqa: BLE001 — never block the run on isolation failure
            self._log.warning(
                "agent scratch failed — falling back to shared workspace",
                id=item_id, error=describe_exc(exc),
            )
            await self.release_scratch(scratch)
            return None

    async def release_scratch(self, run_dir: str | None) -> None:
        """Tear down a scratch workspace (worktrees + dir). Best-effort, never raises.

        No-op when ``run_dir`` is the shared workspace or missing. Worktree source
        repos are derived from the scratch's subfolders (``<workspace>/<name>``).
        """
        workspace = self._config.workspace_directory
        # is_dir, not exists: a path that is a FILE passes exists() and then raises
        # NotADirectoryError on iterdir() — out of a method whose contract is "never
        # raises", into a sweep that retried it forever.
        if not run_dir or run_dir == workspace or not Path(run_dir).is_dir():
            return
        for sub in Path(run_dir).iterdir():
            if sub.is_dir() and not sub.name.startswith("."):
                src_repo = str(Path(workspace) / sub.name)
                # The scratch outlives its source repo when the workspace moves or a
                # repo folder is renamed. Nothing to unregister then — just delete the
                # leftover worktree directory.
                if not Path(src_repo).is_dir():  # noqa: ASYNC240 - local stat
                    await _force_rmtree(sub)
                    continue
                async with self._repo_lock(src_repo):  # don't race a concurrent worktree add
                    await self._git(
                        ["worktree", "remove", "--force", str(sub)], src_repo, check=False
                    )
                    # On Windows `worktree remove` often fails with "Permission
                    # denied": git's own object/pack files are read-only, and a
                    # just-exited child (Claude CLI, editor, AV scanner) can still
                    # hold handles for a moment. Delete the tree ourselves — clearing
                    # the read-only bit and retrying — then let `prune` drop git's
                    # now-dangling registration, so scratch dirs never pile up.
                    if sub.exists():
                        await _force_rmtree(sub)
                    await self._git(["worktree", "prune"], src_repo, check=False)
        await _force_rmtree(Path(run_dir))

    async def _acquire_workspace(
        self, repo: str, branch: str, base_branch: str, item_id: int,
        existing_branch: bool = False, scratch: str = "",
    ) -> _Workspace:
        """Create an isolated checkout for one execution.

        With ``use_worktrees`` (default) each execution gets its own ``git
        worktree`` so concurrent items never collide on a shared checkout. When
        disabled, falls back to an in-place ``checkout`` in the repo.

        ``existing_branch=True`` checks out an already-pushed branch (used to
        revise an open PR) instead of branching from ``base_branch``.

        ``scratch`` reuses an interactive session's worktree (see ``rework_scratch``)
        — same cwd, so the run resumes that session's conversation.
        """
        if scratch:
            reused = await self._reuse_interactive_scratch(repo, branch, item_id, scratch)
            if reused is not None:
                return reused
        if existing_branch:
            await self._git(["fetch", "origin", branch], repo, check=False)
        from_ref = f"origin/{branch}" if existing_branch else f"origin/{base_branch}"

        # Workspace mode: Claude runs from the workspace root (so it sees the
        # shared .claude skills/rules/MCP) and edits the repo subfolder in place.
        # Worktrees aren't usable here — they live outside the workspace tree, so
        # Claude (cwd=workspace) couldn't reach them as a subfolder.
        if self._config.workspace_directory:
            self._log.info(
                "creating branch in-place (workspace mode)",
                id=item_id,
                branch=branch,
                repo=repo,
                workspace=self._config.workspace_directory,
            )
            await self._git(["fetch", "origin", base_branch], repo, check=False)
            # `reset --hard` + `clean -fd` wipe the shared checkout — irrecoverably
            # discarding any uncommitted or untracked files a human may have left in
            # this repo. Surface exactly what is being destroyed instead of doing it
            # silently, so a lost edit is at least diagnosable from the log.
            dirty = (await self._git(["status", "--porcelain"], repo, check=False)).strip()
            if dirty:
                self._log.warning(
                    "workspace mode: discarding uncommitted changes in shared checkout",
                    id=item_id, repo=repo,
                    files=[ln[3:].strip() for ln in dirty.splitlines()][:50],
                    count=len(dirty.splitlines()),
                )
            await self._git(["reset", "--hard"], repo, check=False)
            await self._git(["clean", "-fd"], repo, check=False)
            # A leftover scratch worktree may still hold this branch — `checkout -B`
            # would then fail outright ("already used by worktree at …").
            await self._free_branch_for_checkout(repo, branch, item_id)
            await self._git(["checkout", "-B", branch, from_ref], repo)
            return _Workspace(
                repo, repo, branch, base_branch,
                is_worktree=False, claude_cwd=self._config.workspace_directory,
            )

        if self._config.use_worktrees:
            base_dir = self._config.worktrees_dir or str(
                Path(tempfile.gettempdir()) / "ai-autopilot-worktrees"
            )
            Path(base_dir).mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 - fast local mkdir
            if existing_branch and self._config.revise_worktree_reuse:
                return await self._acquire_revise_worktree(
                    repo, branch, base_branch, item_id, base_dir, from_ref
                )
            # A cached revise worktree may still hold this branch checked out — a fresh
            # `worktree add -B` would then fail ("already checked out"). Evict it first.
            await self._evict_revise_worktree(repo, branch, item_id, base_dir)
            # …and so may a scratch worktree from an unfinished run on this item.
            await self._free_branch_for_checkout(repo, branch, item_id)
            # Name the worktree dir by a short GUID (not the branch) to keep the
            # path short — long branch names otherwise blow past Windows MAX_PATH.
            # The real branch is still created via ``-B branch`` below.
            path = str(Path(base_dir) / f"{item_id}-{uuid.uuid4().hex[:8]}")
            self._log.info("creating worktree", id=item_id, branch=branch, path=path)
            await self._git(["worktree", "add", "-B", branch, path, from_ref], repo)
            return _Workspace(repo, path, branch, base_branch, is_worktree=True)

        self._log.info("creating branch in-place", id=item_id, branch=branch, repo=repo)
        await self._free_branch_for_checkout(repo, branch, item_id)
        await self._git(["checkout", "-B", branch, from_ref], repo)
        return _Workspace(repo, repo, branch, base_branch, is_worktree=False)

    async def _reuse_interactive_scratch(
        self, repo: str, branch: str, item_id: int, scratch: str
    ) -> _Workspace | None:
        """Check the PR branch out inside the interactive session's own worktree.

        Best-effort: any failure returns ``None`` so the caller falls back to a normal
        (fresh) checkout — a rework must never be blocked by an optimisation. The
        worktree is reset to ``origin/<branch>`` rather than merged into: everything
        the session did is already pushed (the PR exists), so the remote is the truth,
        and leftovers from a half-finished turn would otherwise ride along into the
        next commit. ``keep=True`` leaves the scratch standing for the next round —
        the PR-close sweep is what releases it.
        """
        worktree = str(Path(scratch) / Path(repo).name)
        try:
            await self._git(["fetch", "origin", branch], repo, check=False)
            # This worktree very likely holds the branch already (the session left it
            # checked out) — that is not a stale claim, so exclude it from eviction.
            await self._free_branch_for_checkout(repo, branch, item_id, exclude=worktree)
            await self._git(["reset", "--hard"], worktree, check=False)
            await self._git(["clean", "-fd"], worktree, check=False)
            await self._git(["checkout", "-B", branch, f"origin/{branch}"], worktree)
        except Exception as exc:  # noqa: BLE001 — fall back to a fresh checkout
            self._log.warning(
                "could not reuse interactive scratch — fresh checkout",
                id=item_id, scratch=scratch, error=describe_exc(exc),
            )
            return None
        resume = self._transcript_session_id(scratch) or ""
        self._log.info(
            "reusing interactive scratch for rework",
            id=item_id, branch=branch, path=worktree, resuming=bool(resume),
        )
        return _Workspace(
            repo, worktree, branch, base_branch=self._config.base_branch,
            is_worktree=True, claude_cwd=scratch, keep=True, resume_from=resume,
        )

    async def _free_branch_for_checkout(
        self, repo: str, branch: str, item_id: int, exclude: str | None = None
    ) -> None:
        """Clear a *stale* worktree claim on ``branch`` so the branch can be checked out.

        A scratch worktree that outlived its run — an interactive session that never
        finalised, a crashed or killed task — keeps its branch checked out forever,
        and every later run on that item then dies on git's "already used by worktree"
        instead of doing any work.

        Only worktrees the autopilot owns (under ``_scratch_base``) and holding
        nothing uncommitted are evicted. A human's worktree, or one with live work in
        it, is left alone and reported with a message that says what to do — losing
        someone's edits to unblock a robot is the worse failure.
        """
        held = await self._worktree_holding_branch(repo, branch, exclude)
        if held is None:
            return
        scratch_base, held_path = Path(self._scratch_base()), Path(held)
        if scratch_base != held_path and scratch_base not in held_path.parents:
            raise GitError(
                f"branch {branch!r} is checked out in a worktree AI-Autopilot does not "
                f"own: {held}. Finish or drop it (`git worktree remove {held}`), then retry."
            )
        dirty = (await self._git(["status", "--porcelain"], held, check=False)).strip()
        if dirty:
            raise GitError(
                f"branch {branch!r} is checked out in scratch worktree {held}, which has "
                f"{len(dirty.splitlines())} uncommitted change(s). Commit or discard them "
                f"(`git worktree remove --force {held}` drops them), then retry."
            )
        self._log.warning(
            "evicting stale worktree that held the branch",
            id=item_id, branch=branch, path=held, repo=repo,
        )
        async with self._repo_lock(repo):
            await self._git(["worktree", "remove", "--force", held], repo, check=False)
            if held_path.exists():
                await _force_rmtree(held_path)
            await self._git(["worktree", "prune"], repo, check=False)

    async def prune_orphans(self) -> None:
        """Best-effort cleanup of scratch dirs + worktree registrations left by a crash.

        Called once on poller startup. Only removes a scratch we are confident is
        NOT a live interactive session — it already wrote its result, or it is very
        old — then prunes each repo's worktree registrations.
        """
        workspace = self._config.workspace_directory
        if not (workspace and self._config.use_worktrees):
            return
        base = Path(self._scratch_base())
        now = time.time()
        if base.is_dir():
            for sub in base.iterdir():
                if not sub.name.startswith("agent-"):
                    continue
                runs = sub / ".autopilot" / "runs"
                finished = runs.is_dir() and any(runs.glob("*.json"))
                # A scratch kept alive for review (console still open, PR still open)
                # is NOT an orphan — its worktree is where the rework happens.
                if runs.is_dir() and any(runs.glob("*.session.json")):
                    self._log.debug("prune_orphans: keeping open session scratch", path=str(sub))
                    continue
                try:
                    old = (now - sub.stat().st_mtime) > self._ORPHAN_AGE_LIMIT_SECONDS
                except OSError:
                    old = False
                if finished or old:
                    await self.release_scratch(str(sub))  # remove worktrees + dir safely
                else:
                    self._log.debug("prune_orphans: keeping live/recent scratch", path=str(sub))
        for repo in discover_repos(workspace):
            src_repo = str(Path(workspace) / repo)
            async with self._repo_lock(src_repo):
                await self._git(["worktree", "prune"], src_repo, check=False)

    async def prepare_stage_branch(self, scratch: str, repos: list[str], branch: str) -> None:
        """Create/reset the item's single feature branch in each worktree.

        ``_acquire_agent_scratch`` adds worktrees ``--detach`` at their base ref; the
        SDLC loop needs ONE stable branch to accumulate every stage's commits and to
        push from the ``pr`` stage. Best-effort per repo (a repo that can't branch is
        skipped, not fatal). A stale worktree still holding the branch is evicted
        first: otherwise this checkout silently fails and every stage commits onto a
        detached HEAD, so the ``pr`` stage finds nothing to push."""
        workspace = self._config.workspace_directory
        for repo in repos:
            worktree = Path(scratch) / repo
            if not worktree.is_dir():
                continue
            if workspace:
                try:
                    await self._free_branch_for_checkout(
                        str(Path(workspace) / repo), branch, 0, exclude=str(worktree)
                    )
                except GitError as exc:  # someone else's / dirty worktree — log, try anyway
                    self._log.warning("stage branch blocked by a worktree", error=describe_exc(exc))
            await self._git(["checkout", "-B", branch], str(worktree), check=False)
            current = (
                await self._git(["branch", "--show-current"], str(worktree), check=False)
            ).strip()
            if current != branch:
                self._log.error(
                    "stage branch not checked out — commits would be lost on a detached HEAD",
                    repo=repo, branch=branch, current=current or "(detached)",
                )

    async def _git(
        self,
        args: str | list[str],
        work_dir: str,
        check: bool = True,
        timeout_seconds: float = _GIT_TIMEOUT_SECONDS,
    ) -> str:
        argv = args.split() if isinstance(args, str) else args
        # A cwd that is not a directory makes the SPAWN fail, not git — on Windows with
        # `NotADirectoryError: [WinError 267] The directory name is invalid`, which is an
        # OSError no caller expects from a "git command". `check=False` callers documented
        # themselves as best-effort and got an exception anyway; one of them
        # (release_scratch, via the PR-close sweep) then retried the same dead path every
        # 20 seconds for hours, writing a warning each time until the log was nothing else.
        if not Path(work_dir or "").is_dir():  # noqa: ASYNC240 - one local stat, before a spawn
            self._log.warning("git skipped — working directory is gone", dir=work_dir, args=argv)
            if check:
                raise GitError(f"git {' '.join(argv)} skipped: {work_dir} is not a directory")
            return ""
        proc = await asyncio.create_subprocess_exec(
            "git",
            *argv,
            cwd=work_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, **_GIT_ENV_OVERRIDES},
            **spawn_kwargs(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_seconds
            )
        except TimeoutError:
            await terminate_tree(proc)
            self._log.warning("git timed out", args=argv, timeout=timeout_seconds)
            if check:
                raise GitError(
                    f"git {' '.join(argv)} timed out after {timeout_seconds:.0f}s"
                ) from None
            return ""
        out = stdout.decode(errors="replace")
        if proc.returncode != 0:
            err = stderr.decode(errors="replace") or out
            self._log.warning("git failed", code=proc.returncode, args=argv, error=err.strip())
            if check:
                raise GitError(f"git {' '.join(argv)} failed: {err.strip()}")
        return out

"""Prompt and brief construction for the agent: what the model is told for one item or a batch.

Moved out of ``claude_executor`` verbatim; ``ClaudeExecutor`` inherits it, so every
``self._x`` call site is unchanged.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from ai_autopilot import lessons
from ai_autopilot.config import (
    AGENT_CONDUCT_INSTRUCTION,
    BOT_COMMENT_INSTRUCTION,
    EVIDENCE_BOUNDARY_INSTRUCTION,
)
from ai_autopilot.execution.result_contract import batch_key
from ai_autopilot.models import WorkItemInfo
from ai_autopilot.workspace import parse_repo_descriptions


def _repo_name(repo: str, workspace: str) -> str:
    """Repo directory name relative to the workspace (e.g. 'Backend-Fresh')."""
    try:
        return Path(repo).relative_to(Path(workspace)).as_posix()
    except ValueError:
        return Path(repo).name


if TYPE_CHECKING:
    from ai_autopilot.config import Settings


class BriefMixin:
    # Provided by ClaudeExecutor (a property there). Declared so the type checker
    # knows what this mixin may read from ``self``; it adds nothing at runtime.
    if TYPE_CHECKING:

        @property
        def _config(self) -> Settings: ...

    def _build_brief(
        self, item: WorkItemInfo, repos: list[str], *, autonomy: str, draft_pr: bool,
        stages: list | None = None, opens_pr: bool = True, brief_note: str = "",
    ) -> str:
        """High-level brief: let Claude reason, pick repo(s) + skill(s), implement,
        open the PR(s), and report back via the structured result file.

        ``stages`` scopes the run to one role's steps. The closed-loop SDLC engine is
        headless-only and takes precedence over interactive mode, so turning it on to
        get per-role runs costs the Remote-Control session a human steers — the
        opposite trade for a team that works BY steering. Naming the stages in the
        brief keeps the session AND runs only that role's work: the person watching
        is the gate, so the engine's automatic one is not what they are missing.
        """
        result_rel = f".autopilot/runs/{item.id}.json"
        descs = parse_repo_descriptions(self._config.repo_descriptions)
        # A repo that cuts from its own branch says so ON ITS OWN LINE. One base
        # branch for the whole workspace is true right up until a split BE/FE makes it
        # false, and then the agent branches the front end off a ref that exists only
        # in the API repo. Silent when nothing is overridden — which is the default.
        shared_base = self._config.base_branch
        if repos:
            rows = []
            for r in repos:
                note = f" — {descs[r.lower()]}" if r.lower() in descs else ""
                own = self._config.branch_for_repo(r)
                if own and own != shared_base:
                    note += f" [base branch: `{own}` — NOT `{shared_base}`]"
                rows.append(f"- ./{r}{note}")
            repo_list = "\n".join(rows)
        else:
            repo_list = "(none discovered)"

        # Ownership of a PR is decided by the branch PREFIX and nothing else. The brief
        # never said so, so a session named the branch the way a person would —
        # "8107-select-search-stale-request-race" — and the autopilot then disowned its
        # own work: state_sync walks past the merged PR without advancing the item, and
        # the feedback loop ignores /commands on it. 23 of the last 60 runs did this.
        prefixes = [
            str(x).strip() for x in (self._config.bot_branch_prefixes or []) if str(x).strip()
        ]
        branch_rule: list[str] = []
        if prefixes:
            branch_rule = [
                "- The branch name MUST start with one of: "
                + ", ".join(f"`{x}`" for x in prefixes)
                + f". Name it `{prefixes[0]}{item.id}-<short-slug>`. This is not a "
                "convention: the control plane decides a PR is its own by this prefix "
                "and nothing else, so a branch outside it means the merged PR will NOT "
                "advance the work item and /commands on that PR are ignored.",
            ]

        if autonomy == "report":
            action = (
                "Do NOT change code or open a PR. Analyse the item and post a short plan as a "
                "comment on the work item describing what you WOULD do."
            )
        elif autonomy == "unattended":
            action = "Implement it, then open a normal (non-draft) PR for each repo you change."
        elif draft_pr:  # assisted
            action = "Implement it, then open a DRAFT PR for each repo you change (human review)."
        else:
            # Assisted with a ready-for-review PR: the trust ladder's rung 2. A person still
            # merges it — only the draft step is skipped, because this scope has earned it.
            # Saying "DRAFT" regardless (as this branch used to) made the flag a no-op.
            action = (
                "Implement it, then open a normal (ready-for-review, NOT draft) PR for each "
                "repo you change — a human reviews and merges it."
            )

        # Autonomy directive — the single biggest cause of a stalled rework is the
        # agent stopping to ask the human a clarifying question instead of deciding.
        # Tell it explicitly to proceed. Report mode stays advisory (no code), so it
        # only needs the "don't ask, state assumptions" half.
        if autonomy == "report":
            ambiguity = (
                "- Work autonomously — do NOT ask the human clarifying questions. If something is "
                "ambiguous, state your assumption in the plan and proceed with the most reasonable "
                "interpretation."
            )
        else:
            ambiguity = (
                "- Work autonomously and DECISIVELY. "
                "Do NOT ask the human clarifying questions, and "
                "do NOT wait for confirmation before acting — you will not get an answer. When "
                "something is ambiguous, choose the most reasonable interpretation from the work "
                "item, its acceptance criteria, the latest human comment, and the existing "
                "code/conventions, note the assumption briefly in the commit/PR, and keep going.\n"
                "- Report needs_human ONLY for a genuine HARD blocker you cannot resolve yourself: "
                "missing credentials or repo access, an irreversible destructive action that "
                "needs sign-off, or a DEPENDENCY THAT HAS NOT LANDED YET (the API / table / "
                "component this item builds on does not exist in the repo, because the work item "
                "that delivers it has not run). In that last case say WHICH work item you are "
                "waiting on. Ambiguity, naming/style choices, and minor gaps are NOT blockers — "
                "decide and move on.\n"
                "- Being blocked is a RESULT, not a reason to stop silently: write the result "
                "file with needs_human=true and the reason. Ending the run without that file "
                "throws away everything you found out."
            )

        # Enforce the skill allowlist in the AI-native path too (the legacy router
        # path checks RbacPolicy.is_skill_allowed, but here the agent picks skills
        # itself, so the only place to constrain it is the brief).
        if self._config.allowed_skills:
            skill_rule = (
                "- You may ONLY use these skills — a hard allowlist; do NOT run any other "
                "skill under any circumstance: " + ", ".join(self._config.allowed_skills)
            )
        else:
            skill_rule = (
                "- Choose and run the most appropriate skill(s) in this workspace — "
                "do not assume one."
            )

        lines = [
            "You are an autonomous engineer working in this workspace. Handle the Azure DevOps "
            "work item below end-to-end.",
            "",
            f"# Work item #{item.id}: {item.title}",
            f"Type: {item.work_item_type} | Category: {item.category}",
        ]
        if item.description:
            lines.append(f"\n## Description\n{item.description}")
        if item.acceptance_criteria:
            lines.append(f"\n## Acceptance criteria\n{item.acceptance_criteria}")
        if brief_note:
            # A run-specific instruction from the control plane (plan-only mode, or "an
            # approved plan exists — follow it"). Placed above the human's latest comment
            # so that comment still reads as the final word.
            lines.append(f"\n{brief_note.strip()}")
        if item.pending_comment:
            lines.append(
                "\n## ⚠️ Latest human guidance (highest priority — respond to THIS)\n"
                "A human left this comment as the most recent direction. Treat it as the "
                "top-priority instruction and let it override earlier assumptions where "
                f"they conflict:\n\n{item.pending_comment}"
            )
        if self._config.learning_loop_enabled:
            # Name the skill, do not paste the lessons. The repos in scope are known
            # here, so the autopilot makes the selection on a FACT — which repo this
            # work item touches — and the model is told which skill to open rather than
            # left to notice a description. Costs one line per repo instead of N
            # lessons, and the bodies cost nothing on a run that never opens them.
            pointer = lessons.lessons_pointer(self._config.workspace_directory, repos)
            if pointer:
                lines.append(pointer)
            # The escape hatch, off by default: paste the lines themselves as well, for
            # when you need them in front of the model whatever it decides to read.
            if self._config.lessons_max_injected:
                past = lessons.lessons_brief(
                    self._config.workspace_directory, repos,
                    limit=self._config.lessons_max_injected,
                )
                if past:
                    lines.append(past)
        if stages:
            steps = "\n".join(
                f"{i}. **{st.name}**" + (f" ({st.role})" if st.role else "") + f" - {st.goal}"
                for i, st in enumerate(stages, 1)
            )
            names = ", ".join(st.name for st in stages)
            lines.append(
                "\n## Scope of THIS run - one role's steps\n"
                "The relay hands this item from role to role, and right now it is at "
                f"yours. Do exactly these steps, in order:\n\n{steps}\n\n"
                f"Do NOT run ahead into work outside [{names}] - a later role owns that "
                "and will pick the item up from its own board. If a step is already "
                "done, say so and move to the next rather than redoing it."
            )

        # Where test cases go. Left to the agent, each run picked a new place — which is
        # the same as having none, because the next person cannot find the last one.
        qc_rules: list[str] = []
        if any(getattr(st, "name", "") == "test" for st in (stages or [])):
            path = (self._config.qc_test_case_path or "").strip()
            if path:
                where = path.replace("{id}", str(item.id))
                qc_rules.append(
                    f"- Write the test cases you produce to `{where}/` **relative to the "
                    "WORKSPACE ROOT, NOT inside a repo folder** — like the result file below, "
                    "this is an allowed exception to 'do not edit anything outside these "
                    "repos'. Never commit them and never include them in a pull request: they "
                    "are QC's own record, not a change for somebody to merge. One Markdown "
                    "file per area, each case with: id, title, preconditions, steps, expected "
                    "result. Create the folder if it is not there."
                )
            if self._config.qc_create_test_case_items:
                qc_rules.append(
                    "- ALSO list every case in the result file's `test_cases` (see below). "
                    "The control plane files each one as a Test Case work item linked to "
                    f"#{item.id} — that is where QC reads them, and a file in a repo is not "
                    "visible from the work item at all."
                )
            # Executing cases and reporting the outcome are different acts, and the second
            # one was left to whichever MCP tools a session happened to have: on #8965 a run
            # executed twenty cases and wrote 19 pass / 1 fail onto the item because it
            # could, and the next run did the same work invisibly because it could not.
            qc_rules.append(
                "- If you EXECUTE any case, put one entry per case in the result file's "
                "`test_results` with `outcome` = pass | fail | blocked | pending_deploy, and "
                "a `note` saying what happened for anything that is not a pass. The control "
                f"plane renders them as a table onto #{item.id} — do NOT write that comment "
                "yourself, and do NOT report outcomes in `summary` instead: a summary is "
                "prose nobody can count. Cases you only WROTE and did not run belong in "
                "`test_cases` alone. Name the acceptance criteria each case verifies in `ac` "
                "(\"AC-01\" as the item names it; an unnamed list is numbered by order, so "
                "the second criterion is AC-02): that is how the item's coverage is counted."
            )
            # blocked vs pending_deploy: the first is an incident and holds the item; the
            # second is the pipeline's normal order and is handed to QC after the deploy.
            # Merging them made every change that needs a real environment read as a
            # partial failure and sit in "Held for human" (observed on a TLLA item).
            qc_rules.append(
                "- `pending_deploy` is ONLY for a case that needs an environment running "
                "THIS change — a tenant database, the deployed app in a browser — which "
                "cannot exist before the change is deployed. Its `note` must say exactly "
                "what to check and any precondition (e.g. which setting to enable, on which "
                "tenant); it is handed to QC verbatim once the item is deployed. A case you "
                "TRIED to run and could not (tool missing, environment broken) is "
                "`blocked`, not `pending_deploy`. Run everything you can reach first: a "
                "case you could have run here must never be deferred."
            )

        # "Completed means a PR was opened" is false for a role that must not open one —
        # left in, it tells a QC run its successful pass was a failure.
        completion_rule = (
            "List EVERY PR you opened in artifacts. Set status=completed only if at least one "
            "PR was opened (or, in report mode, the plan was commented). Use needs_human=true "
            "with a clear reason when you need a human."
            if opens_pr else
            "Leave artifacts EMPTY — this role opens no PR. Set status=completed when you "
            "finished the steps above and wrote down what you found. Use needs_human=true with "
            "a clear reason when you need a human."
        )

        # A role that does not run the `pr` stage must not open one. The brief used to
        # tell EVERY run to "open a pull request with the pr-create skill", so a QC pass
        # filed a PR of test-case files — work no reviewer asked for, on a branch the
        # next role then had to reconcile.
        if opens_pr:
            pr_rules = [
                "- For EACH repo you change: start from a clean base branch, create a feature "
                "branch, commit, push, and open a pull request with the pr-create skill.",
                *branch_rule,
                f"- The PR MUST be linked to work item #{item.id} (the pr-create skill does "
                "this; branch names starting with the item id let ADO do it too). The control "
                "plane verifies the link afterwards and attaches it if it is missing.",
                "- Run a self-review (e.g. security-review / review-pr skill) before opening "
                "the PR.",
            ]
        else:
            pr_rules = [
                "- **Do NOT open a pull request, and do NOT push a branch.** This role's steps "
                "do not include the `pr` stage: its output is what you FOUND and what you "
                "WROTE DOWN, not a change for somebody to merge. A later role opens the PR.",
                "- If the work genuinely requires changing code, say so in `deviations` and "
                "stop — do not do it anyway.",
            ]

        lines += [
            "",
            "# Repositories you may edit (subfolders of this workspace)",
            repo_list,
            "Use the description of each repo to pick ONLY the one(s) this work actually needs — "
            "it may touch one or several. "
            "Leave infra/docs repos alone unless the task requires them. "
            "Do NOT edit anything outside these repos.",
            "",
            "# How to proceed",
            "- Reason about what this needs. If it is a large requirement, use your planning / "
            "task-generation skill to break it down first.",
            skill_rule,
            "- Fetch work-item detail with the Azure DevOps MCP tool directly (e.g. "
            "`wit_get_work_item`) — do NOT shell out to the `az` CLI (it mangles Vietnamese "
            "to cp1252) and do NOT spawn a sub-agent just to look the item up.",
            "- On Windows use PowerShell for shell commands; the Git Bash here is stripped-down "
            "(no `head`/`grep`/`find`/`printenv`), so don't retry the same command across shells.",
            *pr_rules,
            *qc_rules,
            f"- {action}",
            ambiguity,
            f"- {BOT_COMMENT_INSTRUCTION}",
            AGENT_CONDUCT_INSTRUCTION,
            EVIDENCE_BOUNDARY_INSTRUCTION,
            "",
            "# Required output (the control plane reads ONLY this — you MUST write it)",
            f"When finished, write a JSON file at `{result_rel}` (relative to this workspace):",
            "This file is an EXCEPTION to 'do not edit anything outside these repos' (the QC "
            "test-case folder above, when you were given one, is the other): it belongs at "
            "the WORKSPACE ROOT, NOT inside a repo folder, and must never be committed. Write "
            "it even if the task failed or you are blocked — a missing file loses the whole "
            "run.",
            '  {"status":"completed|failed|needs_human","summary":"<what you did>",',
            '   "artifacts":[{"repo":"<name>","branch":"<branch>","pr_url":"<url>"}],',
            '   "needs_human":false,"reason":"<why, if failed/needs_human>",',
            '   "deviations":[{"kind":'
            '"spec_unclear|logic_differs|spec_gap|out_of_scope|assumption",',
            '                  "summary":"<one line: what differs from the item>",',
            '                  "detail":"<why you chose this>",'
            '"where":"<AC id / file / endpoint>",',
            '                  "spec_says":"<QUOTE the item\'s sentence/AC as written, or empty>",',
            '                  "code_does":"<what the code now does instead>",',
            '                  "needs_decision":false}],',
            '   "test_cases":[{"title":"<short, specific>","steps":["<step>","<step>"],',
            '                  "expected":"<what must be true afterwards>",',
            '                  "preconditions":"<state needed first, or empty>",',
            '                  "ac":"<AC ids it verifies, e.g. AC-01,AC-02; or empty>"}],',
            '   "test_results":[{"title":"<the case you ran>",',
            '                    "outcome":"pass|fail|blocked|pending_deploy",',
            '                    "note":"<what happened — REQUIRED unless pass>",',
            '                    "ac":"<AC ids it speaks to, or empty>"}],',
            '   "plan":"<Markdown implementation plan — plan-only runs; else omit>"}',
            completion_rule,
            "",
            "## deviations — REQUIRED whenever you decided something the item did not settle",
            "You were told above to decide instead of asking. Every such decision is a place "
            "where the work item and the code you just wrote no longer say the same thing, and "
            "the person who keeps the specification true has no other way to find out. Record "
            "one entry for EACH of these:",
            "- the description or AC was unclear and you picked an interpretation (`spec_unclear`)",
            "- you deliberately implemented something differently from what was described, "
            "because the description was wrong, impossible, or inconsistent with the code "
            "(`logic_differs`)",
            "- you hit a case the item never covers and had to define the behaviour (`spec_gap`)",
            "- you found a real problem this item does not cover and left it alone "
            "(`out_of_scope`)",
            "- you proceeded on an assumption a human should confirm (`assumption`)",
            "Write what a BA needs to update the spec: the specific rule/field/case, not "
            "\"clarified requirements\". Leave the list EMPTY when the item described the work "
            "exactly and you followed it — do not invent entries, and do not use this for "
            "ordinary implementation detail (naming, file layout, refactors).",
            "Fill `spec_says` with the item's OWN words (quote the AC/sentence) so the BA can "
            "find the line to replace, and `code_does` with what the code does now. Set "
            "`needs_decision` to true when the choice belongs to the customer or BA (business "
            "rule, scope, money, data retention) rather than being a spec wording fix.",
        ]
        return "\n".join(lines)

    def _build_batch_brief(
        self, items: list[WorkItemInfo], repos: list[str], *, autonomy: str, draft_pr: bool
    ) -> str:
        """Brief for a batched run: N items, N branches, N PRs, one result file."""
        lead = items[0]
        key = batch_key(lead.id)
        result_rel = f".autopilot/runs/{key}.json"
        stacked = self._config.batch_stacked_prs
        base = self._config.base_branch or "main"
        draft = " Open every PR as a DRAFT." if draft_pr else ""

        if stacked:
            branching = (
                f"- STACKED branches. Work the items IN THE ORDER LISTED. The first item's "
                f"branch starts from `{base}` and its PR targets `{base}`. EACH later item "
                "branches off the PREVIOUS item's branch and its PR TARGETS that previous "
                "branch — never the base. This is what keeps items that touch the same files "
                "from conflicting, and it means the PRs must be merged in the listed order."
            )
        else:
            branching = (
                f"- INDEPENDENT branches. Every item's branch starts from `{base}` and its PR "
                f"targets `{base}`. Keep each item's diff to its own files so the PRs can be "
                "merged in any order; if two items genuinely need the same edit, put it in the "
                "FIRST item and say so in the second PR's description."
            )

        listing = []
        for n, it in enumerate(items, 1):
            listing.append(f"\n## {n}. Work item #{it.id}: {it.title}")
            listing.append(f"Type: {it.work_item_type} | Category: {it.category}")
            if it.description:
                listing.append(f"Description:\n{it.description}")
            if it.acceptance_criteria:
                listing.append(f"Acceptance criteria:\n{it.acceptance_criteria}")
            if it.pending_comment:
                listing.append(
                    "⚠️ Latest human guidance (highest priority for this item):\n"
                    f"{it.pending_comment}"
                )

        descs = parse_repo_descriptions(self._config.repo_descriptions)
        repo_list = "\n".join(
            f"- ./{r}" + (f" — {descs[r.lower()]}" if r.lower() in descs else "") for r in repos
        ) or "(none discovered)"

        lines = [
            "You are an autonomous engineer working in this workspace. These "
            f"{len(items)} Azure DevOps work items are LINKED — they touch the same area, "
            "which is why they are given to you together instead of one at a time.",
            "",
            "Read them as a set and decide the shared design ONCE. But deliver them "
            "SEPARATELY: each work item gets its OWN branch and its OWN pull request, "
            "because each is reviewed, merged and tracked on its own.",
            "\n".join(listing),
        ]
        if self._config.learning_loop_enabled:
            past = lessons.lessons_brief(
                self._config.workspace_directory, repos,
                limit=self._config.lessons_max_injected,
            )
            if past:
                lines.append(past)
        lines += [
            "",
            "# Repositories you may edit (subfolders of this workspace)",
            repo_list,
            "Do NOT edit anything outside these repos.",
            "",
            "# How to deliver",
            "- ONE branch and ONE pull request PER WORK ITEM. Never put two work items in one "
            "PR, and never open a PR that leaves an item half-done.",
            branching,
            "- Each branch name MUST start with one of: "
            + ", ".join(f"`{x}`" for x in (self._config.bot_branch_prefixes or ["feature/"]))
            + " — the control plane decides a PR is its own by that prefix and nothing else.",
            "- Name each branch after its own item (e.g. `feature/be/<id>-<slug>`), and put the "
            "item id in the PR title so a reviewer can tell them apart.",
            "- Commit each item's work separately, even while they share this one worktree: "
            "stage only that item's files before committing to its branch.",
            "- If an item turns out to need NO change (already covered by another item in this "
            "set), open no PR for it and say so in its `reason` — do not invent a change.",
            f"-{draft}" if draft else "- Open normal (non-draft) PRs.",
            "- Run a self-review (security-review / review-pr skill) before opening each PR.",
            "- Work autonomously and DECISIVELY: do not ask clarifying questions. Choose the "
            "most reasonable reading, note the assumption in the PR, keep going.",
            f"- {BOT_COMMENT_INSTRUCTION}",
            AGENT_CONDUCT_INSTRUCTION,
            EVIDENCE_BOUNDARY_INSTRUCTION,
            "",
            "# Required output (the control plane reads ONLY this — you MUST write it)",
            f"When finished, write ONE JSON file at `{result_rel}` (relative to this "
            "workspace, NOT inside a repo — this file is the exception to the repo boundary "
            "above, and must never be committed):",
            '  {"status":"completed|failed|needs_human","summary":"<what you did overall>",',
            '   "artifacts":[{"work_item_id":<id>,"repo":"<name>","branch":"<branch>",'
            '"pr_url":"<url>"}],',
            '   "needs_human":false,"reason":"<why, if failed/needs_human>"}',
            "**`work_item_id` on every artifact is mandatory** — it is how each PR is reported "
            f"back on its own work item. Cover all {len(items)} items ("
            + ", ".join(f"#{i.id}" for i in items)
            + "): an item with no artifact is treated as FAILED, so if you deliberately opened "
            "no PR for one, say why in `reason`. Write this file even if the run failed or you "
            "are blocked — without it the whole batch is lost.",
        ]
        return "\n".join(lines)

    def _build_prompt(self, item: WorkItemInfo, skill_command: str, repo: str) -> str:
        """Build the Claude prompt for a work item.

        When running from the workspace root, Claude must be told which repo
        subfolder to edit (its cwd is the workspace, not the repo). The full work
        item content is inlined so Claude can implement even if the ADO MCP is
        unavailable.
        """
        if not self._config.workspace_directory:
            return skill_command  # legacy: cwd is the repo, skill command is enough

        repo_name = _repo_name(repo, self._config.workspace_directory)
        # Name the tracker and refer to the item the way ITS tracker does: a Jira agent
        # told to look up "Azure DevOps work item #10042" is being given a number its
        # own tools cannot resolve (the key, DXF-7, is what Jira answers to).
        tracker = "Jira issue" if item.provider == "jira" else "Azure DevOps work item"
        parts = [
            f"{tracker} {item.ref}: {item.title}",
            f"Type: {item.work_item_type} | Category: {item.category}",
        ]
        if item.description:
            parts.append(f"\nDescription:\n{item.description}")
        if item.acceptance_criteria:
            parts.append(f"\nAcceptance criteria:\n{item.acceptance_criteria}")
        parts.append(
            f"\nTarget repository: ./{repo_name}\n"
            f"Make ALL file changes INSIDE the ./{repo_name}/ subfolder of this workspace. "
            f"Follow the project's .claude rules and skills.\n"
            # Name the tracker this item actually came from. Telling a Jira team's agent
            # to "use the Azure DevOps MCP" sends it to a server that is not configured
            # in that workspace, and the failure looks like the item having no detail.
            + (
                f"You may use the Jira MCP to fetch more detail on {item.ref} if needed."
                if item.provider == "jira"
                else "You may use the Azure DevOps MCP to fetch more detail on "
                     f"#{item.id} if needed."
            )
        )
        if self._config.learning_loop_enabled:
            past = lessons.lessons_brief(
                self._config.workspace_directory, [repo_name],
                limit=self._config.lessons_max_injected,
            )
            if past:
                parts.append(past)
        parts.append(f"\n{EVIDENCE_BOUNDARY_INSTRUCTION}")
        parts.append(f"\nNow run this skill: {skill_command}")
        return "\n".join(parts)

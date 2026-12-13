"""Running one task, checking it, and applying the engineer's decisions (T10).

One attempt:
1. Record the run; the task goes ``running``.
2. Export the approved commit for the worker (no ``.git``, see workspace.py).
3. The worker does the task, starting from the plan's integration branch
   ``ceo/<change>/integration`` (the approved commit plus every task completed so far), so
   a task sees the work of the tasks it depends on. CEO commits the result on
   ``ceo/<change>/<task>``.
4. The task's ``check`` runs **as the worker user**, in a fresh export of that
   commit: it executes code the worker wrote, so it must never run as ``ceo``.
5. Decide:
   - the worker reported assumptions the plan didn't sanction: gate (F12);
   - the check passed: ``completed``, or a ``high_radius`` gate if the task's
     blast radius is high (G3, key design principle);
   - otherwise the attempt failed: retry, and after the attempt limit an
     ``escalation`` gate (T10, D12).

``resolve_gates`` applies the engineer's decisions once gates are decided. A
denial's reason goes into the next attempt's prompt.
"""

import dataclasses
import json
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ceo.gates import open_gate
from ceo.ledger import append_event, record_event
from ceo.notify import Channel, ChannelError, notify
from ceo.publish import NonePublisher, Publisher, record_review_shown, review_snapshot
from ceo.questions import ask_gate
from ceo.workers import Sandbox, build_prompt
from ceo.workspace import (
    WorkspaceError,
    branch_tip,
    commit_result,
    export,
    fast_forward,
    is_ancestor,
    set_branch,
)

_OUTPUT_LIMIT = 20_000  # characters of check output kept as evidence


def integration_branch(change: str) -> str:
    """Where completed tasks accumulate. A sibling of the task branches
    ``ceo/<change>/<task>`` (git can't have both ``ceo/x`` and ``ceo/x/1.1``)."""
    return f"ceo/{change}/integration"


_WORKER_TAIL = 2000  # characters of a failed worker's output kept in the ledger


def _one_line(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"

@dataclass(frozen=True)
class TaskSpec:
    id: str
    description: str
    check: str
    blast_radius: str  # low | medium | high


@dataclass
class Executor:
    conn: sqlite3.Connection
    repo: Path  # CEO's clone of the plan repo
    worker: Any  # has .run(prompt, workdir) -> WorkResult and .model
    check_sandbox: Sandbox
    work_root: Path
    max_attempts: int = 2
    escalation_model: str | None = None
    check_timeout: float = 900
    channel: Channel | None = None
    publisher: Publisher | None = None
    _after_gate: int | None = dataclasses.field(default=None, init=False, repr=False)

    # -- one attempt -------------------------------------------------------

    def run_task(self, plan: sqlite3.Row, task: TaskSpec) -> str:
        """Run one attempt of ``task``. Returns the outcome."""
        conn, change = self.conn, plan["change"]
        if not plan["approved_sha"]:
            raise ValueError(f"plan {change} isn't approved")
        if self.ensure_integration(plan):
            # Work this task may depend on was just sent back to run again.
            return "deferred"
        base = branch_tip(self.repo, integration_branch(change))
        model = self._model_for(plan, task.id)
        worker = dataclasses.replace(self.worker, model=model) if model != self.worker.model else self.worker
        with conn:
            conn.execute(
                "UPDATE tasks SET status = 'running', attempts = attempts + 1 WHERE plan_id = ? AND id = ?",
                (plan["id"], task.id),
            )
            attempt = conn.execute(
                "SELECT attempts FROM tasks WHERE plan_id = ? AND id = ?", (plan["id"], task.id)
            ).fetchone()[0]
            run_id = conn.execute(
                "INSERT INTO runs (plan_id, task_id, worker, model, check_command) VALUES (?, ?, ?, ?, ?)",
                (plan["id"], task.id, worker.name, model, task.check),
            ).lastrowid
            append_event(conn, "task.started", plan_id=plan["id"], task_id=task.id,
                         detail={"run": run_id, "attempt": attempt, "model": model})

        result, sha, check_exit, output, unchanged = None, None, None, "", False
        try:
            workdir = self.work_root / change / f"{task.id}-{attempt}"
            self._clear_work_root()  # the worker sees its own workspace, nothing older
            workdir.parent.mkdir(parents=True, exist_ok=True)
            export(self.repo, base, workdir)
            prompt = build_prompt(
                task_id=task.id,
                description=task.description,
                check=task.check,
                change_dir=f"openspec/changes/{change}",
                feedback=self._feedback(plan["id"], task.id),
            )
            result = worker.run(prompt, workdir)
            # The cost is known now; record it before anything else can fail,
            # so the budget always counts it.
            with conn:
                conn.execute("UPDATE runs SET cost_usd = ? WHERE id = ?", (result.cost_usd, run_id))
            self._share(getattr(worker, "sandbox", None), workdir)
            if result.ok:
                sha = commit_result(
                    self.repo, base, workdir,
                    branch=f"ceo/{change}/{task.id}",
                    message=f"{change} {task.id}: {task.description[:60]}",
                )
            # No changes can be right (the work is already there, e.g. after a
            # crash or done by an earlier task): the check on the starting point
            # decides. A worker that does nothing still can't pass a check the
            # code doesn't satisfy.
            unchanged = result.ok and sha is None
            if unchanged:
                sha = base
            if sha:
                check_exit, output = self._check(change, task, attempt, sha)
        except Exception as exc:
            # Any failure inside the attempt ends the attempt, so it counts
            # towards the attempt limit and escalation instead of leaving the
            # task 'running'.
            self._finish_run(run_id, sha, check_exit, output)
            # str(exc) carries the path of an OSError; repr() doesn't.
            return self._failed(plan, task, f"the attempt raised {type(exc).__name__}: {exc}"[:500],
                                output=result.text if result else "")
        finally:
            # Evidence lives in the commit and the ledger, not in old workspaces.
            # Best effort: the next attempt's strict clear enforces it.
            try:
                self._clear_work_root(strict=False)
            except Exception:  # noqa: BLE001 - cleanup must never replace the outcome
                pass

        self._finish_run(run_id, sha, check_exit, output)

        if not result.ok:
            return self._failed(plan, task, f"worker failed: {'; '.join(result.errors)[:500]}", output=result.text)
        if not result.reported_assumptions:
            return self._failed(plan, task, "the worker didn't end with an ASSUMPTIONS: section", output=result.text)
        if unchanged and check_exit != 0:
            return self._failed(plan, task, f"the worker changed nothing and the check fails (exit {check_exit})",
                                output=result.text)
        if result.assumptions:
            return self._gate(
                plan, task, "unsanctioned_assumption",
                {"task": task.id, "commit": sha, "assumptions": result.assumptions, "check_exit": check_exit,
                 "check_output_tail": output[-1000:]},
                "The worker made assumptions the plan didn't sanction:\n"
                + "\n".join(f"- {a}" for a in result.assumptions)
                + "\nApprove to accept them, or deny with what it should do instead.",
            )
        if check_exit == 0:
            return self._passed(plan, task, sha, output)
        return self._failed(plan, task, f"check failed (exit {check_exit}): {output[-300:]}", output=result.text)

    def _finish_run(self, run_id: int, sha: str | None, check_exit: int | None, output: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE runs SET finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), commit_sha = ?,"
                " check_exit = ?, check_output = ? WHERE id = ?",
                (sha, check_exit, output, run_id),
            )

    def ensure_integration(self, plan: sqlite3.Row) -> bool:
        """Make sure the integration branch builds on the approved commit.

        If it doesn't (a plan re-approved at a commit the branch isn't built
        on), the branch restarts at the approved commit and every completed task
        goes back to ``pending`` to run again on the new base: the engineer's
        policy is to re-run, so a check always ran against what the branch holds.
        Returns True if completed tasks were sent back. Call before choosing the
        next task.
        """
        branch, approved = integration_branch(plan["change"]), plan["approved_sha"]
        tip = branch_tip(self.repo, branch)
        if tip is not None and is_ancestor(self.repo, approved, tip):
            return False
        completed = [
            r[0] for r in self.conn.execute(
                "SELECT id FROM tasks WHERE plan_id = ? AND status = 'completed' AND tombstoned = 0", (plan["id"],)
            )
        ]
        # The ledger first, then the branch: if CEO stops in between, the
        # branch still isn't built on the approved commit, so the next call
        # resets it again. The other order could leave completed tasks whose
        # work is no longer on the branch.
        with self.conn:
            if tip is not None:
                append_event(self.conn, "integration.reset", plan_id=plan["id"],
                             detail={"branch": branch, "old_tip": tip, "approved_sha": approved})
            for task_id in completed:
                self.conn.execute(
                    "UPDATE tasks SET status = 'pending' WHERE plan_id = ? AND id = ?", (plan["id"], task_id)
                )
                append_event(self.conn, "task.rerun", plan_id=plan["id"], task_id=task_id,
                             detail={"reason": "the integration branch restarted at a new approved commit"})
        set_branch(self.repo, branch, approved)
        return bool(completed)

    def _builds_on_integration(self, plan: sqlite3.Row, sha: str) -> bool:
        tip = branch_tip(self.repo, integration_branch(plan["change"]))
        return tip is None or is_ancestor(self.repo, tip, sha)

    def _integrate(self, plan: sqlite3.Row, task: TaskSpec, sha: str) -> bool:
        """Add a finished task's commit to the integration branch (fast-forward only)."""
        if fast_forward(self.repo, integration_branch(plan["change"]), sha):
            return True
        record_event(self.conn, "task.integration_stale", plan_id=plan["id"], task_id=task.id,
                     detail={"commit": sha})
        return False

    def _check(self, change: str, task: TaskSpec, attempt: int, sha: str) -> tuple[int, str]:
        checkdir = self.work_root / change / f"{task.id}-{attempt}-check"
        shutil.rmtree(checkdir, ignore_errors=True)
        export(self.repo, sha, checkdir)
        result = self.check_sandbox.run(
            ["bash", "-c", task.check], cwd=checkdir, timeout=self.check_timeout, max_output=_OUTPUT_LIMIT
        )
        self._share(self.check_sandbox, checkdir)
        output = (result.stdout or "") + (result.stderr or "")
        return result.returncode, output[-_OUTPUT_LIMIT:]

    # -- outcomes ----------------------------------------------------------

    def _set_status(self, plan_id: int, task_id: str, status: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE tasks SET status = ? WHERE plan_id = ? AND id = ?", (status, plan_id, task_id)
            )

    def _passed(self, plan: sqlite3.Row, task: TaskSpec, sha: str, output: str) -> str:
        if not self._builds_on_integration(plan, sha):
            # Other work landed while this result waited (at an assumptions
            # gate): it can't be integrated, so don't ask for a sign-off.
            record_event(self.conn, "task.integration_stale", plan_id=plan["id"], task_id=task.id,
                         detail={"commit": sha})
            self._set_status(plan["id"], task.id, "pending")
            return "retry"
        if task.blast_radius == "high":
            return self._gate(
                plan, task, "high_radius",
                {"task": task.id, "commit": sha, "check": task.check, "check_output_tail": output[-1000:]},
                f"High blast radius: the check passed, but the result needs your sign-off. "
                f"Review branch ceo/{plan['change']}/{task.id} ({sha[:12]}) against the plan's "
                "constraints and failure modes.",
            )
        if not self._integrate(plan, task, sha):
            self._set_status(plan["id"], task.id, "pending")
            return "retry"  # other work landed first; redo it on top so its check covers both
        self._set_status(plan["id"], task.id, "completed")
        record_event(self.conn, "task.completed", plan_id=plan["id"], task_id=task.id, detail={"commit": sha})
        self._notify("done", f"Task {task.id} passed its check ({sha[:12]}).", plan, task.id)
        return "completed"

    def _failed(self, plan: sqlite3.Row, task: TaskSpec, reason: str, *, output: str = "") -> str:
        attempts = self.conn.execute(
            "SELECT attempts FROM tasks WHERE plan_id = ? AND id = ?", (plan["id"], task.id)
        ).fetchone()[0]
        # The attempt's own number: not every attempt ends in a failure (a
        # denied gate schedules the next one), so counting failures would lie.
        detail = {"reason": reason, "attempt": attempts}
        if output:
            detail["output_tail"] = output[-_WORKER_TAIL:]  # why it failed, for the engineer
        record_event(self.conn, "task.attempt_failed", plan_id=plan["id"], task_id=task.id, detail=detail)
        if attempts < self.max_attempts:
            self._set_status(plan["id"], task.id, "pending")
            return "retry"
        current = self._model_for(plan, task.id)
        return self._gate(
            plan, task, "escalation",
            {"task": task.id, "from_model": current, "to_model": self.escalation_model,
             "attempts": attempts, "reason": reason},
            self._escalation_summary(plan, task, attempts, current, output),
        )

    def _escalation_summary(self, plan: sqlite3.Row, task: TaskSpec, attempts: int, model: str, output: str) -> str:
        """What the engineer needs to decide an escalation: the task, why each
        attempt failed, what the worker said last, and what each answer does."""
        failures = [
            json.loads(row[0])
            for row in self.conn.execute(
                "SELECT detail FROM events WHERE plan_id = ? AND task_id = ? AND kind = 'task.attempt_failed'"
                " ORDER BY id DESC LIMIT ?",
                (plan["id"], task.id, attempts),
            )
        ][::-1]
        lines = [f"Task {task.id} needs a decision after {attempts} attempts (current model: {model}): "
                 f"{_one_line(task.description, 160)}", ""]
        for failure in failures:  # older records have no attempt number: no label rather than a wrong one
            label = f"Attempt {failure['attempt']}: " if "attempt" in failure else ""
            lines.append(f"- {label}{_one_line(failure.get('reason', '?'), 300)}")
        if output.strip():
            lines += ["", "The worker's last words:", _one_line(output.strip()[-300:], 300)]
        lines += ["", (f"approve: one more attempt on {self.escalation_model}" if self.escalation_model
                       else "approve: one more attempt on the same model (no stronger model is configured)"),
                  "deny <reason>: the task stays blocked; change the plan, or approve a later attempt"]
        return "\n".join(lines)

    def _gate(self, plan: sqlite3.Row, task: TaskSpec, kind: str, payload: dict, summary: str) -> str:
        # A gate covers one approved plan and one task definition: a decision
        # made under an older one is never applied to a newer one.
        payload = {
            **payload,
            "approved_sha": plan["approved_sha"],
            "definition_hash": self._definition_hash(plan["id"], task.id),
        }
        if self._after_gate is not None:
            # Opened while applying another gate: if a crash made us apply that
            # gate twice, reuse the gate opened the first time.
            payload["after_gate"] = self._after_gate
            existing = self.conn.execute(
                "SELECT id FROM gates WHERE plan_id = ? AND task_id = ? AND kind = ?"
                " AND json_extract(payload, '$.after_gate') = ?",
                (plan["id"], task.id, kind, self._after_gate),
            ).fetchone()
            if existing:
                self._set_status(plan["id"], task.id, "blocked")
                return f"gate:{kind}"
        gate_id = open_gate(self.conn, plan["id"], kind, payload, task_id=task.id)
        self._set_status(plan["id"], task.id, "blocked")
        if kind in ("high_radius", "unsanctioned_assumption") and payload.get("commit"):
            summary = self._show_review(plan, task, gate_id, payload["commit"], summary)
        if self.channel is not None:
            try:
                ask_gate(self.conn, self.channel, gate_id, summary, plan=plan["change"])
            except ChannelError:
                pass  # recorded as notify.failed; the gate stays open and is listed by the skill
        return f"gate:{kind}"

    def _show_review(
        self, plan: sqlite3.Row, task: TaskSpec, gate_id: int, commit: str, summary: str
    ) -> str:
        """Show a review gate's commit before asking, and add the link (D4)."""
        publisher = self.publisher
        if publisher is None or isinstance(publisher, NonePublisher):
            return summary
        branch = integration_branch(plan["change"])
        before = self.conn.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0]
        try:
            url = publisher.show_for_review(self.conn, plan)
        except Exception as exc:  # the gate is still asked, with a note (C4)
            self._record_review_failure(plan, exc, before)
            record_event(
                self.conn,
                "review.gate_failed",
                plan_id=plan["id"],
                task_id=task.id,
                detail={"gate": gate_id, "commit": commit},
            )
            snapshot = review_snapshot(self.conn, plan["id"], self.repo, branch)
            note = self._review_note(snapshot, gate_id, commit)
            return (
                f"{summary}\n\nCommit under review: {commit}"
                "\nThe pull request couldn't be updated; the review will be retried."
                + note
            )

        snapshot = review_snapshot(self.conn, plan["id"], self.repo, branch)
        record_review_shown(self.conn, snapshot, url)
        note = self._review_note(snapshot, gate_id, commit)
        link = f"\n\nPull request: {url}" if url else "\n\nThe pull request has no URL yet."
        return f"{summary}{link}\nCommit under review: {commit}{note}"

    def _review_note(self, snapshot: dict, gate_id: int, commit: str) -> str:
        shown = snapshot["selected"]
        shown_commit = shown[1] if shown is not None else snapshot["tip"]
        if shown_commit == commit:
            return ""
        current = next(
            ((gate, candidate, descends) for gate, candidate, descends in snapshot["gates"]
             if gate["id"] == gate_id),
            None,
        )
        if current is not None and not current[2]:
            record_event(
                self.conn,
                "review.gate_stale",
                plan_id=snapshot["plan_id"],
                task_id=current[0]["task_id"],
                detail={"gate": gate_id, "commit": commit},
            )
            return (
                f"\n\nCommit {commit} was built on older work; the pull request shows "
                f"{shown_commit or 'the approved work'}. Approving it runs the task again."
            )
        if shown_commit:
            return (
                f"\n\nThe pull request shows commit {shown_commit}, for an older gate; "
                f"this commit appears once that gate is decided."
            )
        return ""

    def _record_review_failure(self, plan: sqlite3.Row, exc: BaseException, before: int) -> None:
        redact = getattr(self.publisher, "redact", str)
        error = redact(str(exc))
        recorded = self.conn.execute(
            "SELECT 1 FROM events WHERE plan_id = ? AND kind = 'review.failed' AND id > ?",
            (plan["id"], before),
        ).fetchone()
        if not recorded:
            record_event(
                self.conn,
                "review.failed",
                plan_id=plan["id"],
                detail={
                    "approved_sha": plan["approved_sha"],
                    "branch": integration_branch(plan["change"]),
                    "error": error,
                },
            )

    def _has_current_gate(self, plan: sqlite3.Row, task_id: str, definition: str | None) -> bool:
        """Is there a gate for this approved plan and task definition?"""
        return self.conn.execute(
            "SELECT 1 FROM gates WHERE plan_id = ? AND task_id = ?"
            " AND json_extract(payload, '$.approved_sha') = ?"
            " AND json_extract(payload, '$.definition_hash') IS ?",
            (plan["id"], task_id, plan["approved_sha"], definition),
        ).fetchone() is not None

    def _clear_work_root(self, *, strict: bool = True) -> None:
        """Remove every workspace in the work area.

        A worker that can see an earlier attempt's (or another task's) workspace
        may read it: that leaks work across attempts and tasks, and opencode
        refuses such a read outside its directory and ends the session. Files
        the worker made are shared back first, so CEO can remove them.
        """
        if not self.work_root.is_dir():
            return
        for sandbox in {id(s): s for s in (getattr(self.worker, "sandbox", None), self.check_sandbox)}.values():
            self._share(sandbox, self.work_root)
        for entry in self.work_root.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
        left = sorted(str(p) for p in self.work_root.iterdir())
        if left and strict:
            raise WorkspaceError(f"couldn't remove old workspaces: {', '.join(left[:3])}")

    @staticmethod
    def _share(sandbox: Sandbox | None, path: Path) -> None:
        if sandbox is not None:
            sandbox.share(path)

    def _notify(self, kind: str, summary: str, plan: sqlite3.Row, task_id: str) -> None:
        if self.channel is None:
            return
        try:
            notify(self.conn, self.channel, kind, summary, plan_id=plan["id"], plan=plan["change"], task_id=task_id)
        except ChannelError:
            pass

    # -- decisions ---------------------------------------------------------

    def resolve_gates(self, plan: sqlite3.Row, tasks: dict[str, TaskSpec]) -> list[str]:
        """Apply decided task gates that haven't been applied yet. Returns what happened."""
        applied = []
        rows = self.conn.execute(
            "SELECT * FROM gates WHERE plan_id = ? AND task_id IS NOT NULL AND status <> 'open'"
            " AND id NOT IN (SELECT json_extract(detail, '$.gate') FROM events WHERE kind = 'task.gate_applied')"
            " ORDER BY id",
            (plan["id"],),
        ).fetchall()
        for gate in rows:
            task = tasks.get(gate["task_id"])
            status = self.conn.execute(
                "SELECT status FROM tasks WHERE plan_id = ? AND id = ?", (plan["id"], gate["task_id"])
            ).fetchone()
            outcome = "ignored"
            if task is not None and status is not None and status["status"] == "blocked":
                self._after_gate = gate["id"]
                try:
                    outcome = self._apply(plan, task, gate)
                finally:
                    self._after_gate = None
            record_event(self.conn, "task.gate_applied", plan_id=plan["id"], task_id=gate["task_id"],
                         detail={"gate": gate["id"], "outcome": outcome})
            applied.append(f"{gate['task_id']}:{gate['kind']}:{gate['status']}:{outcome}")
        return applied

    def _apply(self, plan: sqlite3.Row, task: TaskSpec, gate: sqlite3.Row) -> str:
        payload = json.loads(gate["payload"])
        if (payload.get("approved_sha") != plan["approved_sha"]
                or payload.get("definition_hash") != self._definition_hash(plan["id"], task.id)):
            # Decided for an older plan or task definition: it covers nothing now.
            # A new definition stays blocked: route_blocked asks the engineer
            # (stale_evidence) before it runs again. A re-approval with the same
            # definition was itself the engineer's decision, so it runs again,
            # unless a current gate exists: then that gate's decision governs.
            definition = self._definition_hash(plan["id"], task.id)
            if (payload.get("definition_hash") == definition
                    and not self._has_current_gate(plan, task.id, definition)):
                self._set_status(plan["id"], task.id, "pending")
            record_event(self.conn, "task.gate_superseded", plan_id=plan["id"], task_id=task.id,
                         detail={"gate": gate["id"]})
            return "superseded"
        approved = gate["status"] == "approved"
        if gate["kind"] == "high_radius":
            if approved:
                if not self._integrate(plan, task, payload["commit"]):
                    self._set_status(plan["id"], task.id, "pending")
                    return "retry"
                self._set_status(plan["id"], task.id, "completed")
                record_event(self.conn, "task.completed", plan_id=plan["id"], task_id=task.id,
                             detail={"commit": payload.get("commit"), "gate": gate["id"]})
                self._notify("done", f"Task {task.id} signed off and completed.", plan, task.id)
                return "completed"
            self._set_status(plan["id"], task.id, "pending")
            return "retry"
        if gate["kind"] == "unsanctioned_assumption":
            if not approved:
                self._set_status(plan["id"], task.id, "pending")
                return "retry"
            if payload.get("check_exit") == 0:
                return self._passed(plan, task, payload["commit"], payload.get("check_output_tail", ""))
            return self._failed(plan, task, f"check failed (exit {payload.get('check_exit')})")
        if gate["kind"] == "escalation":
            if approved:
                self._set_status(plan["id"], task.id, "pending")
                return "retry"
            return "blocked"
        if gate["kind"] == "stale_evidence":
            if approved:  # run it again under its new definition
                self._set_status(plan["id"], task.id, "pending")
                return "retry"
            return "blocked"
        return "ignored"

    def route_blocked(self, plan: sqlite3.Row, tasks: dict[str, TaskSpec]) -> list[str]:
        """Give every blocked task a decision route.

        A task can be blocked without a gate: sync blocks a task whose
        definition changed after it ran (or a migrated task that needs review),
        but opens no gate. Without one nothing could unblock it, and its
        dependents would wait forever. Any blocked task with no gate for its
        current approved plan and definition gets a ``stale_evidence`` gate:
        approve to run it again under the new definition, deny to keep it
        blocked. Returns the task IDs given a gate.
        """
        routed = []
        definition_of = {
            r["id"]: r["definition_hash"]
            for r in self.conn.execute(
                "SELECT id, definition_hash FROM tasks WHERE plan_id = ? AND status = 'blocked' AND tombstoned = 0",
                (plan["id"],),
            )
        }
        for task_id, definition in sorted(definition_of.items()):
            task = tasks.get(task_id)
            if task is None:
                continue
            if self._has_current_gate(plan, task_id, definition):
                continue
            self._gate(
                plan, task, "stale_evidence",
                {"task": task_id, "reason": "its definition changed after it ran, or it needs review after a migration"},
                f"Task {task_id} changed after it ran, so its earlier result was for a different definition. "
                "Approve to run it again under the new definition, or deny with a reason to keep it blocked.",
            )
            routed.append(task_id)
        return routed

    def _feedback(self, plan_id: int, task_id: str) -> list[str]:
        """Why earlier attempts weren't accepted: denial reasons and the latest failure."""
        reasons = [
            f"The engineer said: {r['reason']}"
            for r in self.conn.execute(
                "SELECT reason FROM gates WHERE plan_id = ? AND task_id = ? AND status = 'denied' ORDER BY id",
                (plan_id, task_id),
            )
        ]
        last_failure = self.conn.execute(
            "SELECT json_extract(detail, '$.reason') FROM events WHERE kind = 'task.attempt_failed'"
            " AND plan_id = ? AND task_id = ? ORDER BY id DESC LIMIT 1",
            (plan_id, task_id),
        ).fetchone()
        if last_failure and last_failure[0]:
            reasons.append(f"The last attempt failed: {last_failure[0]}")
        return reasons

    def _definition_hash(self, plan_id: int, task_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT definition_hash FROM tasks WHERE plan_id = ? AND id = ?", (plan_id, task_id)
        ).fetchone()
        return row[0] if row else None

    def _model_for(self, plan: sqlite3.Row, task_id: str) -> str:
        """The default model, or the stronger one an approved escalation allowed
        for this approved plan and task definition (never a superseded one)."""
        definition = self._definition_hash(plan["id"], task_id)
        for row in self.conn.execute(
            "SELECT payload FROM gates WHERE plan_id = ? AND task_id = ? AND kind = 'escalation'"
            " AND status = 'approved' ORDER BY id DESC",
            (plan["id"], task_id),
        ):
            payload = json.loads(row["payload"])
            if payload.get("approved_sha") == plan["approved_sha"] and payload.get("definition_hash") == definition:
                return payload.get("to_model") or self.worker.model
        return self.worker.model

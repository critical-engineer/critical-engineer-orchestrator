"""The orchestrator loop (T15): everything else, put together and run on the box.

One cycle:
1. Tasks left ``running`` by a crash go back to ``pending``.
2. Chat answers are read and recorded (T7).
3. For each configured plan:
   a. Is the plan on ``main`` approved by the engineer (T5)? If its approval
      gate is open, the engineer is asked (once).
   b. The approved version is synced into the ledger (T4).
   c. Decided gates are applied (T10).
   d. The budget is checked (T12); at the cap nothing is dispatched.
   e. One ready task runs (pending, every dependency completed). Execution
      is sequential on purpose.
   f. When every task is completed, the engineer hears so once.
   g. A completed plan is published once per approved commit, as its own step
      (D3); a failed publish is retried next cycle.

Nothing in a cycle needs an LLM except the worker itself (key design principle).

Configuration (environment, usually from the settings file):
  CEO_PLAN_REPO       owner/name of the plan repo on GitHub
  CEO_PLAN_REPO_DIR   CEO's own clone of it
  CEO_PLANS           comma-separated change names to run, e.g. "publish-results" (may be empty)
  CEO_WORK_ROOT       where per-task workspaces go (shared with the worker user)
  CEO_INTERVAL        seconds between cycles in `loop` mode (default 60)
  CEO_MAX_ATTEMPTS    attempts before an escalation gate (default 2)
  CEO_ESCALATION_MODEL  stronger model an approved escalation uses (optional)
  CEO_PUBLISHER       "none" (default) or "github"; see ceo.publish
  plus the channel, engineer, budget, worker and GitHub settings of each module.

  python -m ceo.run once   one cycle
  python -m ceo.run loop   cycles until stopped (SIGTERM / Ctrl-C finish the cycle first)
"""

import fcntl
import json
import os
import signal
import sqlite3
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from ceo.approval import GitHub, PlanRepo, check_plan
from ceo.budget import cap_from_env, check_budget
from ceo.execute import Executor, TaskSpec, integration_branch
from ceo.gates import Engineer
from ceo.ledger import ledger_path, open_ledger, record_event
from ceo.notify import Channel, ChannelError, channel_from_env, notify
from ceo.publish import (
    NonePublisher,
    Publisher,
    publisher_from_env,
    record_review_shown,
    review_snapshot,
)
from ceo.questions import ask_gate, delivered, poll_once, resend
from ceo.sync import SyncError, sync_change
from ceo.tasks import load_tasks
from ceo.validate import load_ceo_entries
from ceo.workers import Sandbox, worker_from_env
from ceo.workspace import export


@dataclass
class Orchestrator:
    conn: sqlite3.Connection
    plans: list[str]
    repo: PlanRepo
    github: GitHub
    engineer: Engineer
    executor: Executor
    budget_usd: float
    channel: Channel | None = None
    publisher: Publisher | None = None
    log: list[str] = field(default_factory=list)
    failed: bool = False  # did anything in the last cycle fail?

    def cycle(self) -> list[str]:
        self.log, self.failed = [], False
        recovered = self._recover_interrupted()
        self._read_answers()
        if not recovered:
            return self.log  # nothing may start while an earlier worker may run
        for change in self.plans:
            try:
                self._plan_cycle(change)
            except Exception as exc:  # one plan's failure mustn't stop the others
                self._error("cycle.error", {"plan": change}, exc)
                self.log.append(f"{change}: error {exc!r}")
        return self.log

    def _error(self, kind: str, detail: dict, exc: BaseException) -> None:
        """Record a failure with its traceback, print it, and remember it for the exit code."""
        self.failed = True
        trace = traceback.format_exc()
        print(trace, file=sys.stderr, flush=True)
        try:
            record_event(self.conn, kind, detail={**detail, "error": repr(exc)[:2000], "traceback": trace[-4000:]})
        except sqlite3.Error:
            pass  # the ledger itself is failing; the printed traceback is all we have

    def _recover_interrupted(self) -> bool:
        """Reset tasks a dead orchestrator left running. False: not safe yet."""
        rows = self.conn.execute("SELECT plan_id, id FROM tasks WHERE status = 'running'").fetchall()
        if not rows:
            return True
        # A worker can outlive an orchestrator killed mid-task: reset nothing
        # until no worker process is left, or the task could run twice at once.
        sandboxes = [getattr(self.executor.worker, "sandbox", None), self.executor.check_sandbox]
        if not all(sandbox.stop_all() for sandbox in sandboxes if sandbox is not None):
            record_event(self.conn, "recovery.deferred", detail={"tasks": [row[1] for row in rows]})
            self.log.append("an earlier worker is still running; recovery waits for the next cycle")
            return False
        for row in rows:
            with self.conn:
                self.conn.execute(
                    "UPDATE tasks SET status = 'pending' WHERE plan_id = ? AND id = ?", (row[0], row[1])
                )
            record_event(self.conn, "task.interrupted", plan_id=row[0], task_id=row[1])
            self.log.append(f"recovered interrupted task {row[1]}")
        return True

    def _read_answers(self) -> None:
        if self.channel is None or not hasattr(self.channel, "receive"):
            return
        try:
            handled = poll_once(self.conn, self.channel, self.engineer, wait=0)
            if handled:
                self.log.append(f"read {handled} chat message(s)")
        except ChannelError as exc:
            record_event(self.conn, "cycle.chat_error", detail={"error": str(exc)})
            self.log.append(f"chat error: {exc}")
        except Exception as exc:  # e.g. a malformed answer: record it and still run the plans
            self._error("cycle.chat_error", {}, exc)
            self.log.append(f"chat error: {exc!r}")

    def _plan_id(self, change: str) -> int:
        with self.conn:
            self.conn.execute(
                "INSERT INTO plans (repo, change) VALUES (?, ?) ON CONFLICT (repo, change) DO NOTHING",
                (self.github.repo, change),
            )
        return self.conn.execute(
            "SELECT id FROM plans WHERE repo = ? AND change = ?", (self.github.repo, change)
        ).fetchone()[0]

    def _plan_cycle(self, change: str) -> None:
        plan_id = self._plan_id(change)
        approval = check_plan(self.conn, plan_id, self.repo, self.github, self.engineer)
        if approval.status != "approved":
            if approval.status == "pending" and approval.gate_id is not None:
                self._ask_once(approval.gate_id, f"Plan '{change}' is on main but its approval isn't verified "
                               f"(merged by {approval.merger or 'unknown'}). Approve it to run.")
            self.log.append(f"{change}: {approval.status}")
            return

        plan = self.conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
        specs, deps = self._sync(plan)
        for line in self.executor.resolve_gates(plan, specs):
            self.log.append(f"{change}: applied {line}")
        for task_id in self.executor.route_blocked(plan, specs):
            self.log.append(f"{change}: task {task_id} is blocked; asked the engineer")
        self._redeliver_questions(plan)

        # A re-approval the integration branch isn't built on sends completed
        # tasks back to run again; do that before choosing what's ready.
        if self.executor.ensure_integration(plan):
            self.log.append(f"{change}: re-approved; completed tasks will run again")

        self._maybe_show_review(plan)

        # Every cycle, so threshold alerts go out even when nothing is ready;
        # it only stops dispatch.
        budget = check_budget(self.conn, self.budget_usd, alert=self._alert)

        task_id = self._next_ready(plan_id, deps)
        if task_id is None:
            # Completion costs nothing, so it's handled even at the budget cap:
            # the last task can be the one that reaches it.
            self._maybe_completed(plan, specs)
            # Publishing is its own step, checked by its own record: a failed
            # publish is retried even when the completion was already announced.
            self._maybe_publish(plan)
            return
        if not budget.allowed:
            self.log.append(f"{change}: budget reached (${budget.spent_usd:.2f} of ${budget.cap_usd:.2f})")
            return
        outcome = self.executor.run_task(plan, specs[task_id])
        self.log.append(f"{change}: task {task_id} -> {outcome}")

    def _sync(self, plan: sqlite3.Row) -> tuple[dict[str, TaskSpec], dict[str, list[str]]]:
        """Sync the approved version and return its task specs and dependencies."""
        with tempfile.TemporaryDirectory(prefix="ceo-plan-") as tmp:
            export(self.repo.path, plan["approved_sha"], Path(tmp) / "tree", group_writable=False)
            change_dir = Path(tmp) / "tree" / "openspec" / "changes" / plan["change"]
            try:
                sync_change(self.conn, plan["repo"], change_dir)
            except SyncError as exc:
                record_event(self.conn, "plan.sync_refused", plan_id=plan["id"],
                             detail={"problems": [str(p) for p in exc.problems][:50]})
                raise
            tasks, _ = load_tasks(change_dir / "tasks.md")
            entries = load_ceo_entries(change_dir / "ceo.yaml")
        specs = {
            t.id: TaskSpec(t.id, t.description, entries[t.id]["check"], entries[t.id]["blast_radius"])
            for t in tasks
        }
        deps = {t.id: list(entries[t.id].get("depends_on", [])) for t in tasks}
        return specs, deps

    def _next_ready(self, plan_id: int, deps: dict[str, list[str]]) -> str | None:
        rows = self.conn.execute(
            "SELECT id, status FROM tasks WHERE plan_id = ? AND tombstoned = 0", (plan_id,)
        ).fetchall()
        status = {r["id"]: r["status"] for r in rows}
        for task_id in sorted(deps, key=lambda t: tuple(int(x) for x in t.split("."))):
            if status.get(task_id) == "pending" and all(status.get(d) == "completed" for d in deps[task_id]):
                return task_id
        return None

    def _completed_statuses(self, plan_id: int) -> list[str] | None:
        """The task statuses when every non-removed task is completed, else None."""
        statuses = [
            r[0] for r in self.conn.execute(
                "SELECT status FROM tasks WHERE plan_id = ? AND tombstoned = 0", (plan_id,)
            )
        ]
        if not statuses or any(s != "completed" for s in statuses):
            return None
        return statuses

    def _maybe_completed(self, plan: sqlite3.Row, specs: dict[str, TaskSpec]) -> None:
        statuses = self._completed_statuses(plan["id"])
        if statuses is None:
            self.log.append(f"{plan['change']}: nothing ready")
            return
        done = self.conn.execute(
            "SELECT 1 FROM events WHERE kind = 'plan.completed' AND plan_id = ?"
            " AND json_extract(detail, '$.sha') = ?",
            (plan["id"], plan["approved_sha"]),
        ).fetchone()
        if done:
            return
        # Tell the engineer first; record completion only once they've been told,
        # so a failed send is retried on the next cycle.
        if self.channel is not None:
            try:
                notify(self.conn, self.channel, "done",
                       f"All {len(statuses)} tasks of {plan['change']} are completed. "
                       f"Integration branch: ceo/{plan['change']}/integration.",
                       plan_id=plan["id"], plan=plan["change"])
            except ChannelError:
                self.log.append(f"{plan['change']}: all {len(statuses)} tasks completed (announcement failed; will retry)")
                return
        record_event(self.conn, "plan.completed", plan_id=plan["id"], detail={"sha": plan["approved_sha"]})
        self.log.append(f"{plan['change']}: all {len(statuses)} tasks completed")

    def _maybe_publish(self, plan: sqlite3.Row) -> None:
        """Publish a completed plan once per approved commit (D3)."""
        if self.publisher is None or self._completed_statuses(plan["id"]) is None:
            return
        approved = plan["approved_sha"]
        if self._publish_event(plan["id"], "publish.done", approved):
            return
        if isinstance(self.publisher, NonePublisher):
            if self._publish_event(plan["id"], "publish.skipped", approved):
                return
            before = self._last_event_id()
            failure = None
            try:
                self.publisher.publish(self.conn, plan["id"])
            except Exception as exc:  # the none publisher has nothing to fail, but keep the loop alive
                failure = exc
            if failure is not None:
                self._publish_failed(plan, approved, failure, before)
                return
            self._record_skipped(plan, approved)
            self.log.append(f"{plan['change']}: publishing skipped (no publisher configured)")
            return
        before = self._last_event_id()
        failure = None
        try:
            url = self.publisher.publish(self.conn, plan["id"])
        except Exception as exc:
            failure = exc
        if failure is not None:
            # Outside the except block: if recording the failure fails, its
            # traceback doesn't chain this error, which can hold secrets.
            self._publish_failed(plan, approved, failure, before)
            return
        if self._publish_event(plan["id"], "publish.done", approved):
            self.log.append(f"{plan['change']}: published {url}")
            return
        if url is None:  # D1: a publisher that returns nothing kept the result on the box
            self._record_skipped(plan, approved)
            self.log.append(f"{plan['change']}: publishing skipped (no publisher configured)")
            return
        record_event(
            self.conn,
            "publish.done",
            plan_id=plan["id"],
            detail={"approved_sha": approved, "url": url},
        )
        self.log.append(f"{plan['change']}: published {url}")

    def _maybe_show_review(self, plan: sqlite3.Row) -> None:
        """Keep the review pull request on the desired state (D2, D5).

        Only ask the publisher when the review may have changed since the last
        successful update: the integration tip, the open review gates, or a
        review gate's decision. A failure is retried each cycle until it works.
        """
        branch = integration_branch(plan["change"])
        snapshot = review_snapshot(self.conn, plan["id"], self.repo.path, branch)
        self._notify_stale_review_gates(plan, snapshot)
        if self.publisher is None or isinstance(self.publisher, NonePublisher):
            return
        row = self.conn.execute(
            "SELECT id, detail FROM events WHERE plan_id = ? AND kind = 'review.shown'"
            " ORDER BY id DESC LIMIT 1",
            (plan["id"],),
        ).fetchone()
        last, last_id = None, 0
        if row is not None:
            last_id = row["id"]
            try:
                last = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                last = {}
        # No review gate has ever been shown and none exists: there is no
        # review pull request to keep in step with.
        if not snapshot["open"] and not snapshot["decided"] and last is None:
            return
        failure = self.conn.execute(
            "SELECT coalesce(max(id), 0) FROM events WHERE plan_id = ? AND kind = 'review.failed'",
            (plan["id"],),
        ).fetchone()[0]
        failed_since = failure > last_id
        changed = (
            last is None
            or last.get("approved_sha") != plan["approved_sha"]
            or failed_since
            or any(last.get(key) != snapshot[key] for key in ("tip", "open", "decided"))
        )
        if not changed:
            if last is not None and last.get("url"):
                # A failed gate may have been shown by a later gate's update;
                # its link follow-up still has to go out once.
                self._send_review_follow_ups(plan, snapshot, last.get("url"))
            return
        before = self._last_event_id()
        try:
            url = self.publisher.show_for_review(self.conn, plan)
        except Exception as exc:  # C4: never blocks a gate or the cycle
            self._review_failed(plan, exc, before)
            return
        record_review_shown(self.conn, snapshot, url)
        self.log.append(f"{plan['change']}: showed review pull request {url}")
        self._send_review_follow_ups(plan, snapshot, url)

    def _review_failed(self, plan: sqlite3.Row, exc: BaseException, before: int) -> None:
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
        self.log.append(f"{plan['change']}: review failed ({error}); will retry")

    def _review_note(self, snapshot: dict, gate_id: int) -> str:
        shown = snapshot["selected"]
        shown_commit = shown[1] if shown is not None else snapshot["tip"]
        current = next(
            ((gate, commit, descends) for gate, commit, descends in snapshot["gates"]
             if gate["id"] == gate_id),
            None,
        )
        if current is None:
            return ""
        commit, descends = current[1], current[2]
        if shown_commit == commit:
            return ""
        if not descends:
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

    def _send_review_follow_ups(self, plan: sqlite3.Row, snapshot: dict, url: str | None) -> None:
        rows = self.conn.execute(
            "SELECT g.id, g.task_id FROM gates g WHERE g.plan_id = ? AND g.status = 'open'"
            " AND g.kind IN ('high_radius', 'unsanctioned_assumption')"
            " AND EXISTS (SELECT 1 FROM events e WHERE e.plan_id = g.plan_id"
            "  AND e.kind = 'review.gate_failed' AND json_extract(e.detail, '$.gate') = g.id)"
            " AND NOT EXISTS (SELECT 1 FROM events e WHERE e.plan_id = g.plan_id"
            "  AND e.kind = 'review.gate_followed' AND json_extract(e.detail, '$.gate') = g.id)"
            " ORDER BY g.id",
            (plan["id"],),
        ).fetchall()
        for gate in rows:
            note = self._review_note(snapshot, gate["id"])
            text = f"The pull request for {plan['change']} is now available: {url}{note}"
            if self._send_gate_follow_up(plan, gate["id"], gate["task_id"], text):
                record_event(
                    self.conn,
                    "review.gate_followed",
                    plan_id=plan["id"],
                    task_id=gate["task_id"],
                    detail={"gate": gate["id"], "url": url},
                )

    def _notify_stale_review_gates(self, plan: sqlite3.Row, snapshot: dict) -> None:
        for gate, commit, descends in snapshot["gates"]:
            if descends:
                continue
            already = self.conn.execute(
                "SELECT 1 FROM events WHERE plan_id = ? AND kind = 'review.gate_stale'"
                " AND json_extract(detail, '$.gate') = ?",
                (plan["id"], gate["id"]),
            ).fetchone()
            if already:
                continue
            shown = snapshot["selected"]
            shown_commit = shown[1] if shown is not None else snapshot["tip"]
            text = (
                f"Commit {commit} for gate {gate['kind']} of {plan['change']} was built on "
                f"older work; the pull request shows {shown_commit or 'the approved work'}. "
                "Approving it runs the task again."
            )
            if self._send_gate_follow_up(plan, gate["id"], gate["task_id"], text):
                record_event(
                    self.conn,
                    "review.gate_stale",
                    plan_id=plan["id"],
                    task_id=gate["task_id"],
                    detail={"gate": gate["id"], "commit": commit},
                )

    def _send_gate_follow_up(
        self, plan: sqlite3.Row, gate_id: int, task_id: str | None, text: str
    ) -> bool:
        if self.channel is None:
            return False
        question = self.conn.execute(
            "SELECT id FROM questions WHERE gate_id = ? ORDER BY id DESC LIMIT 1", (gate_id,)
        ).fetchone()
        try:
            if question is not None:
                notify(
                    self.conn, self.channel, "question", text,
                    plan_id=plan["id"], plan=plan["change"], task_id=task_id,
                    question_id=question[0], gate=True,
                )
            else:
                notify(
                    self.conn, self.channel, "blocked", text,
                    plan_id=plan["id"], plan=plan["change"], task_id=task_id,
                )
        except ChannelError:
            return False
        return True

    def _record_skipped(self, plan: sqlite3.Row, approved: str) -> None:
        if not self._publish_event(plan["id"], "publish.skipped", approved):
            record_event(
                self.conn,
                "publish.skipped",
                plan_id=plan["id"],
                detail={"approved_sha": approved},
            )

    def _publish_event(self, plan_id: int, kind: str, approved: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM events WHERE plan_id = ? AND kind = ?"
            " AND json_extract(detail, '$.approved_sha') = ?",
            (plan_id, kind, approved),
        ).fetchone() is not None

    def _last_event_id(self) -> int:
        return self.conn.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0]

    def _publish_failed(
        self, plan: sqlite3.Row, approved: str, exc: BaseException, before: int
    ) -> None:
        error = self.publisher.redact(str(exc))  # every secret it holds (D5)
        recorded = self.conn.execute(
            "SELECT 1 FROM events WHERE plan_id = ? AND kind = 'publish.failed' AND id > ?",
            (plan["id"], before),
        ).fetchone()
        if not recorded:  # the publisher records its own failures; a custom one may not
            record_event(
                self.conn,
                "publish.failed",
                plan_id=plan["id"],
                detail={"approved_sha": approved, "error": error},
            )
        self._notify_publish_failed(plan, approved, error)
        self.log.append(f"{plan['change']}: publish failed ({error}); will retry")

    def _notify_publish_failed(self, plan: sqlite3.Row, approved: str, error: str) -> None:
        """Ask the engineer once per approved commit and distinct error."""
        if self.channel is None:
            return
        summary = (
            f"Publishing {plan['change']} at {approved} failed: {error}. "
            "The plan is still complete; CEO will retry."
        )
        already = self.conn.execute(
            "SELECT 1 FROM events WHERE plan_id = ? AND kind = 'notify.blocked'"
            " AND json_extract(detail, '$.summary') = ?",
            (plan["id"], summary),
        ).fetchone()
        if already:
            return
        try:
            notify(self.conn, self.channel, "blocked", summary,
                   plan_id=plan["id"], plan=plan["change"])
        except ChannelError:
            pass  # recorded as notify.failed; tried again next cycle

    def _redeliver_questions(self, plan: sqlite3.Row) -> None:
        """Re-send the question for any open gate whose question never arrived.

        A gate's question can fail to send (chat down); the gate stays open and
        would otherwise wait for an engineer who was never asked.
        """
        if self.channel is None:
            return
        rows = self.conn.execute(
            "SELECT q.id FROM questions q JOIN gates g ON g.id = q.gate_id"
            " WHERE g.plan_id = ? AND g.status = 'open' AND q.answer IS NULL"
            " AND q.id = (SELECT max(id) FROM questions WHERE gate_id = g.id)",
            (plan["id"],),
        ).fetchall()
        for row in rows:
            if delivered(self.conn, row[0]):
                continue
            try:
                resend(self.conn, self.channel, row[0], plan=plan["change"])
                self.log.append(f"{plan['change']}: re-sent Q{row[0]}")
            except ChannelError:
                pass  # recorded as notify.failed; tried again next cycle
        # A crash between opening a task gate and recording its question (or
        # no channel at the time) leaves a gate nobody was asked about.
        unasked = self.conn.execute(
            "SELECT id, kind, task_id FROM gates g WHERE plan_id = ? AND status = 'open'"
            " AND task_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM questions WHERE gate_id = g.id)"
            " ORDER BY id",
            (plan["id"],),
        ).fetchall()
        for gate in unasked:
            summary = f"{gate['kind']} for task {gate['task_id']} of {plan['change']}"
            try:
                question_id = ask_gate(self.conn, self.channel, gate["id"], summary, plan=plan["change"])
                self.log.append(f"{plan['change']}: asked Q{question_id}")
            except ChannelError:
                pass  # the question is recorded; re-sent above next cycle

    def _ask_once(self, gate_id: int, summary: str) -> None:
        """Ask about a gate until the question has been delivered once."""
        if self.channel is None:
            return
        question = self.conn.execute(
            "SELECT id FROM questions WHERE gate_id = ? ORDER BY id DESC LIMIT 1", (gate_id,)
        ).fetchone()
        try:
            if question is None:
                ask_gate(self.conn, self.channel, gate_id, summary)
            elif not delivered(self.conn, question[0]):
                resend(self.conn, self.channel, question[0])  # same Q<n>; the send failed before
        except ChannelError:
            pass  # recorded as notify.failed; tried again next cycle

    def _alert(self, text: str) -> None:
        """Send a budget alert. A ChannelError propagates on purpose: check_budget
        then records the alert as not delivered and retries it next cycle."""
        if self.channel is None:
            return
        notify(self.conn, self.channel, "blocked", text)


def from_env(env: dict[str, str] | None = None) -> Orchestrator:
    env = dict(os.environ if env is None else env)
    # CEO_PLANS may be empty: CEO then only reads chat until a plan is configured.
    missing = [k for k in ("CEO_PLAN_REPO", "CEO_PLAN_REPO_DIR", "CEO_WORK_ROOT") if not env.get(k)]
    if missing:
        raise SystemExit(f"not set: {', '.join(missing)}")
    conn = open_ledger(ledger_path(env))
    try:
        channel = channel_from_env(env)
    except ChannelError as exc:
        print(f"warning: no chat channel ({exc}); gates are only visible through the skill", file=sys.stderr)
        channel = None
    worker = worker_from_env(env)
    publisher = publisher_from_env(env)
    executor = Executor(
        conn=conn,
        repo=Path(env["CEO_PLAN_REPO_DIR"]),
        worker=worker,
        check_sandbox=worker.sandbox,
        work_root=Path(env["CEO_WORK_ROOT"]),
        max_attempts=int(env.get("CEO_MAX_ATTEMPTS", "2")),
        escalation_model=env.get("CEO_ESCALATION_MODEL") or None,
        channel=channel,
        publisher=publisher,
    )
    return Orchestrator(
        conn=conn,
        plans=[p.strip() for p in env.get("CEO_PLANS", "").split(",") if p.strip()],
        repo=PlanRepo(Path(env["CEO_PLAN_REPO_DIR"])),
        github=GitHub(env["CEO_PLAN_REPO"], token=env.get("CEO_GITHUB_TOKEN") or None),
        engineer=Engineer.from_env(env),
        executor=executor,
        budget_usd=cap_from_env(env),
        channel=channel,
        publisher=publisher,
    )


def acquire_lock(ledger: Path):
    """One orchestrator per ledger. Returns the open lock file; keep it open.

    A second orchestrator (e.g. `once` while `loop` runs) would see the first
    one's running task as interrupted and dispatch it again, so it refuses.
    """
    lock = open(f"{ledger}.lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise SystemExit(f"another orchestrator is running on {ledger}") from None
    return lock


def main(argv: list[str]) -> int:
    if argv not in (["once"], ["loop"]):
        print("usage: python -m ceo.run once|loop", file=sys.stderr)
        return 2
    lock = acquire_lock(ledger_path())  # held until the process exits  # noqa: F841
    orchestrator = from_env()
    if argv == ["once"]:
        for line in orchestrator.cycle():
            print(line)
        return 1 if orchestrator.failed else 0
    stop = False

    def request_stop(signum, frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    interval = float(os.environ.get("CEO_INTERVAL", "60"))
    while not stop:
        try:
            for line in orchestrator.cycle():
                print(line, flush=True)
        except Exception:
            traceback.print_exc()
        deadline = time.monotonic() + interval
        while not stop and time.monotonic() < deadline:
            time.sleep(1)
    print("stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

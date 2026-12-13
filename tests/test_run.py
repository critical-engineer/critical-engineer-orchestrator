"""End to end: a merged plan goes through approval, sync and its tasks in order."""

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from fake_http import FakeHttpApi

from ceo.approval import GitHub, PlanRepo
from ceo.execute import Executor
from ceo.gates import Engineer, decide_gate, open_gate
from ceo.ledger import open_ledger
from ceo.notify import InboundBatch
from ceo.run import Orchestrator
from ceo.workers import Sandbox, WorkResult, parse_assumptions

REPO = "critical-engineer/plans"
ME = "@me:x"
ENGINEER = Engineer(chat=frozenset({ME}), github=frozenset({"driessamyn"}))

DESIGN = """# Design

## Constraints

- C1. Keep it small.

## Failure Modes

| ID | Failure | Mitigation |
|----|---------|------------|
| F1 | Wrong greeting | C1 |

## Decisions

- D1. Write plain text files.
  Rejected: JSON (overkill).
"""
TASKS = "# Tasks\n\n## 1. Greet\n\n- [ ] 1.1 Write hello.txt\n- [ ] 1.2 Write bye.txt after hello\n"
CEO_YAML = """tasks:
  "1.1": {depends_on: [], blast_radius: low, check: "grep -q hello hello.txt"}
  "1.2": {depends_on: ["1.1"], blast_radius: low, check: "grep -q bye bye.txt"}
"""


@dataclass
class TaskWorker:
    """Writes the file each task asks for."""

    model: str = "opencode/free"
    done: list = field(default_factory=list)
    name = "fake"

    def run(self, prompt, workdir):
        task = re.search(r"Task (\d+\.\d+):", prompt).group(1)
        self.done.append(task)
        name, word = {"1.1": ("hello.txt", "hello"), "1.2": ("bye.txt", "bye")}[task]
        (Path(workdir) / name).write_text(word + "\n")
        text = "Done.\nASSUMPTIONS: none"
        return WorkResult(0, text, 0.0, self.model, assumptions=[], reported_assumptions=True)


class Chat:
    name = "fake"

    def __init__(self):
        self.sent, self.inbox = [], []

    def send(self, message):
        self.sent.append(message)

    def receive(self, cursor, *, wait=30):
        return self.inbox.pop(0) if self.inbox else InboundBatch([], cursor or "c0")


class FakePublisher:
    """A real publisher that only remembers its calls; the loop records the result."""

    def __init__(self, url="https://github.com/critical-engineer/plans/pull/9"):
        self.url = url
        self.calls = []
        self.review_calls = []
        self.error = None
        self.review_error = None
        self.token = ""
        self.secrets = []  # what it created this publish, like a GitHub App's JWT and token
        self.credentials = None

    def publish(self, conn, plan_id):
        self.calls.append(plan_id)
        if self.error is not None:
            raise self.error
        return self.url

    def show_for_review(self, conn, plan):
        self.review_calls.append(plan["id"])
        if self.credentials is not None:
            self.credentials.token()
        if self.review_error is not None:
            raise self.review_error
        return self.url

    def redact(self, text):
        for secret in [self.token, *self.secrets]:
            if secret:
                text = text.replace(secret, "[redacted]")
        return text


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def world(tmp_path):
    origin, work, ceo = tmp_path / "origin.git", tmp_path / "work", tmp_path / "ceo"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    for k, v in (("user.name", "E"), ("user.email", "e@x"), ("commit.gpgsign", "false")):
        git(work, "config", k, v)
    git(work, "checkout", "-q", "-b", "main")
    (work / "README.md").write_text("plans\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "init")
    git(work, "push", "-q", "origin", "main")
    subprocess.run(["git", "clone", "-q", str(origin), str(ceo)], check=True, capture_output=True)

    # The engineer's plan PR, merged.
    git(work, "checkout", "-q", "-b", "greet")
    change = work / "openspec" / "changes" / "greet"
    change.mkdir(parents=True)
    (change / "design.md").write_text(DESIGN)
    (change / "tasks.md").write_text(TASKS)
    (change / "ceo.yaml").write_text(CEO_YAML)
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "plan: greet")
    git(work, "checkout", "-q", "main")
    git(work, "merge", "-q", "--no-ff", "-m", "Merge greet", "greet")
    git(work, "push", "-q", "origin", "main")
    merge = git(work, "rev-parse", "HEAD")

    api = FakeHttpApi()
    api.routes = {
        ("GET", f"/repos/{REPO}/commits/"): (200, [
            {"number": 1, "merged_at": "t", "merge_commit_sha": merge, "base": {"ref": "main"}}]),
        ("GET", f"/repos/{REPO}/pulls/1"): (200, {"merged_by": {"login": "driessamyn"}}),
    }
    conn = open_ledger(tmp_path / "ledger.db")
    chat, worker = Chat(), TaskWorker()
    executor = Executor(conn=conn, repo=ceo, worker=worker, check_sandbox=Sandbox(user=None),
                        work_root=tmp_path / "workspaces", channel=chat)
    orch = Orchestrator(conn=conn, plans=["greet"], repo=PlanRepo(ceo), github=GitHub(REPO, api=api.url),
                        engineer=ENGINEER, executor=executor, budget_usd=20.0, channel=chat)
    yield {"orch": orch, "conn": conn, "chat": chat, "worker": worker, "ceo": ceo, "work": work, "api": api}
    api.close()
    conn.close()


def statuses(conn):
    return {r[0]: r[1] for r in conn.execute("SELECT id, status FROM tasks ORDER BY id")}


def test_a_merged_plan_runs_its_tasks_in_order(world):
    orch, conn = world["orch"], world["conn"]
    log = orch.cycle()
    assert "greet: task 1.1 -> completed" in log
    assert statuses(conn) == {"1.1": "completed", "1.2": "pending"}
    assert "greet: task 1.2 -> completed" in orch.cycle()
    assert "greet: all 2 tasks completed" in orch.cycle()
    assert orch.cycle() == []  # completed once; nothing more to do
    assert world["worker"].done == ["1.1", "1.2"]
    assert git(world["ceo"], "show", "ceo/greet/1.2:bye.txt") == "bye"
    assert sum("All 2 tasks of greet are completed" in m for m in world["chat"].sent) == 1


def test_dependencies_are_respected(world):
    conn = world["orch"].conn
    world["orch"].cycle()
    # Pretend 1.1 regressed to pending: 1.2 must not run before it.
    conn.execute("UPDATE tasks SET status = 'pending' WHERE id = '1.1'")
    conn.commit()
    assert "greet: task 1.1 -> completed" in world["orch"].cycle()


def test_unverified_merge_asks_the_engineer_once_then_runs_after_approval(world):
    world["api"].routes[("GET", f"/repos/{REPO}/pulls/1")] = (200, {"merged_by": {"login": "someone-else"}})
    orch, conn, chat = world["orch"], world["conn"], world["chat"]
    assert orch.cycle() == ["greet: pending"]
    orch.cycle()
    asks = [m for m in chat.sent if "Approval needed (plan_approval)" in m]
    assert len(asks) == 1 and "someone-else" in asks[0]
    gate_id = conn.execute("SELECT id FROM gates WHERE kind = 'plan_approval'").fetchone()[0]
    decide_gate(conn, gate_id, "approved", route="chat", identity=ME, engineer=ENGINEER)
    assert "greet: task 1.1 -> completed" in orch.cycle()


def test_budget_reached_dispatches_nothing(world):
    world["orch"].budget_usd = 0.0
    assert any("budget reached" in line for line in world["orch"].cycle())
    assert world["worker"].done == []


def test_interrupted_task_is_recovered(world):
    orch, conn = world["orch"], world["conn"]
    orch.cycle()
    conn.execute("UPDATE tasks SET status = 'running' WHERE id = '1.2'")
    conn.commit()
    log = orch.cycle()
    assert "recovered interrupted task 1.2" in log and "greet: task 1.2 -> completed" in log


def test_an_invalid_plan_is_refused_and_reported(world):
    work = world["work"]
    (work / "openspec" / "changes" / "greet" / "design.md").write_text("# Design\n")
    git(work, "commit", "-q", "-am", "break the design")
    git(work, "push", "-q", "origin", "main")
    merge = git(work, "rev-parse", "HEAD")
    world["api"].routes[("GET", f"/repos/{REPO}/commits/")] = (200, [
        {"number": 2, "merged_at": "t", "merge_commit_sha": merge, "base": {"ref": "main"}}])
    world["api"].routes[("GET", f"/repos/{REPO}/pulls/2")] = (200, {"merged_by": {"login": "driessamyn"}})
    log = world["orch"].cycle()
    assert any(line.startswith("greet: error") for line in log)
    assert world["conn"].execute("SELECT count(*) FROM events WHERE kind = 'plan.sync_refused'").fetchone()[0] == 1
    assert world["worker"].done == []


def test_chat_answers_are_read_each_cycle(world):
    from ceo.notify import Inbound

    world["chat"].inbox = [InboundBatch([Inbound("$1", ME, "hello")], "c1")]
    log = world["orch"].cycle()
    assert "read 1 chat message(s)" in log


def test_next_ready_follows_dependencies_not_label_order(world):
    orch, conn = world["orch"], world["conn"]
    conn.execute("INSERT INTO plans (repo, change) VALUES ('r', 'other')")
    plan_id = conn.execute("SELECT id FROM plans WHERE change = 'other'").fetchone()[0]
    for task_id, status in (("1.1", "pending"), ("1.2", "pending"), ("2.1", "pending")):
        conn.execute("INSERT INTO tasks (plan_id, id, status) VALUES (?, ?, ?)", (plan_id, task_id, status))
    conn.commit()
    deps = {"1.1": ["1.2"], "1.2": [], "2.1": ["1.1", "1.2"]}
    assert orch._next_ready(plan_id, deps) == "1.2"   # 1.1 waits for 1.2
    conn.execute("UPDATE tasks SET status = 'completed' WHERE plan_id = ? AND id = '1.2'", (plan_id,))
    assert orch._next_ready(plan_id, deps) == "1.1"
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE plan_id = ? AND id = '1.1'", (plan_id,))
    assert orch._next_ready(plan_id, deps) is None     # 2.1 needs 1.1 completed


# review round (CodeRabbit on #16)


def test_one_failing_plan_does_not_stop_the_others(world, capsys):
    orch = world["orch"]
    orch.plans = ["does-not-exist", "greet"]
    import ceo.run

    real = ceo.run.check_plan

    def broken_for_one(conn, plan_id, repo, github, engineer):
        change = conn.execute("SELECT change FROM plans WHERE id = ?", (plan_id,)).fetchone()[0]
        if change == "does-not-exist":
            raise RuntimeError("boom")
        return real(conn, plan_id, repo, github, engineer)

    ceo.run.check_plan = broken_for_one
    try:
        log = orch.cycle()
    finally:
        ceo.run.check_plan = real
    assert any(line.startswith("does-not-exist: error") for line in log)
    assert "greet: task 1.1 -> completed" in log
    assert orch.failed
    detail = world["conn"].execute("SELECT detail FROM events WHERE kind = 'cycle.error'").fetchone()[0]
    assert "Traceback" in detail and "boom" in detail
    assert "Traceback" in capsys.readouterr().err


def test_a_chat_failure_does_not_stop_the_plans(world):
    class BrokenChat(Chat):
        def receive(self, cursor, *, wait=30):
            raise ValueError("malformed batch")

    world["orch"].channel = BrokenChat()
    log = world["orch"].cycle()
    assert any(line.startswith("chat error") for line in log)
    assert "greet: task 1.1 -> completed" in log


def test_a_failed_completion_announcement_is_retried(world):
    from ceo.notify import ChannelError

    orch, conn = world["orch"], world["conn"]
    orch.cycle()
    orch.cycle()

    class DownChat(Chat):
        def send(self, message):
            if "are completed" in message:
                raise ChannelError("chat is down")
            super().send(message)

    down = DownChat()
    orch.channel = orch.executor.channel = down
    assert any("announcement failed" in line for line in orch.cycle())
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'plan.completed'").fetchone()[0] == 0
    orch.channel = orch.executor.channel = world["chat"]
    assert "greet: all 2 tasks completed" in orch.cycle()
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'plan.completed'").fetchone()[0] == 1


# review round 2 (CodeRabbit on #16, and on the plan in #18)


def test_completion_is_handled_even_at_the_budget_cap(world):
    orch, conn = world["orch"], world["conn"]
    orch.cycle()
    orch.cycle()                      # both tasks done
    conn.execute("UPDATE runs SET cost_usd = 25.0")
    conn.commit()                     # the last task took spend past the cap
    assert "greet: all 2 tasks completed" in orch.cycle()


def test_a_budget_alert_that_fails_to_send_is_retried(world):
    from ceo.notify import ChannelError

    orch, conn = world["orch"], world["conn"]
    other = conn.execute("INSERT INTO plans (repo, change) VALUES ('x', 'y')").lastrowid
    conn.execute("INSERT INTO tasks (plan_id, id) VALUES (?, '1.1')", (other,))
    conn.execute("INSERT INTO runs (plan_id, task_id, worker, cost_usd) VALUES (?, '1.1', 'w', 19.0)", (other,))
    conn.commit()                     # 95% of the budget spent

    class DownChat(Chat):
        def send(self, message):
            if "monthly budget" in message:
                raise ChannelError("chat is down")
            super().send(message)

    orch.channel = orch.executor.channel = DownChat()
    orch.cycle()
    delivered = conn.execute("SELECT count(*) FROM events WHERE kind = 'budget.alert'"
                             " AND json_extract(detail, '$.delivered') = 1").fetchone()[0]
    assert delivered == 0
    orch.channel = orch.executor.channel = world["chat"]
    orch.cycle()
    assert any("passed 80% of the $20.00 monthly budget" in m for m in world["chat"].sent)


# review round 3 (CodeRabbit on #16)


def test_only_one_orchestrator_per_ledger(tmp_path):
    from ceo.run import acquire_lock

    ledger = tmp_path / "ledger.db"
    first = acquire_lock(ledger)
    try:
        with pytest.raises(SystemExit, match="another orchestrator is running"):
            acquire_lock(ledger)
    finally:
        first.close()
    acquire_lock(ledger).close()  # free again once the first one is gone


def test_second_orchestrator_process_refuses_to_start(tmp_path):
    import os
    import subprocess
    import sys

    from ceo.run import acquire_lock

    ledger = tmp_path / "ledger.db"
    held = acquire_lock(ledger)
    try:
        env = {**os.environ, "CEO_LEDGER": str(ledger), "CEO_PLAN_REPO": "o/r",
               "CEO_PLAN_REPO_DIR": str(tmp_path), "CEO_WORK_ROOT": str(tmp_path)}
        result = subprocess.run([sys.executable, "-m", "ceo.run", "once"], env=env,
                                capture_output=True, text=True, timeout=60)
        assert result.returncode != 0 and "another orchestrator is running" in result.stderr
    finally:
        held.close()


def test_budget_alerts_go_out_even_when_no_task_is_ready(world):
    orch, conn = world["orch"], world["conn"]
    orch.cycle()
    orch.cycle()
    orch.cycle()                                   # plan completed; nothing ready from now on
    conn.execute("UPDATE runs SET cost_usd = 17.0")
    conn.commit()                                  # the last task crossed 80%
    orch.cycle()
    assert any("passed 80% of the $20.00 monthly budget" in m for m in world["chat"].sent)


def test_re_approval_reruns_completed_tasks_in_the_loop(world):
    orch, conn, work = world["orch"], world["conn"], world["work"]
    orch.cycle()
    orch.cycle()                                   # 1.1 and 1.2 completed
    # The engineer changes the plan (README only, so no task definition changes)
    # and merges it: approved again at a commit the branch isn't built on.
    git(work, "checkout", "-q", "-b", "tweak", "main")
    (work / "openspec" / "changes" / "greet" / "proposal.md").write_text("# tweak\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "tweak plan")
    git(work, "checkout", "-q", "main")
    git(work, "merge", "-q", "--no-ff", "-m", "Merge tweak", "tweak")
    git(work, "push", "-q", "origin", "main")
    merge = git(work, "rev-parse", "HEAD")
    world["api"].routes[("GET", f"/repos/{REPO}/commits/")] = (200, [
        {"number": 3, "merged_at": "t", "merge_commit_sha": merge, "base": {"ref": "main"}}])
    world["api"].routes[("GET", f"/repos/{REPO}/pulls/3")] = (200, {"merged_by": {"login": "driessamyn"}})
    log = orch.cycle()
    assert "greet: re-approved; completed tasks will run again" in log
    assert "greet: task 1.1 -> completed" in log
    assert "greet: task 1.2 -> completed" in orch.cycle()
    tip = git(world["ceo"], "rev-parse", "ceo/greet/integration")
    assert git(world["ceo"], "merge-base", "--is-ancestor", merge, tip) == ""  # built on the new plan


def test_an_undelivered_approval_question_is_sent_again(world):
    from ceo.notify import ChannelError

    world["api"].routes[("GET", f"/repos/{REPO}/pulls/1")] = (200, {"merged_by": {"login": "someone-else"}})
    orch, conn = world["orch"], world["conn"]

    class DownChat(Chat):
        def send(self, message):
            raise ChannelError("chat is down")

    orch.channel = orch.executor.channel = DownChat()
    orch.cycle()                                   # the question is recorded, but not delivered
    assert conn.execute("SELECT count(*) FROM questions").fetchone()[0] == 1
    orch.channel = orch.executor.channel = world["chat"]
    orch.cycle()                                   # sent again: same question, not a new one
    asks = [m for m in world["chat"].sent if "Approval needed (plan_approval)" in m]
    assert len(asks) == 1 and "Reply: Q1 " in asks[0]
    assert conn.execute("SELECT count(*) FROM questions").fetchone()[0] == 1
    orch.cycle()
    assert len([m for m in world["chat"].sent if "Approval needed (plan_approval)" in m]) == 1  # once delivered


def test_a_task_changed_after_it_ran_gets_a_decision_route(world):
    orch, conn, work = world["orch"], world["conn"], world["work"]
    orch.cycle()
    orch.cycle()                                   # 1.1 and 1.2 completed
    # The engineer changes task 1.2's definition and merges it.
    git(work, "checkout", "-q", "-b", "change-1.2", "main")
    tasks_md = work / "openspec" / "changes" / "greet" / "tasks.md"
    tasks_md.write_text(tasks_md.read_text().replace("Write bye.txt after hello", "Write bye.txt politely"))
    git(work, "commit", "-qam", "change 1.2")
    git(work, "checkout", "-q", "main")
    git(work, "merge", "-q", "--no-ff", "-m", "Merge change-1.2", "change-1.2")
    git(work, "push", "-q", "origin", "main")
    merge = git(work, "rev-parse", "HEAD")
    world["api"].routes[("GET", f"/repos/{REPO}/commits/")] = (200, [
        {"number": 4, "merged_at": "t", "merge_commit_sha": merge, "base": {"ref": "main"}}])
    world["api"].routes[("GET", f"/repos/{REPO}/pulls/4")] = (200, {"merged_by": {"login": "driessamyn"}})
    log = orch.cycle()
    assert "greet: task 1.2 is blocked; asked the engineer" in log
    assert any("Approval needed (stale_evidence)" in m for m in world["chat"].sent)
    gate = conn.execute("SELECT id FROM gates WHERE kind = 'stale_evidence'").fetchone()[0]
    orch.cycle()
    assert conn.execute("SELECT count(*) FROM gates WHERE kind = 'stale_evidence'").fetchone()[0] == 1  # once
    decide_gate(conn, gate, "approved", route="chat", identity=ME, engineer=ENGINEER)
    log = orch.cycle()
    assert "greet: task 1.2 -> completed" in log   # ran again under its new definition


def test_an_undelivered_task_gate_question_is_sent_again(world):
    # A task gate (here: high blast radius) asked while chat was down.
    from ceo.notify import ChannelError

    orch, conn, work = world["orch"], world["conn"], world["work"]
    yaml_path = work / "openspec" / "changes" / "greet" / "ceo.yaml"
    yaml_path.write_text(yaml_path.read_text().replace('"1.1": {depends_on: [], blast_radius: low',
                                                       '"1.1": {depends_on: [], blast_radius: high'))
    git(work, "commit", "-qam", "1.1 is high radius")
    git(work, "push", "-q", "origin", "main")
    merge = git(work, "rev-parse", "HEAD")
    world["api"].routes[("GET", f"/repos/{REPO}/commits/")] = (200, [
        {"number": 5, "merged_at": "t", "merge_commit_sha": merge, "base": {"ref": "main"}}])
    world["api"].routes[("GET", f"/repos/{REPO}/pulls/5")] = (200, {"merged_by": {"login": "driessamyn"}})

    class DownChat(Chat):
        def send(self, message):
            raise ChannelError("chat is down")

    orch.channel = orch.executor.channel = DownChat()
    assert "greet: task 1.1 -> gate:high_radius" in orch.cycle()
    orch.channel = orch.executor.channel = world["chat"]
    log = orch.cycle()
    assert any(line.startswith("greet: re-sent Q") for line in log)
    assert sum("Approval needed (high_radius)" in m for m in world["chat"].sent) == 1
    orch.cycle()
    assert sum("Approval needed (high_radius)" in m for m in world["chat"].sent) == 1  # not again


def test_a_task_gate_without_a_question_gets_one(world):
    # A crash between opening a gate and recording its question leaves the
    # gate open with nothing asked; the next cycle asks.
    from ceo.gates import open_gate

    orch, conn = world["orch"], world["conn"]
    orch.cycle()                                   # plan approved, 1.1 completed
    plan_id = conn.execute("SELECT id FROM plans WHERE change = 'greet'").fetchone()[0]
    open_gate(conn, plan_id, "high_radius", {"task": "1.2"}, task_id="1.2")
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = '1.2'")
    conn.commit()
    log = orch.cycle()
    assert any(line.startswith("greet: asked Q") for line in log)
    asks = [m for m in world["chat"].sent if "Approval needed (high_radius)" in m]
    assert len(asks) == 1 and "task 1.2" in asks[0]
    orch.cycle()
    assert sum("Approval needed (high_radius)" in m for m in world["chat"].sent) == 1  # once


def test_recovery_waits_until_the_earlier_worker_is_gone(world):
    # The orchestrator died mid-task: its worker may still be running. The
    # task is reset only once no worker process is left.
    orch, conn = world["orch"], world["conn"]
    orch.cycle()
    # 1.2 was running when CEO died; 1.1 is ready again (nothing must start
    # while the earlier worker may still be running).
    conn.execute("UPDATE tasks SET status = CASE id WHEN '1.2' THEN 'running' ELSE 'pending' END")
    conn.commit()

    class StubbornSandbox(Sandbox):
        def stop_all(self):
            return False

    real = orch.executor.check_sandbox
    orch.executor.check_sandbox = StubbornSandbox(user="ceo-worker")
    log = orch.cycle()
    assert any("earlier worker" in line for line in log)
    assert statuses(conn)["1.2"] == "running" and world["worker"].done == ["1.1"]  # nothing dispatched
    orch.executor.check_sandbox = real
    log = orch.cycle()
    assert "recovered interrupted task 1.2" in log and "greet: task 1.1 -> completed" in log


# publishing a completed plan is its own step (task 3.1, D3)


def plan_row(conn):
    return conn.execute("SELECT * FROM plans WHERE change = 'greet'").fetchone()


def event_details(conn, kind):
    return [
        json.loads(row[0]) if row[0] else {}
        for row in conn.execute("SELECT detail FROM events WHERE kind = ? ORDER BY id", (kind,))
    ]


def run_to_completion(orch):
    for _ in range(3):
        orch.cycle()


def test_a_completed_plan_is_published_after_its_announcement(world):
    orch, conn = world["orch"], world["conn"]
    run_to_completion(orch)
    plan = plan_row(conn)
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'plan.completed'").fetchone()[0] == 1

    publisher = FakePublisher()
    orch.publisher = publisher
    log = orch.cycle()
    assert publisher.calls == [plan["id"]]
    assert any(line.startswith("greet: published ") for line in log)

    done = event_details(conn, "publish.done")
    assert len(done) == 1
    assert done[0]["approved_sha"] == plan["approved_sha"]
    assert done[0]["url"] == publisher.url

    orch.cycle()
    assert publisher.calls == [plan["id"]]
    assert len(event_details(conn, "publish.done")) == 1


def test_the_none_publisher_skips_once_and_a_later_publisher_still_publishes(world):
    from ceo.publish import NonePublisher

    orch, conn = world["orch"], world["conn"]
    run_to_completion(orch)
    plan = plan_row(conn)
    orch.publisher = NonePublisher()

    orch.cycle()
    assert len(event_details(conn, "publish.skipped")) == 1
    orch.cycle()
    assert len(event_details(conn, "publish.skipped")) == 1  # not every cycle

    publisher = FakePublisher()
    orch.publisher = publisher
    orch.cycle()
    assert publisher.calls == [plan["id"]]
    assert len(event_details(conn, "publish.done")) == 1


def test_a_publish_failure_is_retried_and_asked_about_once(world):
    from ceo.publish import PublishError

    orch, conn, chat = world["orch"], world["conn"], world["chat"]
    run_to_completion(orch)
    token = "ghp_publish_secret_do_not_leak"
    publisher = FakePublisher()
    publisher.token = token
    publisher.error = PublishError(f"push denied for {token}")
    orch.publisher = publisher

    log = orch.cycle()
    assert any("publish failed" in line and "will retry" in line for line in log)
    assert publisher.calls == [plan_row(conn)["id"]]
    assert not orch.failed
    assert statuses(conn) == {"1.1": "completed", "1.2": "completed"}
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'plan.completed'").fetchone()[0] == 1

    failed = event_details(conn, "publish.failed")
    assert len(failed) == 1
    assert token not in json.dumps(failed)
    blocked = [m for m in chat.sent if "[CEO] blocked" in m]
    assert len(blocked) == 1 and "push denied" in blocked[0] and token not in blocked[0]

    orch.cycle()  # retried, but the same error isn't asked about again
    assert len(publisher.calls) == 2
    assert len(event_details(conn, "publish.failed")) == 2
    assert len([m for m in chat.sent if "[CEO] blocked" in m]) == 1

    publisher.error = PublishError("a different failure")
    orch.cycle()
    assert len([m for m in chat.sent if "[CEO] blocked" in m]) == 2

    publisher.error = None
    orch.cycle()
    assert len(event_details(conn, "publish.done")) == 1
    assert len(publisher.calls) == 4


def test_a_secret_the_publisher_created_never_reaches_the_ledger_or_chat(world):
    from ceo.publish import PublishError

    orch, conn, chat = world["orch"], world["conn"], world["chat"]
    run_to_completion(orch)
    minted = "ghs_installation_token_do_not_leak"
    jwt = "eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiJ4In0.c2lnbmF0dXJl"
    publisher = FakePublisher()
    publisher.secrets = [jwt, minted]  # no fixed .token: an App creates its own
    publisher.error = PublishError(f"push denied for {minted} (signed {jwt})")
    orch.publisher = publisher

    logged = "\n".join(orch.cycle())
    assert "publish failed" in logged and minted not in logged and jwt not in logged
    recorded = json.dumps([row[0] for row in conn.execute("SELECT detail FROM events")])
    assert minted not in recorded and jwt not in recorded
    blocked = [m for m in chat.sent if "[CEO] blocked" in m]
    assert len(blocked) == 1 and "push denied" in blocked[0]
    assert minted not in blocked[0] and jwt not in blocked[0]


def test_a_failure_while_recording_a_publish_failure_doesnt_leak_its_secrets(world, monkeypatch):
    from ceo.publish import PublishError

    orch, conn = world["orch"], world["conn"]
    run_to_completion(orch)
    minted = "ghs_installation_token_do_not_leak"
    publisher = FakePublisher()
    publisher.secrets = [minted]
    publisher.error = PublishError(f"push denied for {minted}")
    orch.publisher = publisher

    def chat_down(*args):
        raise RuntimeError("recording failed")

    monkeypatch.setattr(orch, "_notify_publish_failed", chat_down)
    orch.cycle()
    errors = [row[0] for row in conn.execute("SELECT detail FROM events WHERE kind = 'cycle.error'")]
    assert errors and "recording failed" in errors[0]
    assert minted not in json.dumps(errors)


# showing the review pull request from the loop (task 3.1, D2/D4/D5)


def test_review_updates_are_skipped_when_nothing_changed(world):
    from ceo.questions import ask_gate

    orch, conn, chat = world["orch"], world["conn"], world["chat"]
    orch.cycle()                                   # 1.1 completed; integration branch exists
    plan = plan_row(conn)
    tip = git(world["ceo"], "rev-parse", "ceo/greet/integration")
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = '1.2'")
    conn.commit()
    definition = conn.execute(
        "SELECT definition_hash FROM tasks WHERE plan_id = ? AND id = '1.2'", (plan["id"],)
    ).fetchone()[0]
    gate = open_gate(
        conn, plan["id"], "high_radius",
        {"task": "1.2", "commit": tip, "approved_sha": plan["approved_sha"],
         "definition_hash": definition}, task_id="1.2",
    )
    ask_gate(conn, chat, gate, "Review the commit.", plan="greet")

    class Tokens:
        uses = 0

        def token(self):
            self.uses += 1
            return "ghp_review_token"

    tokens = Tokens()
    publisher = FakePublisher()
    publisher.credentials = tokens
    orch.publisher = publisher

    log = orch.cycle()
    assert publisher.review_calls == [plan["id"]]
    assert tokens.uses == 1
    assert any("showed review pull request" in line for line in log)
    shown = event_details(conn, "review.shown")
    assert len(shown) == 1
    assert shown[0]["tip"] == tip and shown[0]["open"] == [gate] and shown[0]["decided"] == []
    after = conn.execute("SELECT count(*) FROM events").fetchone()[0]

    for _ in range(3):
        orch.cycle()
    assert publisher.review_calls == [plan["id"]]  # no change: no GitHub call
    assert tokens.uses == 1                        # and no token created
    new = [
        kind for event_id, kind in conn.execute("SELECT id, kind FROM events ORDER BY id")
        if event_id > after and kind != "plan.synced"
    ]
    assert new == []                               # and no new review events


def test_a_failed_review_is_retried_and_the_link_follows_once(world):
    from ceo.publish import PublishError

    orch, conn, chat, work = world["orch"], world["conn"], world["chat"], world["work"]
    yaml_path = work / "openspec" / "changes" / "greet" / "ceo.yaml"
    yaml_path.write_text(yaml_path.read_text().replace('"1.1": {depends_on: [], blast_radius: low',
                                                       '"1.1": {depends_on: [], blast_radius: high'))
    git(work, "commit", "-qam", "1.1 is high radius")
    git(work, "push", "-q", "origin", "main")
    merge = git(work, "rev-parse", "HEAD")
    world["api"].routes[("GET", f"/repos/{REPO}/commits/")] = (200, [
        {"number": 6, "merged_at": "t", "merge_commit_sha": merge, "base": {"ref": "main"}}])
    world["api"].routes[("GET", f"/repos/{REPO}/pulls/6")] = (200, {"merged_by": {"login": "driessamyn"}})

    publisher = FakePublisher()
    publisher.review_error = PublishError("push denied")
    orch.publisher = publisher
    orch.executor.publisher = publisher

    log = orch.cycle()
    assert any("gate:high_radius" in line for line in log)
    assert publisher.review_calls == [plan_row(conn)["id"]]
    assert len(event_details(conn, "review.failed")) == 1
    assert len(event_details(conn, "review.gate_failed")) == 1
    asked = [m for m in chat.sent if "couldn't be updated" in m]
    assert len(asked) == 1 and publisher.url not in asked[0]

    publisher.review_error = None
    log = orch.cycle()
    assert publisher.review_calls == [plan_row(conn)["id"]] * 2
    assert any("showed review pull request" in line for line in log)
    followups = [m for m in chat.sent if publisher.url in m]
    assert len(followups) == 1 and "pull request" in followups[0].lower()
    assert len(event_details(conn, "review.gate_followed")) == 1

    after = conn.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0]
    orch.cycle()
    assert publisher.review_calls == [plan_row(conn)["id"]] * 2
    assert len([m for m in chat.sent if publisher.url in m]) == 1
    new = [
        kind for event_id, kind in conn.execute("SELECT id, kind FROM events ORDER BY id")
        if event_id > after and kind != "plan.synced"
    ]
    assert new == []


def test_a_gate_built_on_older_work_is_told_once(world):
    from ceo.questions import ask_gate

    orch, conn, chat = world["orch"], world["conn"], world["chat"]
    orch.cycle()                                   # 1.1 completed
    plan = plan_row(conn)
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = '1.2'")
    conn.commit()
    # This gate's commit is the approved base; 1.1 has since been integrated.
    older = plan["approved_sha"]
    definition = conn.execute(
        "SELECT definition_hash FROM tasks WHERE plan_id = ? AND id = '1.2'", (plan["id"],)
    ).fetchone()[0]
    gate = open_gate(
        conn, plan["id"], "high_radius",
        {"task": "1.2", "commit": older, "approved_sha": older,
         "definition_hash": definition}, task_id="1.2",
    )
    ask_gate(conn, chat, gate, "Review this commit.", plan="greet")
    publisher = FakePublisher()
    orch.publisher = publisher

    orch.cycle()
    stale = [m for m in chat.sent if "built on older work" in m]
    assert len(stale) == 1 and older in stale[0]
    assert len(event_details(conn, "review.gate_stale")) == 1
    assert publisher.review_calls == [plan["id"]]
    after = conn.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0]

    for _ in range(2):
        orch.cycle()
    assert len([m for m in chat.sent if "built on older work" in m]) == 1
    assert publisher.review_calls == [plan["id"]]
    new = [
        kind for event_id, kind in conn.execute("SELECT id, kind FROM events ORDER BY id")
        if event_id > after and kind != "plan.synced"
    ]
    assert new == []

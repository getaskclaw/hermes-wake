"""A card that can no longer be completed must not be retried forever, and no wake may be lost."""
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

hw = sys.modules["hermes_wake"]
core = hw.core
ORIGIN = {"platform": "telegram", "chat_id": "-100123"}
T0 = 1_800_000_000.0


def result(rc, out="", err=""):
    return SimpleNamespace(returncode=rc, stdout=out, stderr=err)


class FakeRunner:
    """A board that answers with the exact text and exit codes of the real ``hermes kanban``."""

    def __init__(self):
        self.calls, self.cards, self.n = [], {}, 0
        self.override = {}          # action -> callable(task_id) returning a result or raising
        self.noise = ""             # stderr printed ahead of the answer (first run in a fresh home)

    def __call__(self, cmd, **kw):
        assert kw["env"]["HERMES_WAKE_NO_WATCHER"] == "1"
        args = cmd[cmd.index("kanban") + 1:]
        if args[0] == "boards":
            return result(0, "Board 'hermes-wake' created.\n")
        assert args[0] == "--board"
        action, rest = args[2], args[3:]
        self.calls.append((action, rest[0]))
        if action in self.override:
            return self.override[action](rest[0])
        r = getattr(self, "_" + action.replace("-", "_"))(rest)
        r.stderr = self.noise + r.stderr
        return r

    def _create(self, rest):
        self.n += 1
        tid = f"t_{self.n:08x}"
        self.cards[tid] = "blocked"
        return result(0, json.dumps({"id": tid, "status": "blocked"}, indent=2) + "\n")

    def _notify_subscribe(self, rest):
        return result(0, f"Subscribed to {rest[0]}\n")

    def _complete(self, rest):
        tid = rest[0]
        if self.cards.get(tid) not in ("running", "ready", "blocked", "review"):
            return result(1, "", f"cannot complete {tid} (unknown id or terminal state)\n")
        self.cards[tid] = "done"
        return result(0, f"Completed {tid}\n")

    def _show(self, rest):
        tid = rest[0]
        assert rest[1:] == ["--json"]
        if tid not in self.cards:
            return result(1, "", f"no such task: {tid}\n")
        return result(0, json.dumps({"task": {"id": tid, "title": "wake: x", "status": self.cards[tid]},
                                     "latest_summary": None, "parents": [], "children": [], "comments": [],
                                     "events": [], "runs": []}, indent=2) + "\n")

    def count(self, action):
        return sum(a == action for a, _ in self.calls)


@pytest.fixture
def due(tmp_path, monkeypatch):
    """One watch whose work is over (its path has settled), plus helpers."""
    monkeypatch.setattr(core, "PATH_SETTLE_S", 0.0)
    for k in ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_TASK", "HERMES_DELEGATED_CHILD_CONTEXT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "root"))    # a real install always has a board root
    store, runner = core.Store(tmp_path / "w.db"), FakeRunner()
    kb = core.KanbanCLI(board="hermes-wake", hermes=["hermes"], runner=runner)
    f = tmp_path / "out"
    res = core.register_watch(store, kb, "path", str(f), "", ORIGIN, 1e9)   # T0 is in the future
    f.write_text("x")
    log = []
    ns = SimpleNamespace(store=store, runner=runner, kb=kb, wid=res["watch_id"], tid=res["kanban_task"], log=log,
                         db=tmp_path / "w.db",
                         tick=lambda now=T0: core.tick(core.Store(tmp_path / "w.db"), kb, now=now, log=log.append),
                         row=lambda: store.get(res["watch_id"]))
    assert ns.tick() == []          # first sighting
    log.clear()
    return ns


# ---------------------------------------------------------------- the reported loop
@pytest.mark.parametrize("status", ["done", "archived"])
@pytest.mark.parametrize("noise", ["", "hermes: preparing dependencies for this data root\n" * 12], ids=["", "noisy"])
def test_card_already_closed_ends_the_watch(due, status, noise):
    due.runner.cards[due.tid] = status
    due.runner.noise = noise
    for _ in range(5):
        due.tick()
    assert due.runner.count("complete") == 1 and due.runner.count("show") == 1
    row = due.row()
    assert row["state"] == "done"
    assert "appeared" in row["outcome"] and due.tid in row["outcome"] and f"already {status}" in row["outcome"]
    assert due.log == []


def test_complete_succeeded_but_finish_was_not_recorded(due):
    """The incident: the process dies after ``complete``; its lease expires; another one takes over."""
    w = due.store.active(T0)[0]
    assert due.store.claim(due.wid, w["state"], w["claimed_at"], T0)
    due.kb.complete(due.tid, "s", {})                       # succeeded, then the process died
    later = T0 + core.LEASE_S + 1
    due.tick(later)
    for i in range(1, 20):
        due.tick(later + 15 * i)
    assert due.row()["state"] == "done" and due.row()["attempts"] == 0
    assert due.runner.count("complete") == 2


@pytest.mark.parametrize("logged", [True, False])
def test_missing_card_ends_the_watch_with_one_warning(due, caplog, logged):
    del due.runner.cards[due.tid]
    with caplog.at_level("WARNING", logger="hermes_wake"):
        for _ in range(4):
            core.tick(due.store, due.kb, now=T0, log=due.log.append if logged else None)
    assert due.row()["state"] == "done" and "not delivered" in due.row()["outcome"]
    assert due.runner.count("complete") == 1
    warnings = due.log if logged else [r.getMessage() for r in caplog.records]
    assert len(warnings) == 1
    assert "not delivered" in warnings[0] and due.tid in warnings[0] and due.wid in warnings[0]


# ---------------------------------------------------------------- anything uncertain is retried
def raiser(exc):
    def f(tid):
        raise exc
    return f


SHOW_UNKNOWN = {
    "timeout": raiser(subprocess.TimeoutExpired("hermes", 60)),
    "oserror": raiser(OSError("no hermes")),
    "busy": lambda t: result(1, "", "database is locked\n"),
    "no-board": lambda t: result(1, "", "kanban: board 'hermes-wake' does not exist. Create it with "
                                        "`hermes kanban boards create hermes-wake`.\n"),
    "no-table": lambda t: result(1, "", "no such table: tasks\n"),
    "crash-mentions-it": lambda t: result(2, "", f"no such task: {t}\n"),
    "other-id": lambda t: result(1, "", "no such task: t_ffffffff\n"),
    "said-but-rc0": lambda t: result(0, f"no such task: {t}\n"),
    "empty": lambda t: result(0, ""),
    "not-json": lambda t: result(0, "Task done\n"),
    "list": lambda t: result(0, "[]"),
    "null": lambda t: result(0, "null"),
    "no-task": lambda t: result(0, "{}"),
    "task-null": lambda t: result(0, '{"task": null}'),
    "no-status": lambda t: result(0, json.dumps({"task": {"id": t}})),
    "status-null": lambda t: result(0, json.dumps({"task": {"id": t, "status": None}})),
    "status-list": lambda t: result(0, json.dumps({"task": {"id": t, "status": ["done"]}})),
    "wrong-task": lambda t: result(0, json.dumps({"task": {"id": "t_ffffffff", "status": "done"}})),
}


@pytest.mark.parametrize("why", SHOW_UNKNOWN)
def test_unknown_card_state_is_retried_until_it_is_known(due, why):
    due.runner.cards[due.tid] = "done"
    due.runner.override["show"] = SHOW_UNKNOWN[why]
    for i in range(3):
        due.tick()
        assert due.row()["state"] == "pending" and due.row()["attempts"] == i + 1
    assert "unknown id or terminal state" in due.row()["last_error"]
    del due.runner.override["show"]
    due.tick()
    assert due.row()["state"] == "done"


@pytest.mark.parametrize("status", ["blocked", "ready", "running", "review", "triage", "todo", "DONE", "done "])
def test_open_card_is_never_treated_as_completed(due, status):
    due.runner.cards[due.tid] = status
    due.runner.override["complete"] = lambda t: result(1, "", f"cannot complete {t} (unknown id or terminal state)\n")
    due.tick()
    assert due.row()["state"] == "pending" and due.row()["outcome"] is None
    del due.runner.override["complete"]
    due.runner.cards[due.tid] = "blocked"
    assert due.tick() == [due.wid]                          # the wake is still delivered
    assert due.runner.cards[due.tid] == "done"


COMPLETE_FAILS = {
    "busy": lambda t: result(1, "", "database is locked\n"),
    "timeout": raiser(subprocess.TimeoutExpired("hermes", 60)),
    "oserror": raiser(OSError("cannot fork")),
    "live-worker": lambda t: result(1, "", f"cannot complete {t}: a live worker is running it.\n"),
    "parents": lambda t: result(1, "", f"cannot complete {t}: unsatisfied parent dependencies: t_1 (ready)\n"),
    "subagent": lambda t: result(1, "", "kanban: " + core.CHILD_DENIED + " contexts cannot mutate Kanban tasks\n"),
}


@pytest.mark.parametrize("why", COMPLETE_FAILS)
def test_other_failures_are_retried_without_looking_at_the_card(due, why):
    due.runner.cards[due.tid] = "done"                      # would end the watch if it were looked at
    due.runner.override["complete"] = COMPLETE_FAILS[why]
    for i in range(3):
        due.tick()
        assert due.row()["state"] == "pending" and due.row()["attempts"] == i + 1
    assert due.runner.count("show") == 0
    del due.runner.override["complete"]
    due.runner.cards[due.tid] = "blocked"
    assert due.tick() == [due.wid]


# ---------------------------------------------------------------- "missing" must mean missing here
@pytest.mark.parametrize("var,val", [("HERMES_KANBAN_DB", "/elsewhere/kanban.db"), ("HERMES_KANBAN_TASK", "t_1"),
                                     ("HERMES_DELEGATED_CHILD_CONTEXT", "1"), ("HERMES_KANBAN_HOME", "/elsewhere")])
def test_missing_is_not_believed_in_a_process_that_sees_another_board(due, monkeypatch, var, val):
    """A dispatched worker is pinned to its own board file: there every wake card looks missing."""
    card = due.runner.cards.pop(due.tid)
    monkeypatch.setenv(var, val)
    due.tick()
    assert due.row()["state"] == "pending"
    monkeypatch.delenv(var)
    due.runner.cards[due.tid] = card
    assert due.tick() == [due.wid]


def test_missing_is_not_believed_after_the_board_setting_changed(due):
    del due.runner.cards[due.tid]
    due.kb.board = "renamed"
    due.tick()
    assert due.row()["state"] == "pending"
    due.kb.board = "hermes-wake"
    due.tick()
    assert due.row()["state"] == "done"


def test_watch_saved_by_an_older_version_is_handled(due):
    """No board recorded: the card may be on any board, so "missing" on this one proves nothing."""
    with due.store._conn() as c:
        extra = json.loads(c.execute("SELECT extra FROM watches").fetchone()[0])
        c.execute("UPDATE watches SET extra=?", (json.dumps({k: extra[k] for k in ("path_initial", "path_seen")}),))
    del due.runner.cards[due.tid]
    due.tick()
    assert due.row()["state"] == "pending" and due.row()["outcome"] is None


def edit_extra(due, drop=(), **values):
    with due.store._conn() as c:
        extra = json.loads(c.execute("SELECT extra FROM watches").fetchone()[0])
        extra = {**{k: v for k, v in extra.items() if k not in drop}, **values}
        c.execute("UPDATE watches SET extra=?", (json.dumps(extra),))


UNRECORDED = [("board",), ("board_home",), ("board", "board_home")]


@pytest.mark.parametrize("drop", UNRECORDED, ids="+".join)
def test_old_watch_survives_a_changed_board_setting(due, monkeypatch, drop):
    """The card is still blocked on the board it was created on; only what this process reads moved."""
    edit_extra(due, drop=drop)
    home = core.board_home()
    card = due.runner.cards.pop(due.tid)                    # what the board we now read answers
    if "board" in drop:
        due.kb.board = "renamed"
    if "board_home" in drop:
        monkeypatch.setenv("HERMES_KANBAN_HOME", "/elsewhere")
    for i in range(5):
        assert due.tick() == []
        row = due.row()
        assert (row["state"], row["claimed_at"], row["outcome"], row["attempts"]) == ("pending", None, None, i + 1)
    assert due.runner.count("show") == 5 and "unknown id or terminal state" in due.row()["last_error"]
    assert not any("not delivered" in m for m in due.log)
    due.kb.board = "hermes-wake"
    monkeypatch.setenv("HERMES_KANBAN_HOME", home)
    due.runner.cards[due.tid] = card
    assert due.tick() == [due.wid] and due.runner.cards[due.tid] == "done"
    assert due.row()["outcome"].endswith("bytes)")          # delivered, not merely closed
    n = due.runner.count("complete")
    assert due.tick() == [] and due.runner.count("complete") == n


@pytest.mark.parametrize("value", [None, "", 0, 1, True, ["hermes-wake"], {}], ids=repr)
@pytest.mark.parametrize("field", ["board", "board_home"])
def test_missing_is_not_believed_when_the_recorded_board_is_not_a_name(due, monkeypatch, field, value):
    """Not even if the current one is the very same non-name (no Hermes root found: both are "")."""
    edit_extra(due, **{field: value})
    if field == "board":
        due.kb.board = value
    else:
        monkeypatch.setattr(core, "board_home", lambda: value)
    del due.runner.cards[due.tid]
    due.tick()
    assert due.row()["state"] == "pending" and due.row()["attempts"] == 1
    assert due.runner.count("show") == 1


@pytest.mark.parametrize("status", ["done", "archived"])
@pytest.mark.parametrize("drop", UNRECORDED, ids="+".join)
def test_old_watch_still_ends_when_its_card_is_closed(due, drop, status):
    edit_extra(due, drop=drop)
    due.runner.cards[due.tid] = status
    assert due.tick() == [due.wid]
    assert due.row()["state"] == "done" and f"already {status}" in due.row()["outcome"]
    assert due.runner.count("complete") == 1 and due.log == []


# ---------------------------------------------------------------- finish / release touch only our own claim
def during_complete(due, action, fail):
    """Run ``action`` while this tick is inside ``complete``, then let it succeed or fail."""
    def complete(tid):
        action()
        return result(1, "", "database is locked\n") if fail else result(0, f"Completed {tid}\n")
    due.runner.override["complete"] = complete


def other_process_takes_over(due):
    now = T0 + core.LEASE_S + 1
    w, = core.Store(due.db).active(now)
    assert core.Store(due.db).claim(due.wid, w["state"], w["claimed_at"], now)
    return now


@pytest.mark.parametrize("fail", [True, False], ids=["release", "finish"])
def test_late_process_does_not_touch_another_ones_claim(due, fail):
    during_complete(due, lambda: other_process_takes_over(due), fail)
    assert due.tick() == []
    row = due.row()
    assert row["state"] == "claimed" and row["claimed_at"] == T0 + core.LEASE_S + 1
    assert row["outcome"] is None and row["attempts"] == 0


@pytest.mark.parametrize("fail", [True, False], ids=["release", "finish"])
def test_late_process_does_not_reopen_or_rewrite_a_finished_watch(due, fail):
    def finished_elsewhere():
        now = other_process_takes_over(due)
        core.Store(due.db).finish(due.wid, "finished elsewhere", now)
    during_complete(due, finished_elsewhere, fail)
    assert due.tick() == []
    assert (due.row()["state"], due.row()["outcome"]) == ("done", "finished elsewhere")


@pytest.mark.parametrize("fail", [True, False], ids=["release", "finish"])
def test_late_process_does_not_revive_a_cancelled_watch(due, fail):
    def cancelled_by_user():
        now = other_process_takes_over(due)
        core.Store(due.db).release(due.wid, "busy", now)
        assert core.Store(due.db).cancel(due.wid)
    during_complete(due, cancelled_by_user, fail)
    assert due.tick() == []
    assert (due.row()["state"], due.row()["outcome"]) == ("done", "cancelled")
    assert due.tick() == []


def test_late_missing_verdict_warns_nobody_about_a_row_it_no_longer_owns(due):
    del due.runner.cards[due.tid]
    real = due.runner._show

    def show(tid):
        del due.runner.override["show"]
        other_process_takes_over(due)
        return real([tid, "--json"])
    due.runner.override["show"] = show
    assert due.tick() == []
    assert due.row()["state"] == "claimed" and not any("not delivered" in m for m in due.log)


@pytest.mark.parametrize("state", ["pending", "done"])
def test_finish_and_release_need_a_claimed_row(due, state):
    if state == "done":
        assert due.store.cancel(due.wid)
    before = due.row()
    assert not due.store.finish(due.wid, "x") and not due.store.release(due.wid, "x")
    assert not due.store.finish(due.wid, "x", T0) and not due.store.release(due.wid, "x", T0)
    assert due.row() == before


def test_release_of_our_own_claim_still_returns_it_to_pending(due):
    assert due.store.claim(due.wid, "pending", None, T0)
    assert not due.store.release(due.wid, "x", T0 + 1)      # not our claim
    assert due.store.release(due.wid, "x", T0)
    assert due.row()["state"] == "pending" and due.row()["claimed_at"] is None and due.row()["attempts"] == 1

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import sys as _s
hw = _s.modules["hermes_wake"]

core = hw.core

ORIGIN = {"platform": "telegram", "chat_id": "-100123", "thread_id": "77", "chat_type": "group",
          "user_id": "42", "session_key": "agent:main:telegram:group:-100123:77"}


class FakeRunner:
    """Records hermes kanban calls; answers like the real CLI."""

    def __init__(self, fail_complete=0, child=False):
        self.calls, self.fail_complete, self.child, self.n = [], fail_complete, child, 0

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        assert kw.get("env", {}).get("HERMES_WAKE_NO_WATCHER") == "1"
        if self.child:
            return SimpleNamespace(returncode=1, stdout="",
                                   stderr="kanban: delegate_task child contexts cannot mutate Kanban tasks via the CLI")
        if "create" in cmd and "boards" not in cmd:
            self.n += 1
            return SimpleNamespace(returncode=0, stdout=json.dumps({"id": f"t_{self.n}"}), stderr="")
        if "complete" in cmd and self.fail_complete:
            self.fail_complete -= 1
            return SimpleNamespace(returncode=1, stdout="", stderr="db locked")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def actions(self):
        return [c[c.index("kanban") + (3 if "--board" in c else 1)] for c in self.calls]


DEFAULT_SETTLE_S = core.PATH_SETTLE_S


@pytest.fixture
def _tick_count_settle(monkeypatch):
    """Opt-in: tests written for the tick-count rule (two matching sightings) run with a 0 s
    window so back-to-back ticks still exercise that rule. Everything else runs with the real
    default and drives ``now`` explicitly (no sleeps)."""
    monkeypatch.setattr(core, "PATH_SETTLE_S", 0.0)


tick_count_rule = pytest.mark.usefixtures("_tick_count_settle")


@pytest.fixture
def env(tmp_path):
    store = core.Store(tmp_path / "w.db")
    runner = FakeRunner()
    kb = core.KanbanCLI(board="hermes-wake", hermes=["hermes"], runner=runner)
    return store, kb, runner, tmp_path


def test_subscribe_args_carry_full_origin():
    a = core.subscribe_args("t_1", ORIGIN)
    assert a[:6] == ["notify-subscribe", "t_1", "--platform", "telegram", "--chat-id", "-100123"]
    assert a[a.index("--delivery-mode") + 1] == "wake"
    assert a[a.index("--thread-id") + 1] == "77"
    assert a[a.index("--chat-type") + 1] == "group"
    assert "--chat-type" not in core.subscribe_args("t", {**ORIGIN, "chat_type": "weird"})


def test_origin_capture_and_wakeable():
    envmap = {"HERMES_SESSION_PLATFORM": "telegram", "HERMES_SESSION_CHAT_ID": " 5 "}
    o = core.capture_origin(lambda n, d="": envmap.get(n, d))
    assert o == {"platform": "telegram", "chat_id": "5"}
    assert core.origin_is_wakeable(o)
    assert not core.origin_is_wakeable({"platform": "cli", "chat_id": "x"})
    assert not core.origin_is_wakeable({"platform": "telegram"})


@tick_count_rule
def test_path_watch_full_cycle_is_idempotent(env):
    store, kb, runner, tmp = env
    target = tmp / "out.md"
    res = core.register_watch(store, kb, "path", str(target), "summarise", ORIGIN, 3600)
    assert res["kanban_task"] == "t_1"
    assert runner.actions() == ["boards", "create", "notify-subscribe"]
    create = runner.calls[1]
    assert create[create.index("--initial-status") + 1] == "blocked"
    assert "--assignee" not in create
    assert core.tick(store, kb) == []
    target.write_text("done")
    assert core.tick(store, kb) == []          # first sighting: wait for size to settle
    assert core.tick(store, kb) == [res["watch_id"]]
    comp = runner.calls[-1]
    assert comp[comp.index("kanban") + 3:comp.index("kanban") + 5] == ["complete", "t_1"]
    assert "summarise" in comp[comp.index("--summary") + 1]
    # second tick and a "restarted process" with a fresh Store object: no duplicate
    assert core.tick(store, kb) == []
    assert core.tick(core.Store(tmp / "w.db"), kb) == []
    assert runner.actions().count("complete") == 1


def test_concurrent_claim_only_one_wins(env):
    store, kb, runner, tmp = env
    (tmp / "f").write_text("x")
    core.register_watch(store, kb, "path", str(tmp / "f"), "", ORIGIN, 3600)
    w = store.active()[0]
    assert store.claim(w["id"], "pending", None)
    assert not store.claim(w["id"], "pending", None)


@tick_count_rule
def test_failed_complete_is_retried(env):
    store, kb, runner, tmp = env
    runner.fail_complete = 1
    core.register_watch(store, kb, "path", str(tmp / "f"), "", ORIGIN, 3600)
    (tmp / "f").write_text("x")
    assert core.tick(store, kb) == []
    assert core.tick(store, kb) == []
    assert store.list()[0]["last_error"]
    assert len(core.tick(store, kb)) == 1
    assert runner.actions().count("complete") == 2


@tick_count_rule
def test_stale_claim_is_recovered(env):
    store, kb, runner, tmp = env
    core.register_watch(store, kb, "path", str(tmp / "f"), "", ORIGIN, 3600)
    (tmp / "f").write_text("x")
    assert core.tick(store, kb) == []
    w = store.active()[0]
    store.claim(w["id"], "pending", None, now=time.time() - core.LEASE_S - 10)
    assert len(core.tick(store, kb)) == 1


def test_pid_watch(env):
    store, kb, runner, tmp = env
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        core.register_watch(store, kb, "pid", str(p.pid), "", ORIGIN, 3600)
        assert core.tick(store, kb) == []
    finally:
        p.kill(); p.wait()
    assert len(core.tick(store, kb)) == 1


def test_pid_reuse_detected(env):
    store, kb, runner, tmp = env
    w = {"kind": "pid", "target": str(os.getpid()), "pid_start": "0", "created_at": time.time(),
         "max_wait_s": 3600}
    assert "exited" in core.check(w)


def test_unit_states():
    def mk(props):
        return lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="\n".join(f"{k}={v}" for k, v in props.items()))
    w = {"kind": "unit", "target": "x.service", "created_at": time.time(), "max_wait_s": 3600}
    assert core.check(w, mk({"LoadState": "loaded", "ActiveState": "active"})) is None
    assert "failed" in core.check(w, mk({"LoadState": "loaded", "ActiveState": "failed", "Result": "exit-code"}))
    assert "unloaded" in core.check(w, mk({"LoadState": "not-found", "ActiveState": "inactive"}))
    with pytest.raises(ValueError):
        core.validate_target("unit", "gone.service", mk({"LoadState": "not-found"}))


def test_timeout_wakes_anyway(tmp_path):
    w = {"kind": "path", "target": str(tmp_path / "never"), "created_at": time.time() - 100, "max_wait_s": 60}
    assert "gave up" in core.check(w)


def test_bad_targets(env):
    store, kb, runner, tmp = env
    for kind, t in (("pid", "abc"), ("path", "rel/path"), ("pid", "999999999")):
        with pytest.raises(ValueError):
            core.register_watch(store, kb, kind, t, "", ORIGIN, 60)
    assert store.list(include_done=True) == [] and runner.calls == []


def test_subagent_rejected_cleanly(env, monkeypatch, tmp_path):
    store, _, _, tmp = env
    kb = core.KanbanCLI(hermes=["hermes"], runner=FakeRunner(child=True))
    with pytest.raises(core.SubagentError):
        core.register_watch(store, kb, "path", str(tmp / "x"), "", ORIGIN, 60)
    assert store.list(include_done=True) == []
    # tool-level message
    monkeypatch.setattr(hw, "_kanban", lambda: kb)
    monkeypatch.setattr(hw, "_store", lambda: store)
    monkeypatch.setattr(hw, "_getenv", lambda n, d="": {"HERMES_SESSION_PLATFORM": "telegram",
                                                       "HERMES_SESSION_CHAT_ID": "1"}.get(n, d))
    out = json.loads(hw.wake_me_when({"path": str(tmp / "x")}))
    assert not out["ok"] and "top-level agent" in out["error"]


def test_tool_happy_path_and_guards(env, monkeypatch):
    store, kb, runner, tmp = env
    monkeypatch.setattr(hw, "_kanban", lambda: kb)
    monkeypatch.setattr(hw, "_store", lambda: store)
    monkeypatch.setattr(hw._watcher, "start", lambda: None)
    monkeypatch.setattr(hw, "_getenv", lambda n, d="": {})
    assert "no messaging-gateway origin" in json.loads(hw.wake_me_when({"path": "/x"}))["error"]
    envmap = {"HERMES_SESSION_PLATFORM": "telegram", "HERMES_SESSION_CHAT_ID": "-100", "HERMES_SESSION_THREAD_ID": "9"}
    monkeypatch.setattr(hw, "_getenv", lambda n, d="": envmap.get(n, d))
    assert "exactly one" in json.loads(hw.wake_me_when({"path": "/x", "pid": 1}))["error"]
    out = json.loads(hw.wake_me_when({"path": str(tmp / "r.md"), "note": "n"}))
    assert out["ok"] and out["kanban_task"] == "t_1"
    lst = json.loads(hw.wake_list({}))["watches"]
    assert len(lst) == 1 and lst[0]["note"] == "n"
    assert json.loads(hw.wake_list({"cancel": lst[0]["id"]}))["ok"]
    assert json.loads(hw.wake_list({}))["watches"] == []


@pytest.mark.parametrize("cmd,hint", [
    ("systemd-run --user --unit=job sleep 99", True),
    ("nohup ./long.sh > log 2>&1 &", True),
    ("./x.sh &", True),
    ("setsid foo", True),
    ("ls -la", False),
    ("echo nohup", False),
    ("a && b", False),
])
def test_terminal_hint(cmd, hint):
    out = hw.terminal_hint(command=cmd, output="ok\n", returncode=0)
    assert (out is not None) == hint
    if hint:
        assert out.startswith("ok") and "wake_me_when" in out


def test_terminal_hint_skips_background_polls():
    assert hw.terminal_hint(command="nohup x &", output="", returncode=None) is None


def test_register_uses_public_ctx(monkeypatch):
    monkeypatch.setenv("HERMES_WAKE_NO_WATCHER", "1")
    seen = {"tools": [], "hooks": []}
    ctx = SimpleNamespace(
        get_config=lambda k, default=None: default,
        register_tool=lambda **kw: seen["tools"].append(kw["name"]),
        register_hook=lambda name, fn: seen["hooks"].append(name))
    hw.register(ctx)
    assert seen == {"tools": ["wake_me_when", "wake_list"], "hooks": ["transform_terminal_output"]}


@tick_count_rule
def test_watcher_thread_ticks(env, monkeypatch):
    store, kb, runner, tmp = env
    core.register_watch(store, kb, "path", str(tmp / "f"), "", ORIGIN, 3600)
    (tmp / "f").write_text("x")
    w = core.Watcher(lambda: store, lambda: kb, interval=0.05)
    w.start(); w.start()
    deadline = time.time() + 5
    while time.time() < deadline and "complete" not in runner.actions():
        time.sleep(0.05)
    w.stop()
    assert runner.actions().count("complete") == 1


# ---------------------------------------------------------------- hardening: unit unknown states
def _sysctl(rc=0, out="", exc=None):
    def run(cmd, **kw):
        if exc:
            raise exc
        return SimpleNamespace(returncode=rc, stdout=out, stderr="")
    return run


@pytest.mark.parametrize("runner", [
    _sysctl(exc=OSError("no systemctl")),
    _sysctl(exc=subprocess.TimeoutExpired("systemctl", 20)),
    _sysctl(rc=1, out=""),
    _sysctl(rc=0, out=""),
    _sysctl(rc=1, out="LoadState=not-found\n"),   # failed call: output not trusted
])
def test_unit_unknown_keeps_watching(runner):
    w = {"kind": "unit", "target": "x.service", "created_at": time.time(), "max_wait_s": 3600}
    assert core.unit_state("x.service", runner) is None
    assert core.check(w, runner) is None
    with pytest.raises(ValueError, match="could not query"):
        core.validate_target("unit", "x.service", runner)


def test_unit_unknown_logs_once(caplog):
    core._warned_units.discard("y.service")
    with caplog.at_level("WARNING", logger="hermes_wake"):
        for _ in range(3):
            core.unit_state("y.service", _sysctl(exc=OSError("boom")))
    assert sum("y.service" in r.message for r in caplog.records) == 1


def test_unit_user_fails_system_answers():
    calls = []
    def run(cmd, **kw):
        calls.append(cmd)
        if "--user" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="no bus")
        return SimpleNamespace(returncode=0, stdout="LoadState=loaded\nActiveState=inactive\nResult=success\n")
    w = {"kind": "unit", "target": "x.service", "created_at": time.time(), "max_wait_s": 3600}
    assert "inactive" in core.check(w, run)


def test_unit_unknown_tick_does_not_complete(env):
    store, kb, runner, tmp = env
    ok = _sysctl(out="LoadState=loaded\nActiveState=active\n")
    core.register_watch(store, kb, "unit", "x.service", "", ORIGIN, 3600, runner=ok)
    assert core.tick(store, kb, runner=_sysctl(exc=subprocess.TimeoutExpired("s", 20))) == []
    assert "complete" not in runner.actions()


# ---------------------------------------------------------------- hardening: path freshness
@tick_count_rule
def test_stale_preexisting_path_does_not_fire(env):
    store, kb, runner, tmp = env
    f = tmp / "old.md"
    f.write_text("stale report")
    core.register_watch(store, kb, "path", str(f), "", ORIGIN, 3600)
    for _ in range(3):
        assert core.tick(store, kb) == []
    st = os.stat(f)
    f.write_text("fresh report!")
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert core.tick(store, kb) == []
    assert len(core.tick(store, kb)) == 1


@tick_count_rule
def test_path_waits_for_size_to_settle(env):
    store, kb, runner, tmp = env
    f = tmp / "grow.log"
    core.register_watch(store, kb, "path", str(f), "", ORIGIN, 3600)
    f.write_text("a")
    assert core.tick(store, kb) == []
    f.write_text("abc")                     # still being written
    assert core.tick(store, kb) == []
    assert len(core.tick(store, kb)) == 1   # unchanged across two ticks
    assert "appeared (3 bytes)" in store.list(include_done=True)[0]["outcome"]


def test_path_removed_resets(tmp_path):
    f = tmp_path / "f"
    w = {"kind": "path", "target": str(f), "path_initial": None, "created_at": time.time(), "max_wait_s": 3600}
    f.write_text("x")
    assert core.check(w) is None and w["path_seen"]
    f.unlink()
    assert core.check(w) is None and "path_seen" not in w


# ---------------------------------------------------------------- hardening: wake_list scoping
def _as_chat(monkeypatch, chat, thread=""):
    m = {"HERMES_SESSION_PLATFORM": "telegram", "HERMES_SESSION_CHAT_ID": chat, "HERMES_SESSION_THREAD_ID": thread}
    monkeypatch.setattr(hw, "_getenv", lambda n, d="": m.get(n, d))


# Must stay: with the real 30 s window no tick below could complete anything; the last assert would be vacuous.
@tick_count_rule
def test_wake_list_scoped_and_cancel_archives(env, monkeypatch):
    store, kb, runner, tmp = env
    monkeypatch.setattr(hw, "_kanban", lambda: kb)
    monkeypatch.setattr(hw, "_store", lambda: store)
    monkeypatch.setattr(hw._watcher, "start", lambda: None)
    _as_chat(monkeypatch, "-100", "9")
    a = json.loads(hw.wake_me_when({"path": str(tmp / "a")}))
    _as_chat(monkeypatch, "-100", "10")       # other topic, same group
    b = json.loads(hw.wake_me_when({"path": str(tmp / "b")}))
    _as_chat(monkeypatch, "-200")
    assert json.loads(hw.wake_list({}))["watches"] == []
    out = json.loads(hw.wake_list({"cancel": a["watch_id"]}))
    assert not out["ok"]                         # cannot cancel another chat's watch
    _as_chat(monkeypatch, "-100", "10")
    assert [w["id"] for w in json.loads(hw.wake_list({}))["watches"]] == [b["watch_id"]]
    out = json.loads(hw.wake_list({"cancel": b["watch_id"]}))
    assert out["ok"] and out["kanban_cleanup"] == ["notify-unsubscribe", "archive"]
    unsub = [c for c in runner.calls if "notify-unsubscribe" in c][0]
    assert unsub[unsub.index("--thread-id") + 1] == "10" and b["kanban_task"] in unsub
    arch = [c for c in runner.calls if "archive" in c][0]
    assert arch[-1] == b["kanban_task"]
    assert json.loads(hw.wake_list({}))["watches"] == []
    _as_chat(monkeypatch, "-100", "9")
    assert [w["id"] for w in json.loads(hw.wake_list({}))["watches"]] == [a["watch_id"]]
    # a cancelled watch is never completed
    (tmp / "b").write_text("x"); core.tick(store, kb); core.tick(store, kb)
    assert not [c for c in runner.calls if "complete" in c and b["kanban_task"] in c]


def test_wake_list_requires_origin(monkeypatch):
    monkeypatch.setattr(hw, "_getenv", lambda n, d="": d)
    assert not json.loads(hw.wake_list({}))["ok"]


def test_unit_scope_pinned_mixed_failure():
    """User manager owned the unit; its query fails while system says not-found -> keep watching."""
    def run(cmd, **kw):
        if "--user" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="bus hiccup")
        return SimpleNamespace(returncode=0, stdout="LoadState=not-found\nActiveState=inactive\n")
    w = {"kind": "unit", "target": "x.service", "created_at": time.time(), "max_wait_s": 3600,
         "unit_scope": "user"}
    assert core.check(w, run) is None
    w_sys = dict(w, unit_scope="system")
    assert "finished" in core.check(w_sys, run)


# ---------------------------------------------------------------- fix: persisted path settle window
def _real_settle(monkeypatch):
    monkeypatch.setattr(core, "PATH_SETTLE_S", DEFAULT_SETTLE_S)
    return DEFAULT_SETTLE_S


def test_default_settle_window_is_two_polls():
    assert DEFAULT_SETTLE_S == 2 * core.POLL_S
    assert hw._settings["path_settle_s"] == DEFAULT_SETTLE_S


def test_path_window_shared_across_store_instances(env, monkeypatch):
    """Two processes (separate Store objects on one DB) ticking back to back must not finish a
    path inside the window; the first-seen time is persisted, not kept in process memory."""
    store, kb, runner, tmp = env
    win = _real_settle(monkeypatch)
    f = tmp / "report.md"
    res = core.register_watch(store, kb, "path", str(f), "", ORIGIN, 3600)
    f.write_text("final")
    t0 = time.time()
    a, b = core.Store(tmp / "w.db"), core.Store(tmp / "w.db")
    assert core.tick(a, kb, now=t0) == []                     # process A: first sighting
    seen = b.get(res["watch_id"])["path_seen"]
    assert seen == _seen(f, t0)
    assert core.tick(b, kb, now=t0 + 0.001) == []             # process B, a millisecond later
    assert core.tick(a, kb, now=t0 + win - 0.5) == []         # still inside the window
    assert b.get(res["watch_id"])["path_seen"][2] == t0       # window start never slides
    assert "complete" not in runner.actions()
    assert core.tick(core.Store(tmp / "w.db"), kb, now=t0 + win) == [res["watch_id"]]
    assert runner.actions().count("complete") == 1


def test_path_window_restarts_when_file_changes(env, monkeypatch):
    store, kb, runner, tmp = env
    win = _real_settle(monkeypatch)
    f = tmp / "grow.log"
    core.register_watch(store, kb, "path", str(f), "", ORIGIN, 3600)
    f.write_text("a")
    t0 = time.time()
    assert core.tick(store, kb, now=t0) == []
    f.write_text("abc")                                        # still being written
    assert core.tick(core.Store(tmp / "w.db"), kb, now=t0 + win + 1) == []   # new value: restart
    assert core.tick(core.Store(tmp / "w.db"), kb, now=t0 + 2 * win) == []
    assert len(core.tick(core.Store(tmp / "w.db"), kb, now=t0 + 2 * win + 1)) == 1


def test_path_settle_setting_reaches_tick(env, monkeypatch):
    store, kb, runner, tmp = env
    _real_settle(monkeypatch)
    f = tmp / "x"
    core.register_watch(store, kb, "path", str(f), "", ORIGIN, 3600)
    f.write_text("x")
    t0 = time.time()
    assert core.tick(store, kb, now=t0, settle_s=5) == []
    assert core.tick(store, kb, now=t0 + 4, settle_s=5) == []
    assert len(core.tick(store, kb, now=t0 + 5, settle_s=5)) == 1
    # plugin setting -> Watcher
    monkeypatch.setitem(hw._settings, "path_settle_s", "7")
    assert hw._watcher.settle_s() == 7.0
    monkeypatch.setitem(hw._settings, "path_settle_s", "bogus")
    assert hw._watcher.settle_s() == DEFAULT_SETTLE_S


def test_legacy_path_seen_without_timestamp(env, monkeypatch):
    """A watch persisted by the old code ([mtime_ns, size]) must not crash or fire at once."""
    store, kb, runner, tmp = env
    win = _real_settle(monkeypatch)
    f = tmp / "old-format"
    res = core.register_watch(store, kb, "path", str(f), "", ORIGIN, 3600)
    f.write_text("done")
    store.set_extra(res["watch_id"], {"path_seen": core.path_stat(str(f))[:2]})  # legacy shape
    t0 = time.time()
    assert core.tick(store, kb, now=t0) == []                  # treated as just observed
    assert store.get(res["watch_id"])["path_seen"] == _seen(f, t0)
    assert core.tick(store, kb, now=t0 + win - 1) == []
    assert len(core.tick(store, kb, now=t0 + win)) == 1
    # garbage in path_seen is also tolerated
    w = {"kind": "path", "target": str(f), "path_initial": None, "created_at": t0, "max_wait_s": 3600,
         "path_seen": [1, 2, "not-a-time"]}
    assert core.check(w, now=t0) is None and w["path_seen"][2] == t0


def test_path_clock_backwards_restarts_window(tmp_path, monkeypatch):
    win = _real_settle(monkeypatch)
    f = tmp_path / "f"
    f.write_text("x")
    t0 = time.time()
    w = {"kind": "path", "target": str(f), "path_initial": None, "created_at": t0 - 10,
         "max_wait_s": 3600, "path_seen": _seen(f, t0 + 3600)}
    assert core.check(w, now=t0) is None and w["path_seen"][2] == t0
    assert "appeared" in core.check(w, now=t0 + win)


# ---------------------------------------------------------------- fix: zombie pid
def test_zombie_pid_counts_as_exited(env):
    """Real child that exits but is never waited on stays a zombie (Z): that is 'exited'."""
    store, kb, runner, tmp = env
    p = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        res = core.register_watch(store, kb, "pid", str(p.pid), "", ORIGIN, 3600)
        assert core.tick(store, kb) == []                       # alive
        p.stdin.close()                                          # child exits; we do not reap it
        os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)      # it has exited; left unreaped
        assert os.path.exists(f"/proc/{p.pid}/stat")            # entry still there
        assert core.proc_start_time(p.pid) is None
        w = store.get(res["watch_id"])
        assert "exited" in core.check(w)
        assert core.tick(store, kb) == [res["watch_id"]]
        with pytest.raises(ValueError, match="not running"):    # cannot register a zombie
            core.validate_target("pid", str(p.pid))
    finally:
        p.kill(); p.wait()


def test_live_pid_with_matching_start_keeps_watching():
    w = {"kind": "pid", "target": str(os.getpid()), "pid_start": core.proc_start_time(os.getpid()),
         "created_at": time.time(), "max_wait_s": 3600}
    assert w["pid_start"] is not None and core.check(w) is None


# ---------------------------------------------------------------- fix r1: stale observers
T0 = 1_800_000_000.0


def _until_ctime_moves(f, act):
    """The ctime clock is coarse (a few ms): repeat ``act`` until it shows, a bounded number of times."""
    before = f.stat().st_ctime_ns if f.exists() else None
    for _ in range(200_000):
        act()
        if f.stat().st_ctime_ns != before:
            return
    pytest.fail("st_ctime_ns does not move on this file system")


def _write(f, text, mtime):
    """Write with a pinned mtime, so a value can be restored exactly (except for its ctime)."""
    def write():
        f.write_text(text)
        os.utime(f, (mtime, mtime))
    _until_ctime_moves(f, write)


def _seen(f, start):
    """``path_seen`` as it is stored, with the window opened at ``start``."""
    mtime, size, ctime = core.path_stat(str(f))
    return [mtime, size, start, ctime]


@pytest.fixture
def race(env, monkeypatch):
    """A registered path watch plus ``interleave``: run ``before``/``after`` around the next stat,
    i.e. while that tick holds its snapshot but has not written or claimed anything yet."""
    store, kb, runner, tmp = env
    monkeypatch.setattr(core, "time", SimpleNamespace(time=lambda: T0))
    f = tmp / "race"
    wid = core.register_watch(store, kb, "path", str(f), "", ORIGIN, 3600)["watch_id"]
    real = core.path_stat

    def interleave(before=None, after=None):
        def stat(p):
            monkeypatch.setattr(core, "path_stat", real)
            if before:
                before()
            cur = real(p)
            if after:
                after()
            return cur
        monkeypatch.setattr(core, "path_stat", stat)

    return SimpleNamespace(
        f=f, wid=wid, runner=runner, interleave=interleave,
        tick=lambda n: core.tick(core.Store(tmp / "w.db"), kb, now=T0 + n),
        start=lambda: (store.get(wid).get("path_seen") or [None] * 3)[2],
        real_clock_tick=lambda: core.tick(core.Store(tmp / "w.db"), kb))


def test_stale_observer_cannot_backdate_a_new_window(race):
    race.f.write_text("a")

    def other_process():
        race.f.write_text("abcdef")
        assert race.tick(20) == []
    race.interleave(before=other_process)
    assert race.tick(0) == []                   # old now + old snapshot, resumes after the change
    assert race.start() == T0 + 20
    assert race.tick(30) == []
    assert race.tick(49) == []
    assert race.tick(50) == [race.wid]


def test_stale_observer_cannot_wipe_a_new_window(race):
    """A saw the file missing, then stalled; B stored a start for the new file."""
    race.f.write_text("a")
    assert race.tick(0) == []
    race.f.unlink()

    def other_process():
        race.f.write_text("abcdef")
        assert race.tick(20) == []
    race.interleave(after=other_process)
    assert race.tick(10) == []
    assert race.start() == T0 + 20
    assert race.tick(49) == []
    assert race.tick(50) == [race.wid]


def test_stale_verdict_cannot_claim_after_change_and_restore(race):
    """A judged the old window complete, then stalled; B saw a change and the restored value."""
    _write(race.f, "one", 1000)
    assert race.tick(0) == []

    def other_process():
        _write(race.f, "three", 2000)
        assert race.tick(20) == []
        _write(race.f, "one", 1000)             # same mtime+size as A's window
        assert race.tick(25) == []
    race.interleave(after=other_process)
    assert race.tick(30) == []
    assert "complete" not in race.runner.actions()
    assert race.start() == T0 + 25
    assert race.tick(54) == []
    assert race.tick(55) == [race.wid]
    assert race.runner.actions().count("complete") == 1


def test_stale_start_write_dropped_after_store_returns_to_same_value(race):
    """Stored path_seen goes null -> set -> null while A stalls: A must still notice."""
    _write(race.f, "one", 1000)
    assert race.tick(0) == []
    race.f.unlink()
    assert race.tick(5) == []                   # stored: null
    _write(race.f, "one", 1000)

    def other_process():
        assert race.tick(20) == []
        race.f.unlink()
        assert race.tick(25) == []              # stored: null again
        _write(race.f, "one", 1000)
    race.interleave(after=other_process)
    assert race.tick(10) == []
    assert race.start() is None
    assert race.tick(40) == []                  # 30 s after A's dropped start
    assert race.tick(69) == []
    assert race.tick(70) == [race.wid]


def test_lost_write_does_not_hold_back_the_give_up(race):
    race.f.write_text("a")

    def other_process():
        race.f.write_text("abcdef")
        assert race.tick(20) == []
    race.interleave(before=other_process)
    assert race.tick(3601) == [race.wid]


def test_window_start_is_not_earlier_than_the_stat(race, monkeypatch):
    clock = [T0]
    monkeypatch.setattr(core, "time", SimpleNamespace(time=lambda: clock[0]))

    def stall():
        clock[0] += 20
        race.f.write_text("late")
    race.interleave(before=stall)
    assert race.real_clock_tick() == []
    assert race.start() == T0 + 20
    clock[0] = T0 + 49
    assert race.real_clock_tick() == []
    clock[0] = T0 + 50
    assert race.real_clock_tick() == [race.wid]


def test_stall_after_the_stat_does_not_count_as_settled(race, monkeypatch):
    clock = [T0]
    monkeypatch.setattr(core, "time", SimpleNamespace(time=lambda: clock[0]))
    race.f.write_text("a")
    assert race.real_clock_tick() == []

    def stall():
        clock[0] += 100
        race.f.write_text("still growing")
    clock[0] = T0 + 1
    race.interleave(after=stall)
    assert race.real_clock_tick() == []         # value was seen for 1 s only


# ---------------------------------------------------------------- fix r3: the file moves during the claim
def _at_claim(monkeypatch, act):
    """Run ``act`` once, as the next claim is taken: after the verdict, before ``complete``."""
    real = core.Store.claim

    def claim(self, *a, **kw):
        monkeypatch.setattr(core.Store, "claim", real)
        act()
        return real(self, *a, **kw)
    monkeypatch.setattr(core.Store, "claim", claim)


def _released(store, race):
    w = store.get(race.wid)
    return (w["state"], w["claimed_at"], w["attempts"]) == ("pending", None, 1) and \
        "changed while the watch was being claimed" in w["last_error"]


@pytest.mark.parametrize("text,mtime", [("new content", 1000), ("new", 2000)], ids=["size", "mtime"])
def test_rewrite_during_the_claim_is_not_completed(race, env, monkeypatch, text, mtime):
    _write(race.f, "old", 1000)
    assert race.tick(0) == []
    _at_claim(monkeypatch, lambda: _write(race.f, text, mtime))
    assert race.tick(30) == []
    assert _released(env[0], race) and "complete" not in race.runner.actions()
    assert race.tick(31) == [] and race.start() == T0 + 31     # a full window for the new content
    assert race.tick(60) == []
    assert race.tick(61) == [race.wid]
    assert race.tick(62) == [] and race.runner.actions().count("complete") == 1
    assert f"({len(text)} bytes)" in env[0].get(race.wid)["outcome"]


def test_file_removed_during_the_claim_is_not_completed(race, env, monkeypatch):
    race.f.write_text("old")
    assert race.tick(0) == []
    _at_claim(monkeypatch, race.f.unlink)
    assert race.tick(30) == []
    assert _released(env[0], race) and "complete" not in race.runner.actions()
    assert race.tick(31) == [] and race.start() is None
    race.f.write_text("back")
    assert race.tick(40) == [] and race.tick(69) == []
    assert race.tick(70) == [race.wid] and race.runner.actions().count("complete") == 1


def test_rewrite_during_the_claim_then_exact_restore_needs_a_new_window(race, env, monkeypatch):
    store = env[0]
    _write(race.f, "old", 1000)
    assert race.tick(0) == []
    _at_claim(monkeypatch, lambda: _write(race.f, "other content", 2000))
    assert race.tick(30) == []
    assert _released(store, race)
    _write(race.f, "old", 1000)                                # same mtime+size, before the next tick
    assert race.tick(31) == [] and race.start() == T0 + 31
    assert race.tick(45) == [] and race.tick(60) == []
    assert race.tick(61) == [race.wid]
    assert race.tick(62) == [] and race.runner.actions().count("complete") == 1


def test_old_window_is_void_before_the_watch_is_released(race, env, monkeypatch):
    """Another process ticks right after our release, and finds the old value restored."""
    _write(race.f, "old", 1000)
    assert race.tick(0) == []
    _at_claim(monkeypatch, lambda: _write(race.f, "other content", 2000))
    real = core.Store.release

    def release(self, *a, **kw):
        monkeypatch.setattr(core.Store, "release", real)
        assert real(self, *a, **kw)
        _write(race.f, "old", 1000)
        assert race.tick(30) == []
        return True
    monkeypatch.setattr(core.Store, "release", release)
    assert race.tick(30) == []
    assert core.Store.release is real and _released(env[0], race) and race.start() == T0 + 30
    assert race.tick(59) == []
    assert race.tick(60) == [race.wid]
    assert race.tick(61) == [] and race.runner.actions().count("complete") == 1


def test_lease_taken_over_during_the_second_look_leaves_the_row_alone(race, env, monkeypatch):
    """We stall in the second look past our lease; another process saw the change and claimed it."""
    store = env[0]
    _write(race.f, "old", 1000)
    assert race.tick(0) == []
    taken = []

    def other_process():
        assert race.tick(331) == [] and race.start() == T0 + 331   # our lease is over: a new window
        w = store.get(race.wid)
        assert store.claim(race.wid, "claimed", T0 + 30, T0 + 361, extra=w["_extra"])
        taken.append(store.get(race.wid))                          # it is now in ``complete``

    def at_claim():
        _write(race.f, "other content", 2000)
        race.interleave(before=other_process)                      # the next stat is the second look
    _at_claim(monkeypatch, at_claim)
    assert race.tick(30) == []
    assert [store.get(race.wid)] == taken and "complete" not in race.runner.actions()
    assert store.finish(race.wid, "by the other process", T0 + 361)


@pytest.mark.parametrize("existing", [True, False], ids=["being-written", "absent"])
def test_give_up_is_not_held_back_by_a_change_during_the_claim(race, env, monkeypatch, existing):
    if existing:
        _write(race.f, "old", 1000)
        assert race.tick(3590) == [] and race.start() == T0 + 3590
    _at_claim(monkeypatch, lambda: _write(race.f, "other content", 2000))
    assert race.tick(3601) == [race.wid]
    w = env[0].get(race.wid)
    assert race.f.read_text() == "other content" and "gave up" in w["outcome"]
    assert (w["state"], w["attempts"], w["last_error"]) == ("done", 0, None)
    assert race.tick(3602) == [] and race.runner.actions().count("complete") == 1


# ---------------------------------------------------------------- fix r4: ctime, changed and exactly restored
def _change_and_restore(f):
    """``f`` holds "old"/1000 before and after; only its ctime tells."""
    before = core.path_stat(str(f))
    _write(f, "other content", 2000)
    _write(f, "old", 1000)
    after = core.path_stat(str(f))
    assert after[:2] == before[:2]


def _chmod(f):
    before = core.path_stat(str(f))
    _until_ctime_moves(f, lambda: os.chmod(f, 0o600))
    assert core.path_stat(str(f))[:2] == before[:2]


def _full_window_then_once(race, start):
    """A window opens at ``start`` and is held for all of it; the watch then completes exactly once."""
    assert race.tick(start) == [] and race.start() == T0 + start
    assert race.tick(start + 15) == [] and race.tick(start + 29) == []
    assert "complete" not in race.runner.actions() and race.start() == T0 + start
    assert race.tick(start + 30) == [race.wid]
    assert race.tick(start + 31) == [] and race.runner.actions().count("complete") == 1


def test_path_stat_and_stored_shapes(race, env):
    race.f.write_text("x")
    st = os.stat(race.f)
    assert core.path_stat(str(race.f)) == [st.st_mtime_ns, st.st_size, st.st_ctime_ns]
    assert race.tick(0) == []
    assert env[0].get(race.wid)["path_seen"] == [st.st_mtime_ns, st.st_size, T0, st.st_ctime_ns]
    assert core.validate_target("path", str(race.f)) == {"path_initial": [st.st_mtime_ns, st.st_size]}
    race.f.unlink()
    assert core.path_stat(str(race.f)) is None
    assert core.validate_target("path", str(race.f)) == {"path_initial": None}


@pytest.mark.parametrize("act", [_change_and_restore, _chmod], ids=["restored", "metadata"])
def test_change_during_the_claim_is_seen_by_ctime_alone(race, env, monkeypatch, act):
    _write(race.f, "old", 1000)
    assert race.tick(0) == []
    _at_claim(monkeypatch, lambda: act(race.f))
    assert race.tick(30) == []
    assert _released(env[0], race) and "complete" not in race.runner.actions()
    _full_window_then_once(race, 31)


def test_failed_release_then_exact_restore_needs_a_new_window(race, env, monkeypatch):
    """The database turns read-only in our claim; another Store takes the watch over after the lease."""
    store = env[0]
    _write(race.f, "old", 1000)
    assert race.tick(0) == []
    extra = store.get(race.wid)["_extra"]
    real = core.Store.claim

    def read_only(self):
        c = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, isolation_level=None)
        c.row_factory = sqlite3.Row
        return c

    def claim(self, *a, **kw):
        assert real(self, *a, **kw)
        _write(race.f, "other content", 2000)
        monkeypatch.setattr(self, "_conn", lambda: read_only(self))    # this Store only
        return True
    monkeypatch.setattr(core.Store, "claim", claim)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        race.tick(30)
    monkeypatch.setattr(core.Store, "claim", real)
    w = store.get(race.wid)
    assert (w["state"], w["claimed_at"], w["attempts"], w["_extra"]) == ("claimed", T0 + 30, 0, extra)
    _write(race.f, "old", 1000)
    assert race.tick(330) == []                                        # still leased to us
    _full_window_then_once(race, 331)


@pytest.mark.parametrize("stall", ["stat", "write"])
def test_stall_while_opening_a_window_then_exact_restore(race, monkeypatch, stall):
    """The opening pass stalls after its stat, or on its database write; the file moves and comes back."""
    _write(race.f, "old", 1000)
    if stall == "stat":
        race.interleave(after=lambda: _change_and_restore(race.f))
    else:
        real = core.Store.set_extra

        def set_extra(self, *a, **kw):
            monkeypatch.setattr(core.Store, "set_extra", real)
            _change_and_restore(race.f)
            return real(self, *a, **kw)
        monkeypatch.setattr(core.Store, "set_extra", set_extra)
    assert race.tick(0) == [] and race.start() == T0                   # stored, but for the older ctime
    _full_window_then_once(race, 30)


def test_stall_while_another_process_opens_the_window_then_exact_restore(race):
    _write(race.f, "old", 1000)

    def other_process():
        assert race.tick(5) == [] and race.start() == T0 + 5
        _change_and_restore(race.f)
    race.interleave(after=other_process)
    assert race.tick(0) == [] and race.start() == T0 + 5               # our own start was dropped
    _full_window_then_once(race, 35)


def test_metadata_only_change_restarts_the_window(race):
    _write(race.f, "old", 1000)
    assert race.tick(0) == []
    _chmod(race.f)
    _full_window_then_once(race, 20)


def test_steady_metadata_changes_hold_the_wake_back_until_the_give_up(race, env):
    _write(race.f, "old", 1000)
    for n in range(0, 3600, 300):
        _chmod(race.f)
        assert race.tick(n) == [] and race.start() == T0 + n
    _chmod(race.f)
    assert race.tick(3601) == [race.wid]
    assert "gave up" in env[0].get(race.wid)["outcome"]


def test_metadata_only_change_of_an_existing_file_is_not_a_change(env):
    store, kb, runner, tmp = env
    f = tmp / "existing"
    _write(f, "old", 1000)
    wid = core.register_watch(store, kb, "path", str(f), "", ORIGIN, 3600)["watch_id"]
    assert store.get(wid)["path_initial"] == core.path_stat(str(f))[:2]
    t0 = time.time()
    for n in (0, 30, 60):
        _chmod(f)
        assert core.tick(store, kb, now=t0 + n) == [] and "path_seen" not in store.get(wid)
    _write(f, "fresh content", 2000)
    assert core.tick(store, kb, now=t0 + 90) == [] and core.tick(store, kb, now=t0 + 119) == []
    assert core.tick(store, kb, now=t0 + 120) == [wid]
    assert "changed (13 bytes)" in store.get(wid)["outcome"] and runner.actions().count("complete") == 1


@pytest.mark.parametrize("row", [
    lambda m, s, c: [m, s],
    lambda m, s, c: [m, s, T0],                                        # saved before ctime was recorded
    lambda m, s, c: [m, s, T0, None],
    lambda m, s, c: [m, s, T0, c - 1],
    lambda m, s, c: [m, s, T0, c + 1],
    lambda m, s, c: [m, s, T0, str(c)],
    lambda m, s, c: [m, s, c, T0],
    lambda m, s, c: [m - 1, s, T0, c],
    lambda m, s, c: [m, s + 1, T0, c],
], ids=["two", "three", "null", "older", "newer", "text", "swapped", "mtime", "size"])
def test_stored_row_that_does_not_match_in_full_restarts_the_window(race, env, row):
    race.f.write_text("x")
    env[0].set_extra(race.wid, {"path_seen": row(*core.path_stat(str(race.f)))})
    _full_window_then_once(race, 100)
    assert env[0].get(race.wid)["path_seen"] == _seen(race.f, T0 + 100)


@pytest.mark.parametrize("ending", ["finish", "release"])
@pytest.mark.parametrize("row", ["judged-anew", "as-stored"])
@pytest.mark.parametrize("look", ["before-restore", "after-restore"])
def test_lease_taken_over_after_an_exact_restore_leaves_the_row_alone(race, env, monkeypatch, look, row, ending):
    """We stall in the second look past our lease. The file is back as it was when another process takes
    the watch over, after a window of its own or (``as-stored``) without writing a new start first."""
    store = env[0]
    _write(race.f, "old", 1000)
    assert race.tick(0) == []
    taken = []

    def other_process():
        _write(race.f, "old", 1000)
        if row == "judged-anew":
            assert race.tick(331) == [] and race.start() == T0 + 331
        w = store.get(race.wid)
        assert store.claim(race.wid, "claimed", T0 + 30, T0 + 361, extra=w["_extra"])
        taken.append(store.get(race.wid))

    def at_claim():
        _write(race.f, "other content", 2000)
        race.interleave(**{"after" if look == "before-restore" else "before": other_process})
    _at_claim(monkeypatch, at_claim)
    assert race.tick(30) == []
    assert [store.get(race.wid)] == taken and "complete" not in race.runner.actions()
    if ending == "finish":
        assert store.finish(race.wid, "by the other process", T0 + 361)
        assert race.tick(700) == [] and "complete" not in race.runner.actions()
        return
    assert store.release(race.wid, "db locked", T0 + 361)
    if row == "as-stored":
        _full_window_then_once(race, 362)                              # the old start does not count
    else:
        assert race.tick(362) == [race.wid] and race.tick(363) == []   # its own window was full
        assert race.runner.actions().count("complete") == 1


# ---------------------------------------------------------------- fix r4b: gone and back with the same ctime
@pytest.mark.parametrize("stall", ["after-stat", "at-claim"])
def test_stale_verdict_cannot_claim_after_the_parent_was_moved_away_and_back(env, monkeypatch, stall):
    """A judged the old window complete, then stalled; B saw the file gone, and again with a new start.
    Moving the parent leaves the file's own ctime alone: only the claim can tell that A's start is void."""
    store, kb, runner, tmp = env
    monkeypatch.setattr(core, "time", SimpleNamespace(time=lambda: T0))
    parent, aside = tmp / "parent", tmp / "aside"
    parent.mkdir()
    f = parent / "out"
    wid = core.register_watch(store, kb, "path", str(f), "", ORIGIN, 3600)["watch_id"]
    moved = SimpleNamespace(wid=wid, runner=runner,
                            tick=lambda n: core.tick(core.Store(tmp / "w.db"), kb, now=T0 + n),
                            start=lambda: (store.get(wid).get("path_seen") or [None] * 3)[2])
    _write(f, "old", 1000)
    before = core.path_stat(str(f))
    assert moved.tick(0) == [] and moved.start() == T0
    states = []

    def other_process():
        parent.rename(aside)
        assert moved.tick(31) == [] and moved.start() is None
        aside.rename(parent)
        assert moved.tick(32) == [] and moved.start() == T0 + 32
        assert core.path_stat(str(f)) == before                # mtime, size and ctime: nothing to see
        states.append(store.get(wid))
    if stall == "at-claim":
        _at_claim(monkeypatch, other_process)
    else:
        real = core.path_stat

        def stat(p):
            monkeypatch.setattr(core, "path_stat", real)
            cur = real(p)
            other_process()
            return cur
        monkeypatch.setattr(core, "path_stat", stat)
    assert moved.tick(30) == []
    assert states and [store.get(wid)] == states               # not claimed, so not released either
    assert "complete" not in runner.actions()
    _full_window_then_once(moved, 32)


def test_expired_lease_is_taken_over_by_one_process_only(race, env, monkeypatch):
    """The claiming process died. Two others saw its lease run out; the other one claims before we do."""
    store = env[0]
    _write(race.f, "old", 1000)
    assert race.tick(0) == []
    extra = store.get(race.wid)["_extra"]
    assert store.claim(race.wid, "pending", None, T0 + 30, extra=extra)     # and died
    taken = []

    def other_process():
        assert store.claim(race.wid, "claimed", T0 + 30, T0 + 331, extra=extra)
        taken.append(store.get(race.wid))                                   # it is now in ``complete``
    _at_claim(monkeypatch, other_process)
    assert race.tick(332) == []
    assert [store.get(race.wid)] == taken and "complete" not in race.runner.actions()
    assert store.finish(race.wid, "by the other process", T0 + 331)
    assert race.tick(700) == [] and "complete" not in race.runner.actions()


# ---------------------------------------------------------------- fix r1: damaged path_seen
BAD_STARTS = ["123", "abc", "", None, True, False, 0, 0.0, -1, -1e12, float("-inf"), float("inf"),
              float("nan"), 10 ** 400, -10 ** 400, [1], {"t": 1}]


@pytest.mark.parametrize("bad", BAD_STARTS, ids=lambda v: repr(v)[:12])
def test_damaged_start_for_the_current_file_restarts_window(race, env, bad):
    store, kb, runner, tmp = env
    race.f.write_text("x")
    store.set_extra(race.wid, {"path_seen": _seen(race.f, bad)})
    assert race.tick(100) == []
    assert race.start() == T0 + 100
    assert race.tick(129) == []
    assert race.tick(130) == [race.wid]


@pytest.mark.parametrize("start", [int(T0), T0 - 0.5])
def test_valid_start_is_kept(race, env, start):
    store, kb, runner, tmp = env
    race.f.write_text("x")
    store.set_extra(race.wid, {"path_seen": _seen(race.f, start)})
    assert race.tick(10) == [] and race.start() == start
    assert race.tick(30) == [race.wid]


@pytest.mark.parametrize("shape", [[], {}, "x", 7, [1], [1, 2]], ids=repr)
def test_damaged_path_seen_shape_restarts_window(race, env, shape):
    store, kb, runner, tmp = env
    race.f.write_text("x")
    store.set_extra(race.wid, {"path_seen": shape})
    assert race.tick(100) == [] and race.start() == T0 + 100
    assert race.tick(130) == [race.wid]


# ---------------------------------------------------------------- fix r1: path_settle_s setting
def _settle_warnings(caplog):
    return [r for r in caplog.records if "path_settle_s" in r.getMessage()]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), True, False, 10 ** 400,
                                 -10 ** 400, 10 ** 5000, "bogus", "", "nan", "inf", "-1", "1e400",
                                 -1, -0.5, None, [5], {}],
                         ids=lambda v: "huge" if isinstance(v, int) and abs(v) > 1e9 else repr(v))
def test_bad_settle_setting_uses_default_and_warns_once(monkeypatch, caplog, bad):
    monkeypatch.setattr(core, "_warned_units", set())
    monkeypatch.setitem(hw._settings, "path_settle_s", bad)
    with caplog.at_level("WARNING", logger="hermes_wake"):
        assert [hw._settle_s() for _ in range(3)] == [DEFAULT_SETTLE_S] * 3
    assert len(_settle_warnings(caplog)) == 1


@pytest.mark.parametrize("good,want", [(0, 0.0), (0.0, 0.0), ("0", 0.0), (5, 5.0), (2.5, 2.5), ("7", 7.0)])
def test_good_settle_setting_is_used_silently(monkeypatch, caplog, good, want):
    monkeypatch.setattr(core, "_warned_units", set())
    monkeypatch.setitem(hw._settings, "path_settle_s", good)
    with caplog.at_level("WARNING", logger="hermes_wake"):
        assert hw._settle_s() == want
    assert not _settle_warnings(caplog)


def test_zero_settle_still_needs_two_observations(race, env):
    store, kb, runner, tmp = env
    race.f.write_text("x")
    assert core.tick(store, kb, now=T0 + 1, settle_s=0.0) == []
    assert core.tick(store, kb, now=T0 + 1, settle_s=0.0) == [race.wid]


class StepGate:
    """Stands in for Watcher._stop: the thread runs exactly one loop pass per ``step()``."""

    def __init__(self):
        self.go, self.idle, self.stopped = threading.Semaphore(0), threading.Semaphore(0), False

    def wait(self, timeout=None):
        self.idle.release()
        self.go.acquire()
        return self.stopped

    def set(self):
        self.stopped = True
        self.go.release()

    def wait_idle(self):
        assert self.idle.acquire(timeout=10), "watcher thread is not looping"

    def step(self):
        self.go.release()
        self.wait_idle()


@pytest.mark.parametrize("custom", [7, 45])         # below and above the 30 s default
def test_registered_settle_setting_drives_the_watcher_thread(env, monkeypatch, custom):
    """Real register() + real Watcher thread; only clock, store, kanban and loop gate are ours."""
    store, kb, runner, tmp = env
    clock, errors, gate = [T0], [], StepGate()
    monkeypatch.setattr(core, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(hw, "_settings", dict(hw._settings))
    monkeypatch.setattr(hw, "_store", lambda: store)
    monkeypatch.setattr(hw, "_kanban", lambda: kb)
    # the Watcher captured both factories when it was constructed: replace those too
    for attr, val in (("store_factory", lambda: store), ("kanban_factory", lambda: kb),
                      ("log", errors.append), ("_stop", gate), ("_thread", None)):
        monkeypatch.setattr(hw._watcher, attr, val)
    monkeypatch.delenv("HERMES_WAKE_NO_WATCHER", raising=False)
    f = tmp / "f"
    core.register_watch(store, kb, "path", str(f), "", ORIGIN, 3600)
    f.write_text("x")
    hw.register(SimpleNamespace(
        get_config=lambda k, default=None: custom if k == "path_settle_s" else default,
        register_tool=lambda **kw: None, register_hook=lambda name, fn: None))
    thread = hw._watcher._thread
    assert thread is not None
    try:
        gate.wait_idle()
        gate.step()                                  # first sighting at T0
        clock[0] = T0 + custom - 1
        gate.step()
        assert errors == [] and "complete" not in runner.actions()
        clock[0] = T0 + custom
        gate.step()
        assert errors == [] and runner.actions().count("complete") == 1
    finally:
        gate.set()
        thread.join(10)
    assert not thread.is_alive()


# ---------------------------------------------------------------- fix r2: explicit null setting
def test_null_settle_setting_uses_default_and_warns_once_in_the_watcher(env, monkeypatch, caplog):
    """Real register() + real Watcher thread. A null for any other setting is still skipped."""
    store, kb, runner, tmp = env
    clock, errors, gate = [T0], [], StepGate()
    monkeypatch.setattr(core, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(core, "_warned_units", set())
    before = {**hw._settings, "path_settle_s": 7}        # an earlier valid value must not linger
    monkeypatch.setattr(hw, "_settings", dict(before))
    for attr, val in (("store_factory", lambda: store), ("kanban_factory", lambda: kb),
                      ("log", errors.append), ("_stop", gate), ("_thread", None)):
        monkeypatch.setattr(hw._watcher, attr, val)
    monkeypatch.delenv("HERMES_WAKE_NO_WATCHER", raising=False)
    f = tmp / "f"
    core.register_watch(store, kb, "path", str(f), "", ORIGIN, 3600)
    f.write_text("x")
    with caplog.at_level("WARNING", logger="hermes_wake"):
        hw.register(SimpleNamespace(get_config=lambda k, default=None: None,
                                    register_tool=lambda **kw: None,
                                    register_hook=lambda name, fn: None))
        thread = hw._watcher._thread
        assert thread is not None
        try:
            gate.wait_idle()
            gate.step()                                  # first sighting at T0
            clock[0] = T0 + DEFAULT_SETTLE_S - 1
            gate.step()
            assert errors == [] and "complete" not in runner.actions()
            clock[0] = T0 + DEFAULT_SETTLE_S
            gate.step()
            assert errors == [] and runner.actions().count("complete") == 1
        finally:
            gate.set()
            thread.join(10)
    assert not thread.is_alive()
    assert len(_settle_warnings(caplog)) == 1
    assert {k: v for k, v in hw._settings.items() if k != "path_settle_s"} == \
           {k: v for k, v in before.items() if k != "path_settle_s"}


# ---------------------------------------------------------------- fix r2: mtime-only changes
def test_mtime_only_change_restarts_window(race):
    _write(race.f, "same", 1000)
    assert race.tick(0) == []
    _write(race.f, "same", 2000)                # rewritten: same size, new mtime
    assert race.tick(20) == []
    assert race.start() == T0 + 20
    assert race.tick(30) == []
    assert race.tick(49) == []
    assert race.tick(50) == [race.wid]


# ---------------------------------------------------------------- fix r1: /proc state parsing
@pytest.mark.parametrize("state,gone", [("Z", True), ("X", True), ("x", True), ("R", False),
                                        ("S", False), ("D", False), ("T", False), ("t", False)])
def test_proc_state_parsing(monkeypatch, state, gone):
    raw = f"123 (a) Z (b) {state} " + " ".join(str(n) for n in range(4, 53))   # field n holds n
    monkeypatch.setattr(core, "Path", lambda p: SimpleNamespace(read_text=lambda: raw))
    assert core.proc_start_time(123) == (None if gone else "22")
    w = {"kind": "pid", "target": "123", "pid_start": "22", "created_at": T0, "max_wait_s": 3600}
    assert core.check(w, now=T0) == ("process 123 exited" if gone else None)

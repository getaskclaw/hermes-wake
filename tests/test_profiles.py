"""One process serving several profiles (issue #1). Hermes itself is replaced by a small stand-in with
the same public surface (context-local home override), so the real threads and stores run."""
import contextvars
import importlib.util
import json
import os
import sqlite3
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

hw = sys.modules["hermes_wake"]
core = hw.core
ROOT = Path(hw.__file__).resolve().parent
ORIGIN = {"platform": "matrix", "chat_id": "!room"}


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


class Kanban:
    """Records completions with the home they ran in."""

    def __init__(self, hermes):
        self.hermes, self.board, self.completed, self.subscribed, self.n = hermes, "hermes-wake", [], [], 0

    def ensure_board(self):
        pass

    def create_parked(self, wid, title):
        self.n += 1
        return f"t_{self.hermes.home().name}_{self.n}"

    def subscribe_wake(self, tid, origin):
        self.subscribed.append((tid, dict(origin)))

    def unsubscribe(self, tid, origin):
        pass

    def archive(self, tid):
        pass

    def complete(self, tid, summary, metadata):
        self.completed.append((self.hermes.home().name, tid))


class Hermes:
    """``hermes_constants`` + ``plugins.plugin_storage`` as a plugin sees them."""

    def __init__(self, base):
        self.override = contextvars.ContextVar("home", default=None)
        self.default = base / "default"
        self.default.mkdir()
        self.base = base

    def profile(self, name):
        p = self.default / "profiles" / name
        p.mkdir(parents=True)
        return p

    def home(self):
        return Path(self.override.get() or self.default)

    def data_dir(self, name):
        d = self.home() / "plugin-data" / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def db(self, home):
        return Path(home) / "plugin-data" / "hermes-wake" / "watches.db"

    def scope(self, home):
        hermes = self

        class Scope:
            def __enter__(self):
                self.token = hermes.override.set(str(home)) if home else None

            def __exit__(self, *exc):
                if self.token:
                    hermes.override.reset(self.token)
        return Scope()


@pytest.fixture
def hermes(tmp_path, monkeypatch):
    h = Hermes(tmp_path)
    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = h.home
    constants.get_default_hermes_root = lambda: h.default
    constants.set_hermes_home_override = lambda p: h.override.set(None if p is None else str(p))
    constants.reset_hermes_home_override = h.override.reset
    storage = types.ModuleType("plugins.plugin_storage")
    storage.plugin_data_dir = h.data_dir
    pkg = types.ModuleType("plugins")
    pkg.__path__ = []
    for name, mod in (("hermes_constants", constants), ("plugins", pkg), ("plugins.plugin_storage", storage)):
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delenv("HERMES_WAKE_NO_WATCHER", raising=False)
    return h


@pytest.fixture
def load(hermes, monkeypatch):
    """Import a private copy of the plugin, the way the loader gives every home its own module."""
    started = []

    def _load(name):
        full = f"hermes_wake_copy_{name}"
        spec = importlib.util.spec_from_file_location(full, ROOT / "__init__.py",
                                                      submodule_search_locations=[str(ROOT)])
        mod = importlib.util.module_from_spec(spec)
        sys.modules.pop(f"{full}.core", None)                # the loader evicts stale submodules too
        monkeypatch.setitem(sys.modules, full, mod)
        spec.loader.exec_module(mod)
        kanban, gate, errors = Kanban(hermes), StepGate(), []
        mod._watcher._stop, mod._watcher.log = gate, errors.append
        mod._watcher.kanban_factory = lambda: kanban
        mod._kanban = lambda: kanban
        mod._settings["path_settle_s"] = 0
        mod._test = SimpleNamespace(kanban=kanban, gate=gate, errors=errors)
        started.append(mod)
        return mod

    yield _load
    for mod in started:
        t = mod._watcher._thread
        mod._test.gate.set()
        if t:
            t.join(10)
            assert not t.is_alive()


def ctx(**settings):
    profile = settings.pop("profile_name", None)
    return SimpleNamespace(get_config=lambda k, default=None: settings.get(k, default),
                           register_tool=lambda **kw: None, register_hook=lambda name, fn: None,
                           profile_name=profile)


def park(mod, home, hermes, target, kanban=None):
    """Register a path watch from a turn of that profile and create the file it waits for."""
    with hermes.scope(home):
        res = mod.core.register_watch(mod._store(), kanban or mod._test.kanban, "path", str(target), "",
                                      ORIGIN, 3600)
    target.write_text("x")
    return res


def steps(mod, n):
    mod._test.gate.wait_idle()
    for _ in range(n):
        mod._test.gate.step()


def states(hermes, home):
    c = sqlite3.connect(hermes.db(home))
    try:
        return [r[0] for r in c.execute("SELECT state FROM watches ORDER BY created_at")]
    finally:
        c.close()


# ---------------------------------------------------------------- every home, once
def test_default_and_two_profiles_each_complete_exactly_once(hermes, load, tmp_path):
    mod = load("shared")
    homes = [hermes.default, hermes.profile("p1"), hermes.profile("p2")]
    for h in homes:
        park(mod, None if h == hermes.default else h, hermes, tmp_path / f"{h.name}.log")
    mod._watcher.start()
    steps(mod, 5)
    assert mod._test.errors == []
    assert sorted(mod._test.kanban.completed) == sorted((h.name, f"t_{h.name}_{i + 1}") for i, h in enumerate(homes))
    assert [states(hermes, h) for h in homes] == [["done"]] * 3


def test_tool_call_in_a_profile_is_polled_by_a_thread_started_elsewhere(hermes, load, tmp_path, monkeypatch):
    """wake_me_when in p2 after the thread was already started for the default home."""
    mod = load("tool")
    mod._watcher.start()
    p2 = hermes.profile("p2")
    monkeypatch.setattr(mod, "_getenv", lambda n, d="": {"HERMES_SESSION_PLATFORM": "matrix",
                                                        "HERMES_SESSION_CHAT_ID": "!r"}.get(n, d))
    with hermes.scope(p2):
        assert json.loads(mod.wake_me_when({"path": str(tmp_path / "f")}))["ok"]
    (tmp_path / "f").write_text("x")
    steps(mod, 4)
    assert mod._test.errors == []
    assert mod._test.kanban.completed == [("p2", "t_p2_1")]


def test_same_home_under_two_spellings_is_polled_once_per_pass(hermes, load, tmp_path):
    """No override (a turn) and the resolved override (register()) name one home: one tick per pass."""
    mod = load("alias")
    link = tmp_path / "link"
    link.symlink_to(hermes.default)
    for spelling in (None, hermes.default, link, f"{hermes.default}/."):
        with hermes.scope(spelling):
            mod._watcher.start()
    ticks = []
    real = mod.core.tick
    mod.core.tick = lambda *a, **kw: ticks.append(hermes.home()) or real(*a, **kw)
    steps(mod, 2)
    assert mod._test.errors == []
    assert ticks == [hermes.default] * 2


# ---------------------------------------------------------------- one bad home
@pytest.mark.parametrize("bad", ["corrupt", "directory", "unreadable_dir"])
def test_broken_store_of_one_home_does_not_hold_up_the_others(hermes, load, tmp_path, bad):
    mod = load("bad")
    p1, p2 = hermes.profile("p1"), hermes.profile("p2")
    for h in (p1, p2, None):
        park(mod, h, hermes, tmp_path / f"{h.name if h else 'default'}.log")
    db = hermes.db(p1)
    for f in db.parent.iterdir():
        f.unlink()
    if bad == "corrupt":
        db.write_bytes(b"not a database, not even close" * 200)
    elif bad == "directory":
        db.mkdir()
    else:
        db.parent.rmdir()
        db.parent.write_text("a file where the data dir should be")
    mod._watcher.start()
    steps(mod, 4)
    assert sorted(mod._test.kanban.completed) == [("default", "t_default_3"), ("p2", "t_p2_2")]
    assert len(mod._test.errors) == 4                       # one line per pass, naming the home
    assert all("tick failed" in e and str(p1) in e for e in mod._test.errors)
    assert mod._watcher._thread.is_alive()


def test_deleted_profile_is_not_recreated(hermes, load, tmp_path):
    mod = load("gone")
    p1 = hermes.profile("p1")
    with hermes.scope(p1):
        mod._watcher.start()
    p1.rmdir()
    park(mod, None, hermes, tmp_path / "f")
    steps(mod, 3)
    assert not p1.exists()
    assert mod._test.errors == []
    assert mod._test.kanban.completed == [("default", "t_default_1")]


# ---------------------------------------------------------------- restart: register() only
def test_restart_finds_pending_watches_before_any_tool_call(hermes, load, tmp_path):
    """One module copy per home, register() under that home's override, no tool call afterwards."""
    homes = {"default": None, "p1": hermes.profile("p1"), "p2": hermes.profile("p2")}
    old = load("old")                                        # the process that registered the watches
    for name, h in homes.items():
        park(old, h, hermes, tmp_path / f"{name}.log")
    copies = {}
    for name, h in homes.items():
        copies[name] = load(f"new_{name}")
        with hermes.scope(h or hermes.default):
            copies[name].register(ctx(path_settle_s=0))
    for name, mod in copies.items():
        steps(mod, 3)
        assert mod._test.errors == []
        # each copy polls the home it was registered for and no other
        assert [home for home, _ in mod._test.kanban.completed] == [name]


def test_restart_with_one_module_shared_by_all_homes(hermes, load, tmp_path):
    """Entry-point installs: register() runs once per home on the same module."""
    homes = [None, hermes.profile("p1"), hermes.profile("p2")]
    old = load("old")
    for i, h in enumerate(homes):
        park(old, h, hermes, tmp_path / f"{i}.log")
    mod = load("shared")
    for h in homes:
        with hermes.scope(h or hermes.default):
            mod.register(ctx(path_settle_s=0))
    steps(mod, 3)
    assert mod._test.errors == []
    assert sorted(home for home, _ in mod._test.kanban.completed) == ["default", "p1", "p2"]


def test_a_profile_this_process_never_loaded_is_not_polled(hermes, load, tmp_path):
    other = hermes.profile("other")
    old = load("old")
    park(old, other, hermes, tmp_path / "f")
    mod = load("new")
    with hermes.scope(hermes.default):
        mod.register(ctx(path_settle_s=0))
    steps(mod, 3)
    assert mod._test.kanban.completed == []
    assert states(hermes, other) == ["pending"]


def test_no_watcher_env_still_starts_nothing(hermes, load, monkeypatch):
    monkeypatch.setenv("HERMES_WAKE_NO_WATCHER", "1")
    mod = load("quiet")
    with hermes.scope(hermes.profile("p1")):
        mod.register(ctx())
    assert mod._watcher._thread is None


def test_stop_ends_the_thread_and_start_does_not_duplicate_it(hermes, load):
    mod = load("stop")
    mod._watcher.start()
    t = mod._watcher._thread
    with hermes.scope(hermes.profile("p1")):
        mod._watcher.start()
    assert mod._watcher._thread is t
    mod._watcher.stop()
    t.join(10)
    assert not t.is_alive()


def test_loop_with_nothing_remembered_polls_the_process_home(hermes, load, tmp_path):
    mod = load("bare")
    park(mod, None, hermes, tmp_path / "f")
    mod.core._homes.clear()
    t = threading.Thread(target=mod._watcher._loop, daemon=True)
    mod._watcher._thread = t
    t.start()
    steps(mod, 2)
    assert mod._test.kanban.completed == [("default", "t_default_1")]


# ---------------------------------------------------------------- isolation between profiles
def test_context_of_one_home_or_of_the_caller_never_reaches_a_tick(hermes, load):
    """Neither a session variable of whoever started the loop nor one left by the previous home."""
    mod = load("leak")
    session, seen = contextvars.ContextVar("session", default=None), []
    kanban = mod._test.kanban

    def factory():
        seen.append(session.get())
        session.set(hermes.home().name)
        return kanban
    mod._watcher.kanban_factory = factory
    with hermes.scope(hermes.profile("p1")):
        mod.core.remember_home()
        session.set("a turn of p1")
        caller = contextvars.copy_context()
    mod.core.remember_home()
    mod._watcher._thread = threading.Thread(target=lambda: caller.run(mod._watcher._loop), daemon=True)
    mod._watcher._thread.start()
    steps(mod, 2)
    assert mod._test.errors == []
    assert seen == [None] * 4


def test_settings_of_one_home_never_drive_another(hermes, load):
    mod = load("conf")
    mod._kanban = hw._kanban.__class__(hw._kanban.__code__, mod.__dict__)   # the real factory, on this copy
    p1, p2 = hermes.profile("p1"), hermes.profile("p2")
    with hermes.scope(hermes.default):
        mod.register(ctx(board="main", path_settle_s=5, terminal_hint=False))
    with hermes.scope(p1):
        mod.register(ctx(board="one", path_settle_s=7))
    with hermes.scope(p2):
        mod.register(ctx())

    def seen(home):
        with hermes.scope(home):
            hint = mod.terminal_hint(command="nohup x &", output="", returncode=0)
            return mod._kanban().board, mod._settle_s(), hint is not None
    assert seen(None) == ("main", 5.0, False)
    assert seen(p1) == ("one", 7.0, True)
    assert seen(p2) == (core.BOARD, core.PATH_SETTLE_S, True)


def test_wake_list_never_shows_or_cancels_another_profiles_watch(hermes, load, tmp_path, monkeypatch):
    mod = load("list")
    p1, p2 = hermes.profile("p1"), hermes.profile("p2")
    res = park(mod, p1, hermes, tmp_path / "f")
    monkeypatch.setattr(mod, "_getenv", lambda n, d="": {"HERMES_SESSION_PLATFORM": "matrix",
                                                        "HERMES_SESSION_CHAT_ID": "!room"}.get(n, d))
    for h in (p2, None):                                     # same platform + chat id, other profile
        with hermes.scope(h):
            assert json.loads(mod.wake_list({}))["watches"] == []
            assert not json.loads(mod.wake_list({"cancel": res["watch_id"]}))["ok"]
    assert states(hermes, p1) == ["pending"]
    with hermes.scope(p1):
        assert [w["id"] for w in json.loads(mod.wake_list({}))["watches"]] == [res["watch_id"]]
        assert json.loads(mod.wake_list({"cancel": res["watch_id"]}))["ok"]


def test_unusable_data_dir_never_falls_back_to_another_profiles_watches(hermes, load, tmp_path, monkeypatch):
    mod = load("fallback")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(mod, "_getenv", lambda n, d="": {"HERMES_SESSION_PLATFORM": "matrix",
                                                        "HERMES_SESSION_CHAT_ID": "!room"}.get(n, d))
    p1 = hermes.profile("p1")
    (p1 / "plugin-data").write_text("not a directory")
    with hermes.scope(p1):
        for call in (lambda: mod.wake_list({}), lambda: mod.wake_me_when({"path": str(tmp_path / "f")})):
            with pytest.raises(OSError):
                call()
    assert not (tmp_path / ".hermes").exists()


def test_own_profile_with_broken_storage_never_reaches_the_default_homes_watches(hermes, load, tmp_path, monkeypatch):
    """The process itself runs as p1; ~/.hermes, where a fallback would look, has a watch of this chat."""
    mod = load("own")
    monkeypatch.setenv("HOME", str(tmp_path))
    default = hermes.default = tmp_path / ".hermes"
    wid = park(mod, None, hermes, tmp_path / "f")["watch_id"]
    hermes.default = p1 = hermes.profile("p1")
    (p1 / "plugin-data").write_text("not a directory")
    monkeypatch.setattr(mod, "_getenv", lambda n, d="": {"HERMES_SESSION_PLATFORM": "matrix",
                                                        "HERMES_SESSION_CHAT_ID": "!room"}.get(n, d))
    for call in (lambda: mod.wake_list({}), lambda: mod.wake_list({"cancel": wid}),
                 lambda: mod.wake_me_when({"path": str(tmp_path / "g")})):
        try:
            out = json.loads(call())
        except OSError:                                      # raised or returned: an error, never an answer
            continue
        assert not out["ok"] and "plugin-data" in out["error"]
    with sqlite3.connect(hermes.db(default)) as c:
        assert list(c.execute("SELECT id, state, outcome FROM watches")) == [(wid, "pending", None)]


@pytest.mark.parametrize("session_profile,home,want", [
    ("", "p1", "p1"),                # served profile, session names none: the process's name would be wrong
    ("p1", "p1", "p1"),
    ("routed", "p1", "routed"),      # an explicit session profile always wins
    ("", None, None),                # the process's own home: left to the CLI, as before
], ids=["unnamed", "named", "explicit", "own-home"])
def test_subscription_carries_the_profile_of_the_session(hermes, load, tmp_path, monkeypatch, session_profile,
                                                         home, want):
    mod = load("owner")
    p1 = hermes.profile("p1")
    with hermes.scope(hermes.default):
        mod.register(ctx(profile_name="default"))
    with hermes.scope(p1):
        mod.register(ctx(profile_name="p1"))
    env = {"HERMES_SESSION_PLATFORM": "matrix", "HERMES_SESSION_CHAT_ID": "!r",
           "HERMES_SESSION_PROFILE": session_profile}
    monkeypatch.setattr(mod, "_getenv", lambda n, d="": env.get(n, d))
    with hermes.scope(p1 if home else None):
        assert json.loads(mod.wake_me_when({"path": str(tmp_path / "f")}))["ok"]
    (_, origin), = mod._test.kanban.subscribed
    assert origin.get("profile") == want
    args = core.subscribe_args("t", origin)
    assert (args[args.index("--notifier-profile") + 1] if "--notifier-profile" in args else None) == want


@pytest.mark.parametrize("kanban_home", ["", "elsewhere"], ids=["default-root", "HERMES_KANBAN_HOME"])
def test_kanban_children_keep_the_process_home(hermes, tmp_path, monkeypatch, kanban_home):
    """The board is found from the process environment, so every profile reaches the same one."""
    monkeypatch.setenv("HERMES_HOME", str(hermes.default))
    monkeypatch.setenv("HERMES_KANBAN_HOME", kanban_home and str(tmp_path / kanban_home))
    own = core.board_home()
    with hermes.scope(hermes.profile("p1")):
        env = core.child_env()                               # a child has no override, only this
        assert core.board_home() == own == os.path.realpath(env["HERMES_KANBAN_HOME"] or env["HERMES_HOME"])

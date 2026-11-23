"""Where settle windows, profiles and closed cards meet. Our clocks, a stepped watcher thread, no sleeps."""
import contextvars
import importlib.util
import itertools
import json
import sqlite3
import sys
from pathlib import Path
from types import FunctionType, SimpleNamespace

import pytest

hw = sys.modules["hermes_wake"]
core = hw.core
T0, DEFAULT_S = 1_800_000_000.0, int(core.PATH_SETTLE_S)


def _sibling(name):  # the stand-ins of another test file; its tests are not collected again
    spec = importlib.util.spec_from_file_location(f"hw_merge_{name}", Path(__file__).with_name(f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_profiles, _closed = _sibling("test_profiles"), _sibling("test_closed_card")
hermes, load, ctx, park = _profiles.hermes, _profiles.load, _profiles.ctx, _profiles.park


def serve(hermes, load, windows, order=None):  # one module serving every home, on our clock
    mod, clock = load("merge"), [T0]
    mod.core.time = SimpleNamespace(time=lambda: clock[0])      # this copy's core only
    homes = {n: hermes.default if n == "default" else hermes.profile(n) for n in windows}
    for name in order or windows:
        with hermes.scope(homes[name]):
            mod.register(ctx(path_settle_s=windows[name], board=f"board-{name}", hermes_bin="/x"))
    return mod, clock, homes


def run(mod, clock, start, stop):  # one pass per second; {home: [second of each completion]}
    done, completed = {}, mod._test.kanban.completed
    for n in range(start, stop + 1):
        clock[0], before = T0 + n, len(completed)
        mod._test.gate.step()
        for home, _ in completed[before:]:
            done.setdefault(home, []).append(n)
    return done


WINDOWS, SHORT = {"default": 11, "p1": None, "p2": 45}, {"default": 5, "p1": 7, "p2": 9}


@pytest.mark.parametrize("order", list(itertools.permutations(WINDOWS)), ids="-".join)
def test_each_home_completes_once_after_its_own_window(hermes, load, tmp_path, caplog, order):
    mod, clock, homes = serve(hermes, load, WINDOWS, order)
    for name in order:
        park(mod, homes[name], hermes, tmp_path / f"{name}.log")
    with caplog.at_level("WARNING", logger="hermes_wake"):
        mod._test.gate.wait_idle()
        assert run(mod, clock, 0, 60) == {"default": [11], "p1": [DEFAULT_S], "p2": [45]}
    assert mod._test.errors == [] and len([r for r in caplog.records if "path_settle_s" in r.getMessage()]) == 1


def test_null_or_unreadable_settings_of_one_home_stay_there(hermes, load):
    mod, _, homes = serve(hermes, load, SHORT)
    conf = {n: {**mod._DEFAULTS, "path_settle_s": s, "board": f"board-{n}", "hermes_bin": "/x"}
            for n, s in SHORT.items()}
    homes["p3"], conf["p3"] = hermes.profile("p3"), dict(mod._DEFAULTS)

    def unreadable(key, default=None):
        raise RuntimeError("no config")
    for name, get in (("p3", unreadable), ("p1", lambda k, default=None: None), ("p2", unreadable),
                      ("default", lambda k, default=None: None)):
        with hermes.scope(homes[name]):
            mod.register(SimpleNamespace(get_config=get, register_tool=lambda **kw: None,
                                         register_hook=lambda name, fn: None))
        if get is not unreadable:
            conf[name]["path_settle_s"] = None                  # the only key that takes a null
        for n, home in homes.items():
            with hermes.scope(home):
                assert mod._conf() == conf[n], (name, n)


def test_each_home_is_ticked_in_a_fresh_context_with_its_own_store_kanban_and_window(hermes, load):
    mod, _, homes = serve(hermes, load, {"default": 0, "p1": None, "p2": 2})
    mod._watcher.kanban_factory = FunctionType(hw._kanban.__code__, mod.__dict__)   # the real one
    left_over, ticks = contextvars.ContextVar("left_over", default=None), []

    def tick(store, kanban, log=None, settle_s=None):
        ticks.append((hermes.home(), store.path, kanban.board, settle_s, left_over.get()))
        left_over.set(hermes.home())
    mod.core.tick = tick
    _profiles.steps(mod, 2)
    assert mod._test.errors == [] and ticks == [
        (homes[n], hermes.db(homes[n]), f"board-{n}", s, None)
        for n, s in (("default", 0.0), ("p1", DEFAULT_S), ("p2", 2.0))] * 2


@pytest.mark.parametrize("bad", ["default", "p1", "p2"])
def test_a_home_that_raises_mid_tick_holds_up_no_other(hermes, load, tmp_path, bad):
    mod, clock, homes = serve(hermes, load, SHORT)
    for name in homes:
        park(mod, homes[name], hermes, tmp_path / f"{name}.log")
    real, locked = mod.core.Store.set_extra, [True]

    def set_extra(self, *a, **kw):
        if locked[0] and hermes.home() == homes[bad]:
            raise sqlite3.OperationalError("database is locked")
        return real(self, *a, **kw)
    mod.core.Store.set_extra = set_extra
    mod._test.gate.wait_idle()
    assert run(mod, clock, 0, 12) == {n: [w] for n, w in SHORT.items() if n != bad}
    assert [f"failed in {homes[bad]}: database is locked" in e for e in mod._test.errors] == [True] * 13
    locked[0] = False
    assert run(mod, clock, 13, 40) == {bad: [13 + SHORT[bad]]} and len(mod._test.errors) == 13


ENDINGS = {"blocked": "bytes)", "done": "was already done)", "archived": "was already archived)",
           "missing": "does not exist)", "refused": ""}


@pytest.mark.parametrize("card", ENDINGS)
def test_window_then_card_keeps_extra_and_reads_the_claim_time_once(tmp_path, monkeypatch, card):
    clock, runner = [T0], _closed.FakeRunner()
    for k in core.BOARD_PINS:
        monkeypatch.delenv(k, raising=False)
    root = str(tmp_path.resolve() / "root")
    monkeypatch.setenv("HERMES_KANBAN_HOME", root)
    store, kb, f = core.Store(tmp_path / "w.db"), core.KanbanCLI("wakes", ["hermes"], runner), tmp_path / "out"
    res = core.register_watch(store, kb, "path", str(f), "", _closed.ORIGIN, 1e9)   # T0 is in the future
    wid, tid = res["watch_id"], res["kanban_task"]
    store.set_extra(wid, {"pid_start": "123"})
    want = {"path_initial": None, "board": "wakes", "board_home": root, "pid_start": "123"}
    monkeypatch.setattr(core, "time", SimpleNamespace(time=lambda: clock[0]))
    for n, text in ((0, "x"), (1, None), (2, "x"), (1 + DEFAULT_S, None)):      # opened, dropped, opened, waiting
        clock[0] = T0 + n
        f.write_text(text) if text else n == 1 and f.unlink()
        assert core.tick(store, kb) == [] and runner.count("complete") == 0
        assert want.items() <= json.loads(store.get(wid)["_extra"]).items()
    runner.cards[tid] = card if card in core.CLOSED_STATES else "blocked"
    if card == "missing":
        del runner.cards[tid]                                   # believed only with board + board_home intact
    if card == "refused":
        runner.override["complete"] = lambda t: _closed.result(1, "", "database is locked\n")
    reads = itertools.count(2 + DEFAULT_S)                      # a second reading would not match the claim
    monkeypatch.setattr(core, "time", SimpleNamespace(time=lambda: T0 + next(reads)))
    assert core.tick(store, kb) == ([] if card == "refused" else [wid])
    row = store.get(wid)
    assert card == "refused" or row["claimed_at"] == T0 + next(reads) - 1   # the last reading of the pass
    assert (row["state"], row["attempts"]) == (("pending", 1) if card == "refused" else ("done", 0))
    assert (row["outcome"] or "").endswith(ENDINGS[card]) and want.items() <= json.loads(row["_extra"]).items()

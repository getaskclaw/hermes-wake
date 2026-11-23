"""hermes-wake core: persistent watch store, completion conditions, kanban CLI bridge, watcher.

The only Hermes import is the public ``hermes_constants`` (which home is this?), and it is optional,
so the module is unit-testable on its own. Kanban is driven only through the documented
``hermes kanban`` CLI (user-guide/features/kanban.md).
"""
from __future__ import annotations

import contextvars
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

BOARD = "hermes-wake"
POLL_S = 15.0
LEASE_S = 300.0          # a claim older than this is considered abandoned (process died)
DEFAULT_MAX_WAIT_S = 24 * 3600
PATH_SETTLE_S = 2 * POLL_S  # a path must hold the same mtime+size this long (wall clock) to fire
EXITED_STATES = ("Z", "X", "x")  # /proc/<pid>/stat field 3: zombie / dead

ORIGIN_ENV = {
    "platform": "HERMES_SESSION_PLATFORM",
    "chat_id": "HERMES_SESSION_CHAT_ID",
    "thread_id": "HERMES_SESSION_THREAD_ID",
    "chat_type": "HERMES_SESSION_CHAT_TYPE",
    "user_id": "HERMES_SESSION_USER_ID",
    "user_id_alt": "HERMES_SESSION_USER_ID_ALT",
    "parent_chat_id": "HERMES_SESSION_PARENT_CHAT_ID",
    "scope_id": "HERMES_SESSION_SCOPE_ID",
    "profile": "HERMES_SESSION_PROFILE",
    "session_id": "HERMES_SESSION_ID",
    "session_key": "HERMES_SESSION_KEY",
}
NON_MESSAGING = {"", "api_server", "cli", "codex", "desktop", "gateway", "kanban", "local",
                 "tool", "tui", "webhook"}
CHAT_TYPES = ("dm", "group", "channel", "thread")
CHILD_DENIED = "delegate_task child"
CANNOT_COMPLETE = "(unknown id or terminal state)"
CLOSED_STATES = ("done", "archived")
MISSING = "missing"
# Set in dispatched workers and delegated children: there the CLI may read a pinned board file
# instead of the --board it is given.
BOARD_PINS = ("HERMES_KANBAN_DB", "HERMES_KANBAN_TASK", "HERMES_DELEGATED_CHILD_CONTEXT")
logger = logging.getLogger("hermes_wake")
_warned_units: set = set()


class KanbanError(RuntimeError):
    """``output``/``returncode``: what the CLI printed (stderr first, untruncated) and its exit code."""

    def __init__(self, msg: str, output: str = "", returncode: Optional[int] = None):
        super().__init__(msg)
        self.output, self.returncode = output, returncode


class SubagentError(KanbanError):
    pass


# --------------------------------------------------------------------------- Hermes homes
# One process may serve several profiles, each with its own home and its own watches.db. The active
# home is a context variable that a new thread does not inherit, so the watcher remembers every home
# it was started in or asked to watch in, and enters each one to poll it. Used as an ordered set.
_homes: dict = {}


def current_home() -> str:
    """Real path of the Hermes home this context runs in, "" outside a Hermes install."""
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        return ""
    return os.path.realpath(get_hermes_home())


def process_home() -> str:
    """The home of the process itself: what a context with no override resolves."""
    return contextvars.Context().run(current_home)


def remember_home() -> None:
    _homes[current_home()] = None


def enter_home(home: str) -> bool:
    """Make ``home`` the current home of this context. The process's own home needs no override.

    False if the home is gone: polling a deleted profile would create its directory again.
    """
    if not home or home == current_home():
        return True
    if not os.path.isdir(home):
        return False
    from hermes_constants import set_hermes_home_override
    set_hermes_home_override(home)
    return True


# --------------------------------------------------------------------------- origin
def capture_origin(getenv: Callable[[str, str], str]) -> dict:
    o = {k: (getenv(v, "") or "").strip() for k, v in ORIGIN_ENV.items()}
    return {k: v for k, v in o.items() if v}


def origin_is_wakeable(origin: dict) -> bool:
    return bool(origin.get("chat_id")) and origin.get("platform", "").lower() not in NON_MESSAGING


# --------------------------------------------------------------------------- kanban CLI
def hermes_cmd(configured: str = "") -> list:
    if configured:
        return [configured]
    found = shutil.which("hermes")
    return [found] if found else [sys.executable, "-m", "hermes_cli.main"]


def child_env() -> dict:
    """Env for our own ``hermes`` subprocesses: never start a nested watcher there."""
    return {**os.environ, "HERMES_WAKE_NO_WATCHER": "1"}


class KanbanCLI:
    """Thin wrapper over the public ``hermes kanban`` CLI. ``runner`` is injectable for tests."""

    def __init__(self, board: str = BOARD, hermes: Optional[list] = None, runner=subprocess.run):
        self.board = board
        self.hermes = hermes or hermes_cmd()
        self.runner = runner

    def _run(self, args: list, board: bool = True) -> str:
        cmd = [*self.hermes, "kanban", *(["--board", self.board] if board else []), *args]
        r = self.runner(cmd, capture_output=True, text=True, timeout=60, env=child_env())
        out = ((r.stderr or "") + (r.stdout or "")).strip()
        if r.returncode != 0:
            if CHILD_DENIED in out:
                raise SubagentError(out)
            raise KanbanError(f"hermes kanban {args[0]} failed rc={r.returncode}: {out[:300]}", out, r.returncode)
        return r.stdout or ""

    def ensure_board(self) -> None:
        cmd = [*self.hermes, "kanban", "boards", "create", self.board, "--name", "Hermes wake"]
        r = self.runner(cmd, capture_output=True, text=True, timeout=60, env=child_env())
        out = ((r.stderr or "") + (r.stdout or ""))
        if r.returncode != 0 and CHILD_DENIED in out:
            raise SubagentError(out.strip())
        if r.returncode != 0 and "exist" not in out.lower():
            raise KanbanError(f"board create failed: {out.strip()[:300]}")

    def create_parked(self, watch_id: str, title: str) -> str:
        out = self._run(["create", title[:120], "--initial-status", "blocked",
                         "--created-by", "hermes-wake", "--idempotency-key", f"hermes-wake:{watch_id}",
                         "--json", "--body",
                         "Parked wake card owned by the hermes-wake plugin. Never dispatched; the "
                         "plugin completes it when the watched work ends, which wakes the origin session."])
        try:
            return str(json.loads(out)["id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise KanbanError(f"unexpected create output: {out[:200]}") from exc

    def subscribe_wake(self, task_id: str, origin: dict) -> None:
        self._run(subscribe_args(task_id, origin))

    def unsubscribe(self, task_id: str, origin: dict) -> None:
        a = ["notify-unsubscribe", task_id, "--platform", origin["platform"], "--chat-id", origin["chat_id"]]
        if origin.get("thread_id"):
            a += ["--thread-id", origin["thread_id"]]
        self._run(a)

    def archive(self, task_id: str) -> None:
        self._run(["archive", task_id])

    def complete(self, task_id: str, summary: str, metadata: dict) -> None:
        self._run(["complete", task_id, "--force", "--summary", summary[:1500],
                   "--metadata", json.dumps(metadata)])

    def task_status(self, task_id: str) -> Optional[str]:
        """The card's status, None if this board says it has no such card. Raises if unknown."""
        try:
            out = self._run(["show", task_id, "--json"])
        except KanbanError as exc:
            if exc.returncode == 1 and f"no such task: {task_id}" in exc.output.splitlines():
                return None
            raise
        try:
            task = json.loads(out)["task"]
            if task["id"] == task_id and isinstance(task["status"], str):
                return task["status"]
        except (ValueError, KeyError, TypeError):
            pass
        raise KanbanError(f"unexpected show output: {out[:200]}")


def board_home() -> str:
    """Where our ``hermes`` children find the boards: they inherit this process's environment."""
    home = os.environ.get("HERMES_KANBAN_HOME", "").strip()
    if not home:
        try:
            from hermes_constants import get_default_hermes_root
        except ImportError:
            return ""
        home = get_default_hermes_root()
    return os.path.realpath(os.path.expanduser(home))


def sees_board_of(watch: dict, kanban: KanbanCLI) -> bool:
    """Whether ``kanban`` is known to read the board this watch's card was created on.

    A watch saved by an older version does not say (``board`` or ``board_home`` is absent, or not a
    non-empty string). The settings may have changed since, so its board is unknown: never a match.
    """
    recorded = (watch.get("board"), watch.get("board_home"))
    return (not any(os.environ.get(k, "").strip() for k in BOARD_PINS)
            and all(isinstance(v, str) and v for v in recorded)
            and recorded == (kanban.board, board_home()))


def subscribe_args(task_id: str, origin: dict) -> list:
    a = ["notify-subscribe", task_id, "--platform", origin["platform"], "--chat-id", origin["chat_id"],
         "--delivery-mode", "wake"]
    for key, flag in (("thread_id", "--thread-id"), ("user_id", "--user-id"),
                      ("user_id_alt", "--user-id-alt"), ("chat_type", "--chat-type"),
                      ("parent_chat_id", "--parent-chat-id"), ("scope_id", "--guild-id"),
                      ("profile", "--notifier-profile")):
        v = origin.get(key)
        if not v or (key == "chat_type" and v not in CHAT_TYPES):
            continue
        a += [flag, v]
    return a


# --------------------------------------------------------------------------- conditions
def proc_start_time(pid: int) -> Optional[str]:
    """Field 22 of /proc/<pid>/stat; guards against PID reuse. None if the pid is gone.

    A zombie (state Z) or dead (X/x) process has exited even though its /proc entry lingers
    until the parent reaps it, so it also counts as gone.
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    fields = raw.rsplit(")", 1)[1].split()
    if fields[0] in EXITED_STATES:
        return None
    return fields[19]


def _warn_once(unit: str, msg: str) -> None:
    if unit not in _warned_units:
        _warned_units.add(unit)
        logger.warning("hermes-wake: %s", msg)


def unit_state(unit: str, runner=subprocess.run, scope: str = "") -> Optional[dict]:
    """ActiveState/LoadState/Result/ExecMainStatus, trying the user manager then the system one.

    Returns None ("unknown, keep watching") unless some systemctl call succeeded (rc 0) and
    printed a LoadState. A failed, empty or timed-out query never means "finished".
    ``scope`` ("user"/"system") pins the query to the manager that owned the unit at
    registration, so a hiccup in that manager can't be masked by "not-found" from the other.
    """
    answered = None
    errors = []
    scopes = {"user": [["--user"]], "system": [[]]}.get(scope, [["--user"], []])
    for scope in scopes:
        try:
            r = runner(["systemctl", *scope, "show", unit, "-p",
                        "LoadState,ActiveState,SubState,Result,ExecMainStatus"],
                       capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{'user' if scope else 'system'}: {exc}")
            continue
        if getattr(r, "returncode", 1) != 0:
            errors.append(f"{'user' if scope else 'system'}: rc={r.returncode}")
            continue
        props = dict(line.split("=", 1) for line in (r.stdout or "").splitlines() if "=" in line)
        if not props.get("LoadState"):
            errors.append(f"{'user' if scope else 'system'}: no LoadState in output")
            continue
        props["scope"] = "user" if scope else "system"
        if props["LoadState"] == "loaded":
            return props
        answered = answered or props
    if answered is None:
        _warn_once(unit, f"systemctl show {unit} gave no usable answer ({'; '.join(errors)}); "
                         "treating the unit as still running")
    return answered


def _unit_outcome(target: str, s: Optional[dict]) -> Optional[str]:
    if s is None:
        return None
    if s.get("LoadState") == "not-found":
        return f"unit {target} finished and was unloaded"
    if s.get("LoadState") == "loaded" and s.get("ActiveState") in ("inactive", "failed"):
        return (f"unit {target} {s.get('ActiveState')} (result={s.get('Result', '?')}, "
                f"exit={s.get('ExecMainStatus', '?')})")
    return None


def path_stat(target: str) -> Optional[list]:
    try:
        st = os.stat(target)
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size]


def finite_number(v) -> Optional[float]:
    """``v`` as a float if it is a real, finite int/float (not a bool), else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except OverflowError:  # int too large for a float
        return None
    return f if math.isfinite(f) else None


def _seen_since(seen, cur: list) -> Optional[float]:
    """First-observed time if ``seen`` records the current value with a valid timestamp, else None."""
    if not isinstance(seen, list) or len(seen) < 3 or seen[:2] != cur:
        return None
    first = finite_number(seen[2])
    return first if first is not None and first > 0 else None


def check(watch: dict, runner=subprocess.run, now: Optional[float] = None,
          settle_s: Optional[float] = None) -> Optional[str]:
    """Return a human outcome string when the watched work is over, else None.

    Path watches may update ``watch["path_seen"]`` (persisted by ``tick``) to
    ``[mtime_ns, size, first_seen]``: a path fires only when it is new or changed since
    registration, a later tick sees the same mtime+size, and at least ``settle_s`` seconds
    (default ``PATH_SETTLE_S``) of wall clock passed since that value was first observed.
    The timestamp lives in the store, so ticks from several processes share one window.
    A legacy ``[mtime_ns, size]`` entry or an invalid timestamp counts as observed just now.

    The clock is read on both sides of the stat: a window starts no earlier than the stat that
    opened it, and is judged by a time no later than the stat that closes it. A stall around the
    stat is therefore not itself counted as time held still, but one in the pass that opens the
    window can still shorten it in one case (README, limits). ``watch["path_settled"]`` is set
    when the outcome rests on the stored window start (``tick`` then guards the claim with it).
    """
    fixed = now
    clock = time.time if fixed is None else lambda: fixed
    now = clock()
    settle_s = PATH_SETTLE_S if settle_s is None else settle_s
    kind, target = watch["kind"], watch["target"]
    if kind == "pid":
        st = proc_start_time(int(target))
        if st is None or st != watch.get("pid_start"):
            return f"process {target} exited"
    elif kind == "path":
        cur = path_stat(target)
        observed = clock()
        baseline = watch.get("path_initial")  # [mtime_ns, size] at registration, or None
        if cur is not None and cur != baseline:
            seen = watch.get("path_seen")
            first = _seen_since(seen, cur)
            if first is not None and first <= now:
                if now - first >= settle_s:
                    watch["path_settled"] = True
                    return f"{target} {'changed' if baseline else 'appeared'} ({cur[1]} bytes)"
            else:  # new value, legacy/invalid entry, or clock went backwards: (re)start the window
                watch["path_seen"] = [*cur, observed]
        else:
            watch.pop("path_seen", None)
    elif kind == "unit":
        out = _unit_outcome(target, unit_state(target, runner, watch.get("unit_scope", "")))
        if out:
            return out
    if now - watch["created_at"] > watch["max_wait_s"]:
        return f"gave up waiting after {int(watch['max_wait_s'])}s ({kind} {target} still running)"
    return None


def validate_target(kind: str, target: str, runner=subprocess.run) -> dict:
    """Pre-flight; returns extra fields to persist, raises ValueError on a bad target."""
    if kind == "pid":
        if not re.fullmatch(r"\d+", target):
            raise ValueError("pid must be an integer")
        st = proc_start_time(int(target))
        if st is None:
            raise ValueError(f"pid {target} is not running")
        return {"pid_start": st}
    if kind == "unit":
        if not re.fullmatch(r"[\w@.:\-\\]+", target):
            raise ValueError("invalid unit name")
        s = unit_state(target, runner)
        if s is None:
            raise ValueError(f"could not query systemd for {target} (systemctl failed or timed out)")
        if s.get("LoadState") != "loaded":
            raise ValueError(f"unit {target} is not loaded (already finished, or wrong name?)")
        return {"unit_scope": s.get("scope", "")}
    if kind == "path":
        if not os.path.isabs(target):
            raise ValueError("path must be absolute")
        return {"path_initial": path_stat(target)}
    raise ValueError(f"unknown kind {kind}")


# --------------------------------------------------------------------------- store
class Store:
    """SQLite watch table. State machine: pending -> claimed -> done (claim is atomic)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS watches (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL, note TEXT,
                extra TEXT NOT NULL DEFAULT '{}', origin TEXT NOT NULL, task_id TEXT,
                state TEXT NOT NULL DEFAULT 'pending', claimed_at REAL, created_at REAL NOT NULL,
                max_wait_s REAL NOT NULL, outcome TEXT, last_error TEXT, attempts INTEGER DEFAULT 0)""")

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def add(self, kind, target, note, extra, origin, max_wait_s, task_id=None, now=None) -> str:
        wid = uuid.uuid4().hex[:12]
        with self._conn() as c:
            c.execute("INSERT INTO watches (id,kind,target,note,extra,origin,task_id,created_at,max_wait_s)"
                      " VALUES (?,?,?,?,?,?,?,?,?)",
                      (wid, kind, target, note, json.dumps(extra), json.dumps(origin), task_id,
                       time.time() if now is None else now, float(max_wait_s)))
        return wid

    def set_task(self, wid, task_id):
        with self._conn() as c:
            c.execute("UPDATE watches SET task_id=? WHERE id=?", (task_id, wid))

    def set_extra(self, wid, updates: dict, expected: Optional[str] = None) -> bool:
        """Merge ``updates`` into ``extra`` by compare-and-set; False if nothing was written.

        ``expected`` is the raw ``extra`` text the caller read (``row["_extra"]``); if another
        process has changed it since, the write is dropped. Default: the text read just now.
        """
        with self._conn() as c:
            if expected is None:
                r = c.execute("SELECT extra FROM watches WHERE id=?", (wid,)).fetchone()
                if r is None:
                    return False
                expected = r["extra"]
            extra = json.loads(expected or "{}")
            extra.update(updates)
            return c.execute("UPDATE watches SET extra=? WHERE id=? AND extra=?",
                             (json.dumps(extra), wid, expected)).rowcount == 1

    def delete(self, wid):
        with self._conn() as c:
            c.execute("DELETE FROM watches WHERE id=?", (wid,))

    def get(self, wid) -> Optional[dict]:
        with self._conn() as c:
            r = c.execute("SELECT * FROM watches WHERE id=?", (wid,)).fetchone()
        return _row(r) if r else None

    def active(self, now=None) -> list:
        """Pending watches plus claims whose lease expired (their process died mid-complete)."""
        now = time.time() if now is None else now
        with self._conn() as c:
            rows = c.execute("SELECT * FROM watches WHERE task_id IS NOT NULL AND (state='pending' OR "
                             "(state='claimed' AND claimed_at < ?))", (now - LEASE_S,)).fetchall()
        return [_row(r) for r in rows]

    def list(self, include_done=False) -> list:
        q = "SELECT * FROM watches" + ("" if include_done else " WHERE state!='done'")
        with self._conn() as c:
            return [_row(r) for r in c.execute(q + " ORDER BY created_at").fetchall()]

    def claim(self, wid, prev_state, prev_claimed_at, now=None, extra: Optional[str] = None) -> bool:
        """Atomic claim. With ``extra``, also require the stored raw ``extra`` to still equal it."""
        now = time.time() if now is None else now
        with self._conn() as c:
            cur = c.execute("UPDATE watches SET state='claimed', claimed_at=? WHERE id=? AND state=? "
                            "AND claimed_at IS ? AND (? IS NULL OR extra=?)",
                            (now, wid, prev_state, prev_claimed_at, extra, extra))
            return cur.rowcount == 1

    # A claim is identified by its ``claimed_at``: a row can only be claimed again after our own
    # release or a full lease later. False means the claim is no longer ours; nothing was written.
    def finish(self, wid, outcome, claimed_at=None) -> bool:
        with self._conn() as c:
            return c.execute("UPDATE watches SET state='done', outcome=? WHERE id=? AND state='claimed' "
                             "AND (? IS NULL OR claimed_at=?)",
                             (outcome, wid, claimed_at, claimed_at)).rowcount == 1

    def release(self, wid, error, claimed_at=None) -> bool:
        with self._conn() as c:
            return c.execute("UPDATE watches SET state='pending', claimed_at=NULL, last_error=?, "
                             "attempts=attempts+1 WHERE id=? AND state='claimed' "
                             "AND (? IS NULL OR claimed_at=?)",
                             (error[:500], wid, claimed_at, claimed_at)).rowcount == 1

    def cancel(self, wid) -> bool:
        with self._conn() as c:
            return c.execute("UPDATE watches SET state='done', outcome='cancelled' WHERE id=? AND "
                             "state='pending'", (wid,)).rowcount == 1


def _row(r) -> dict:
    d = dict(r)
    d["origin"] = json.loads(d["origin"])
    raw = d.pop("extra")
    d.update(json.loads(raw or "{}"))
    d["_extra"] = raw  # exact stored text, for compare-and-set
    return d


# --------------------------------------------------------------------------- registration + ticks
def register_watch(store: Store, kanban: KanbanCLI, kind: str, target: str, note: str,
                   origin: dict, max_wait_s: float, runner=subprocess.run) -> dict:
    extra = {**validate_target(kind, target, runner), "board": kanban.board, "board_home": board_home()}
    wid = store.add(kind, target, note, extra, origin, max_wait_s)
    try:
        kanban.ensure_board()
        tid = kanban.create_parked(wid, f"wake: {kind} {target}" + (f" - {note}" if note else ""))
        kanban.subscribe_wake(tid, origin)
    except Exception:
        store.delete(wid)
        raise
    store.set_task(wid, tid)
    remember_home()
    return {"watch_id": wid, "kanban_task": tid, "board": kanban.board}


def completion_summary(w: dict, outcome: str) -> str:
    return (f"[hermes-wake] {outcome}\n"
            + (f"note: {w['note']}\n" if w.get("note") else "")
            + f"watch: {w['kind']} {w['target']} (id {w['id']})\n"
            "The background work you asked to be woken for has ended. Check its results and "
            "report back in this conversation.")


def closed_card(kanban: KanbanCLI, w: dict, exc: Exception) -> Optional[str]:
    """Why a failed ``complete`` can never succeed: "done", "archived" or MISSING. None: retry it.

    The refusal only says where to look; the card's own state decides, and a lookup that fails or
    reads another board decides nothing.
    """
    if not isinstance(exc, KanbanError) or CANNOT_COMPLETE not in exc.output:
        return None
    try:
        status = kanban.task_status(w["task_id"])
    except Exception as lookup_exc:
        logger.debug("hermes-wake: show %s failed: %s", w["task_id"], lookup_exc)
        return None
    if status is None:
        return MISSING if sees_board_of(w, kanban) else None
    return status if status in CLOSED_STATES else None


def tick(store: Store, kanban: KanbanCLI, runner=subprocess.run, now=None, log=None,
         settle_s: Optional[float] = None) -> list:
    """One pass. Returns the watch ids finished in this pass. Safe to run in many processes."""
    done = []
    for w in store.active(now):
        seen = w.get("path_seen")
        outcome = check(w, runner, now, settle_s)
        if w.get("path_seen") != seen:
            # Dropped if another process stored a newer observation since our read; the next
            # tick looks again. path_rev makes every write unique, so A -> B -> A is noticed.
            store.set_extra(w["id"], {"path_seen": w.get("path_seen"), "path_rev": uuid.uuid4().hex},
                            expected=w["_extra"])
        if outcome is None:
            continue
        # A settled path is claimed only while the window start it was judged by is still stored.
        claimed_at = time.time() if now is None else now
        if not store.claim(w["id"], w["state"], w["claimed_at"], claimed_at,
                           extra=w["_extra"] if w.get("path_settled") else None):
            continue          # another process got it first, or restarted the window
        # The claim may have waited for the database: the file must still be what was judged.
        if w.get("path_settled") and path_stat(w["target"]) != w["path_seen"][:2]:
            # Before anyone can claim again: the old window is void even if the old value comes back.
            store.set_extra(w["id"], {"path_seen": None, "path_rev": uuid.uuid4().hex}, expected=w["_extra"])
            store.release(w["id"], f"{w['target']} changed while the watch was being claimed", claimed_at)
            continue
        warning = None
        try:
            kanban.complete(w["task_id"], completion_summary(w, outcome),
                            {"hermes_wake": w["id"], "kind": w["kind"], "target": w["target"]})
        except Exception as exc:
            card = closed_card(kanban, w, exc)
            if card is None:  # retried on the next tick
                store.release(w["id"], str(exc), claimed_at)
                if log:
                    log(f"hermes-wake: complete {w['task_id']} failed: {exc}")
                continue
            if card == MISSING:
                outcome += f" (wake not delivered: card {w['task_id']} does not exist)"
                warning = (f"hermes-wake: wake not delivered for watch {w['id']} ({w['kind']} {w['target']}): "
                           f"card {w['task_id']} does not exist")
            else:
                outcome += f" (card {w['task_id']} was already {card})"
        if not store.finish(w["id"], outcome, claimed_at):
            continue          # our lease ran out and the watch moved on without us
        if warning:
            (log or logger.warning)(warning)
        done.append(w["id"])
    return done


class Watcher:
    """Daemon thread that runs ``tick`` every POLL_S seconds in whatever process loaded the plugin.

    Each pass ticks every remembered home in turn; the factories and ``settle_s`` run inside it.
    """

    def __init__(self, store_factory, kanban_factory, interval=POLL_S, log=None,
                 settle_s: "Optional[float | Callable[[], float]]" = None):
        self.store_factory, self.kanban_factory = store_factory, kanban_factory
        self.interval, self.log = interval, log
        self.settle_s = settle_s  # None (module default), a number, or a zero-arg callable
        self._lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()

    def start(self):
        """Also remembers the caller's home, whether or not the thread is already running."""
        remember_home()
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._loop, name="hermes-wake-watcher", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.wait(self.interval):
            homes = list(_homes) or [""]
            for home in homes:
                try:
                    # A fresh context per home: nothing of one profile can reach the next.
                    contextvars.Context().run(self._tick_home, home)
                except Exception as exc:  # never kill the thread, nor hold up the other homes
                    if self.log:
                        where = f" in {home}" if len(homes) > 1 else ""
                        self.log(f"hermes-wake: tick failed{where}: {exc}")

    def _tick_home(self, home):
        if enter_home(home):
            settle = self.settle_s() if callable(self.settle_s) else self.settle_s
            tick(self.store_factory(), self.kanban_factory(), log=self.log, settle_s=settle)

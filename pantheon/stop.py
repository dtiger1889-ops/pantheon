"""Stop Pantheon cleanly: every window, session, helper process and the freeze watcher, nothing
restarted. Both triggers -- the desktop "Stop Pantheon" shortcut (a terminal running
`bin/pantheon --stop` over `ssh -t localhost`) and `R` then `s` in any Pantheon window
(`pantheon/restart.py`, handed to tmux with `run-shell -b`) -- run `bin/pantheon --stop`, which
runs this module in two parts, the same split `pantheon/fullrestart.py` uses:

  1. `prepare` (foreground, in the caller's terminal): take `state/stop.lock` for one operation
     id, wait until every Claude session is between turns (Ctrl+C cancels, nothing is ended),
     ask a yes for each silent session and each running Codex job (nothing that would lose work
     is ended without one), then write `state/stop_snapshot.json` with every Claude conversation
     id so it can be resumed later (`claude --resume <id>`). Every refusal ends nothing.
  2. `run` (detached with `setsid nohup`, so it outlives the tmux server it ends): take the lock
     over, note the freeze watcher and its children, write the watcher's stop marker before
     anything is signalled (`state/health/stop_requested`, so the freeze watcher cannot read the
     stop as a freeze and bring Pantheon back), end the watcher, record
     every process under Pantheon's panes (and under the server, when the server ends with them),
     end Pantheon's own sessions, wait, re-scan for late children, force-end each verified
     survivor by its own Windows pid (no tree kill), end a server left with no session, and
     write `state/stop_result.json`.

Ownership: Pantheon's sessions are the base session and every session in its tmux GROUP (one per
attached client). A session merely named `pantheon-...` outside the group is not Pantheon's; a
window linked into a session that is not Pantheon's is left alone (`kept_linked`); and the server
is ended only when no other session shares it.

Identity: a process is "the same one" only while `/proc/<msys pid>/winpid` still reads the
Windows pid recorded for it and Windows gives the start time recorded for it. It is held open
through the check and the `taskkill` call (pantheon/winproc.py), so its number cannot pass to a
new process in between.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator, NamedTuple, Optional

from . import assistant as assistant_mod
from . import config as config_mod
from . import fullrestart as full_mod
from . import tmuxctl
from . import winproc
from .health import watch as watch_mod
from .models import AgentState

log = logging.getLogger("pantheon.stop")

SNAPSHOT_FILE = "stop_snapshot.json"
RESULT_FILE = "stop_result.json"
LOG_FILE = "stop.log"
LOCK_FILE = "stop.lock"
REOPEN_FILE = "stop_reopen.json"
# How new the tmux session must be for its deck to reopen a stop's sessions: the launcher opens
# the deck right after it makes the session; a deck-only restart later is far past this.
REOPEN_WINDOW_S = 180.0
# Comma-separated Codex job / session ids he said yes to stopping -- never a blanket flag.
CODEX_OK_ENV = "PANTHEON_STOP_CODEX_OK"
OP_ENV = "PANTHEON_STOP_OP"
GRACE_SECONDS = 20.0
WATCHER_WAIT_SECONDS = 15.0
RESULT_WAIT_SECONDS = 120.0
# A lock written this recently is live even when its pid is gone: the hand-off gap between
# `prepare` exiting and `run` taking the lock over.
LOCK_HANDOFF_SECONDS = 60.0
RECHECK_SECONDS = 5.0
POLL_SECONDS = 0.5

TASKKILL = watch_mod.TASKKILL
KILL_TIMEOUT_SECONDS = 30
WATCHER_MODULE = "pantheon.health.watch"
EXIT_RECORD_NAME = "pantheon-exit-record"   # bin/pantheon's server parent ($0 of its bash -c)

REFUSED = "not stopping, nothing was ended: "
ALREADY = "not stopping: a stop is already running"
# tmux did not answer a query: "unknown", never "nothing there" -- nothing is ended on it.
NO_ANSWER = "possible other sessions (tmux did not answer)"
# `run` re-reads the agents before the marker and again right before any session ends.
CHANGED = "something started after you pressed stop; nothing was ended; press stop again"
CHANGED_AFTER_WATCHER = ("something started after you pressed stop; the freeze watcher was already "
                         "ended (pantheon --restart brings it back), nothing else was ended; "
                         "press stop again")
SILENT_TMUX = "tmux did not answer; nothing was ended"
SILENT_TMUX_AFTER_WATCHER = ("tmux did not answer; the freeze watcher was already ended "
                             "(pantheon --restart brings it back), nothing else was ended")
PANES_UNKNOWN = "whose windows are left on the tmux server (tmux did not answer), so nothing in them was ended"
WINDOWS_UNKNOWN = ("the processes in Pantheon's windows (tmux did not say which windows other "
                   "sessions share, so none was ended one by one; the sessions were still ended)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_op() -> str:
    return uuid.uuid4().hex[:12]


def snapshot_path(cfg: config_mod.Config) -> Path:
    return Path(cfg.state_dir) / SNAPSHOT_FILE


def result_path(cfg: config_mod.Config) -> Path:
    return Path(cfg.state_dir) / RESULT_FILE


def lock_path(cfg: config_mod.Config) -> Path:
    return Path(cfg.state_dir) / LOCK_FILE


def _write_json(path: Path, data: dict) -> Path:
    """Atomic (temp file + os.replace); raises OSError."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return path


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_result(cfg: config_mod.Config) -> dict:
    return _read_json(result_path(cfg))


def read_snapshot(cfg: config_mod.Config) -> dict:
    return _read_json(snapshot_path(cfg))


# ------------------------------------------------------------------ reopen on the next start
# The first deck of a fresh tmux session after a stop reopens each saved Claude session (not the
# Assistant: the deck brings that one back itself) on its own conversation, once per stop.

def reopen_path(cfg: config_mod.Config) -> Path:
    return Path(cfg.state_dir) / REOPEN_FILE


def _epoch(iso: str) -> Optional[float]:
    try:
        return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _mtime(path: Path) -> Optional[float]:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def session_created(cfg: config_mod.Config, run: Optional[Callable] = None) -> Optional[float]:
    """When the base tmux session was made (epoch seconds), or None. The target needs the trailing
    colon: `display-message -t =name` answers blank, `-t =name:` answers the session."""
    run = run or tmuxctl.run
    cp = run("display-message", "-p", "-t", f"={cfg.tmux_session}:", "#{session_created}",
             tmux=cfg.tools.tmux)
    try:
        return float((cp.stdout or "").strip()) if _ok(cp) else None
    except ValueError:
        return None


def reopen_due(cfg: config_mod.Config, run: Optional[Callable] = None,
               now: Optional[float] = None) -> list[dict]:
    """The saved sessions to reopen now, or [] -- only when a stop finished, its op was never
    reopened, no full restart came after it (that one reopens its own snapshot), and this tmux
    session was made after the stop and is still new (a deck-only restart later reopens nothing)."""
    result = read_result(cfg)
    op = result.get("op")
    finished = _epoch(result.get("finished_at") or "")
    if not op or finished is None or result.get("refused") or result.get("error"):
        return []
    if _read_json(reopen_path(cfg)).get("op") == op:
        return []
    restart = _mtime(Path(cfg.state_dir) / full_mod.SNAPSHOT_FILE)
    if restart is not None and restart > finished:
        return []
    created = session_created(cfg, run=run)
    now = time.time() if now is None else now
    if created is None or created < finished or now - created > REOPEN_WINDOW_S:
        return []
    return [e for e in result.get("claude") or [] if e.get("role") != "assistant" and e.get("session_id")]


def reopen_after_stop(cfg: config_mod.Config, live_ids: Iterable[str] = (), run: Optional[Callable] = None,
                      start: Optional[Callable] = None, provider=None,
                      now: Optional[float] = None) -> Optional[dict]:
    """Reopen what `reopen_due` names; the op is recorded BEFORE anything opens, so a second deck
    never opens a duplicate. A conversation already running (`live_ids`) is left as it is.
    Returns the record written to `state/stop_reopen.json`, or None when nothing was due."""
    entries = reopen_due(cfg, run=run, now=now)
    if not entries:
        return None
    op = read_result(cfg).get("op")
    record = {"op": op, "started_at": _now_iso(), "resumed": [], "failed": [], "already_open": []}
    try:
        _write_json(reopen_path(cfg), record)
    except OSError:
        log.exception("could not record the reopen for stop %s; reopening nothing", op)
        return None
    live = set(live_ids)
    todo = []
    for entry in entries:
        if entry["session_id"] in live:
            record["already_open"].append(entry)
        elif not entry.get("folder"):
            record["failed"].append({**entry, "message": "no folder saved for it"})
        else:
            todo.append(entry)
    resumed, failed = full_mod.reopen(cfg, {"claude": todo}, provider=provider, start=start)
    record["resumed"] = resumed
    record["failed"] += failed
    record["finished_at"] = _now_iso()
    for f in record["failed"]:
        log.warning("after the stop, did not reopen %s in %s: %s",
                    f.get("session_id"), f.get("folder"), f.get("message"))
    try:
        _write_json(reopen_path(cfg), record)
    except OSError:
        log.exception("could not write %s", reopen_path(cfg))
    return record


def reopen_message(record: Optional[dict]) -> tuple[str, bool]:
    """(one status line for the deck, whether it is a warning)."""
    if not record:
        return "", False
    resumed = record.get("resumed") or []
    parts = [f"after the stop: {len(resumed)} session{'s' if len(resumed) != 1 else ''} "
             f"back on their conversations"]
    failed = record.get("failed") or []
    if failed:
        parts.append("did NOT reopen: " + "; ".join(
            f"{f.get('window_name') or '?'} ({f.get('session_id')})" for f in failed))
    return " | ".join(parts), bool(failed)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False
    return True


def _ok(cp) -> bool:
    return getattr(cp, "returncode", 1) == 0


# --------------------------------------------------------------------------- the lock


def _lock_age(data: dict, now: float) -> float:
    try:
        at = datetime.strptime(str(data.get("at")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return float("inf")
    return now - at.timestamp()


def lock_is_live(data: dict, alive: Callable[[int], bool] = _pid_alive,
                 now: Optional[float] = None) -> bool:
    """Live = its pid is alive, OR it was written under 60 s ago. Never expired by age alone: a
    prepare waiting on a long turn keeps its lock."""
    try:
        holder = int(data.get("pid"))
    except (TypeError, ValueError):
        holder = 0
    if holder > 0 and alive(holder):
        return True
    return _lock_age(data, time.time() if now is None else now) < LOCK_HANDOFF_SECONDS


def take_lock(cfg: config_mod.Config, op: str, pid: Optional[int] = None,
              alive: Callable[[int], bool] = _pid_alive, now: Optional[float] = None) -> bool:
    """`state/stop.lock` for this operation (O_CREAT|O_EXCL). False = a live stop holds it."""
    path = lock_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps({"op": op, "pid": pid if pid is not None else os.getpid(), "at": _now_iso()})
    for _ in range(2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            held = _read_json(path)
            if held and lock_is_live(held, alive, now):
                return False
            log.info("replacing a stale stop lock: %s", held)
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        return True
    return False


def take_over_lock(cfg: config_mod.Config, op: str, pid: Optional[int] = None) -> bool:
    """`run --op`: the lock must carry this op; it is then rewritten under run's own pid
    (temp file + os.replace), so a second stop sees a live holder while run works."""
    path = lock_path(cfg)
    if _read_json(path).get("op") != op:
        return False
    try:
        _write_json(path, {"op": op, "pid": pid if pid is not None else os.getpid(), "at": _now_iso()})
    except OSError:
        log.exception("could not take the stop lock over")
        return False
    return True


def release_lock(cfg: config_mod.Config, op: str) -> None:
    path = lock_path(cfg)
    if _read_json(path).get("op") == op:
        try:
            path.unlink()
        except OSError:
            pass


# --------------------------------------------------------------------------- prepare


def approved_codex_ids() -> set[str]:
    return {p.strip() for p in os.environ.get(CODEX_OK_ENV, "").split(",") if p.strip()}


def running_codex(rows: Iterable[AgentState], session: str) -> list[AgentState]:
    return [r for r in full_mod.codex_rows(rows, session) if r.status in full_mod.CODEX_RUNNING]


def codex_ids(row: AgentState) -> list[str]:
    """The ids a yes to this job is given under (job id first, then the session id)."""
    return [i for i in (row.job_id, row.session_id) if i]


def _codex_ok(row: AgentState, ok: set[str]) -> bool:
    return any(i in ok for i in codex_ids(row))


def _codex_key(row: AgentState) -> str:
    return row.job_id or row.session_id or ""


def codex_label(row: AgentState) -> str:
    name = row.window_name or row.job_id or row.project or "?"
    where = f"window {row.window_index} " if row.window_index is not None else ""
    return f"{where}{name} (Codex, {row.status.label})"


def build_snapshot(cfg: config_mod.Config, rows: Iterable[AgentState], op: str,
                   assistant_state: Optional[dict] = None, silent_yes: Iterable[str] = (),
                   codex_yes: Iterable[str] = ()) -> dict:
    """Like `fullrestart.build_snapshot`, but nothing refuses a stop (nothing is reopened): a
    known id with no folder is kept with `folder: null`; a Claude window with no id is listed
    under `no_id`. `consent` records what prepare's yes covered, apart from the resume list:
    every Claude conversation id and no-id pane in the session, the silent ids that got a yes
    (`silent_yes`), and the exact key (`_codex_key`) of each running Codex job that got one
    (`codex_yes`). `run` ends nothing outside it."""
    rows = list(rows)
    session = cfg.tmux_session
    if assistant_state is None:
        try:
            assistant_state = (assistant_mod.read_state(cfg)
                               if cfg.assistant_settings().enabled else {})
        except Exception:
            log.exception("could not read the Assistant's state")
            assistant_state = {}
    claude, no_id = [], []
    for row in full_mod.claude_rows(rows, session):
        if not full_mod.has_conversation_id(row):
            no_id.append(full_mod.label(row))
            continue
        folder = row.cwd or None
        claude.append({
            "session_id": row.session_id,
            "folder": folder,
            "window_name": row.window_name or (Path(folder).name if folder else ""),
            "window_index": row.window_index,
            "role": "assistant" if assistant_state and assistant_mod.owns(row, assistant_state) else "session",
        })
    codex = full_mod.build_snapshot(cfg, rows, assistant_state=assistant_state)[0]["codex"]
    claude_rows = full_mod.claude_rows(rows, session)
    consent = {
        "claude": sorted({r.session_id for r in claude_rows if full_mod.has_conversation_id(r)}),
        "no_id_panes": sorted({r.tmux_pane for r in claude_rows
                               if not full_mod.has_conversation_id(r) and r.tmux_pane}),
        "silent_ok": sorted(set(silent_yes)),
        "codex_jobs": sorted(set(codex_yes)),
    }
    return {"op": op, "written_at": _now_iso(), "tmux_session": session,
            "claude": claude, "codex": codex, "no_id": no_id, "consent": consent}


def _has_session(cfg: config_mod.Config, run: Callable) -> bool:
    try:
        return _ok(run("has-session", "-t", f"={cfg.tmux_session}", tmux=cfg.tools.tmux))
    except Exception:
        log.exception("could not ask tmux for the session")
        return False


def prepare(cfg: config_mod.Config, wait: bool = True,
            rows_source: Optional[Callable[[], list[AgentState]]] = None,
            say: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep,
            confirm: Optional[Callable[[list[str], str], bool]] = None,
            op: Optional[str] = None, run: Optional[Callable] = None) -> int:
    """Step 1. 0 = the snapshot is written and the stop may go ahead; anything else = nothing was
    ended (2 the snapshot would not write, 3 a session is mid-turn under `--no-wait`, 4 a yes is
    missing, 5 another stop is running, 130 cancelled). `confirm(labels, question)` asks; None =
    there is no one to ask. The lock stays held on 0 (`run` takes it over) and is released on
    every refusal."""
    op = op or new_op()
    run = run or tmuxctl.run
    if not take_lock(cfg, op):
        say(ALREADY)
        return 5
    code = 1
    try:
        code = _prepare(cfg, op, wait, rows_source, say, sleep, confirm, run)
    finally:
        if code != 0:
            release_lock(cfg, op)
    return code


def _prepare(cfg, op, wait, rows_source, say, sleep, confirm, run) -> int:
    session = cfg.tmux_session
    if not _has_session(cfg, run):
        return _write(cfg, build_snapshot(cfg, [], op, assistant_state={}), say)
    source = rows_source or (lambda: full_mod.current_rows(cfg))
    try:
        if cfg.assistant_settings().enabled:
            assistant_mod.learn(cfg)
    except Exception:
        log.exception("could not refresh the Assistant's saved id")
    if wait:
        try:
            rows = full_mod.wait_until_settled(cfg, source, say=say, sleep=sleep)
        except KeyboardInterrupt:
            say("stop cancelled; nothing was ended")
            return 130
    else:
        rows = source()
        busy = full_mod.waiting_on(rows, session)
        if busy:
            say(REFUSED + "these sessions started a turn: " + "; ".join(full_mod.label(r) for r in busy))
            return 3
    silent_ok = full_mod.approved_silent_ids()
    codex_ok = approved_codex_ids()
    first_rows = rows
    silent = [r for r in full_mod.silent(rows, session) if r.session_id not in silent_ok]
    codex = [r for r in running_codex(rows, session) if not _codex_ok(r, codex_ok)]
    asks = []
    if silent:
        asks.append(([full_mod.label(r) for r in silent],
                     "these sessions have been silent for 10+ minutes; stopping ends them.",
                     "these sessions have been silent for 10+ minutes and need your yes first: "))
    if codex:
        asks.append(([codex_label(r) for r in codex],
                     "these Codex jobs are still running; stopping ends them.",
                     "these Codex jobs are still running and need your yes first: "))
    for labels, question, need in asks:
        if confirm is None:
            say(REFUSED + need + "; ".join(labels))
            return 4
        try:
            yes = confirm(labels, question)
        except (EOFError, KeyboardInterrupt):
            yes = False
        if not yes:
            say(REFUSED + "you said no to stopping: " + "; ".join(labels))
            return 4
    if asks:
        # The yes was given on the list shown; the world may have moved while it was asked.
        rows = source()
        busy = full_mod.waiting_on(rows, session)
        if busy:
            say(REFUSED + "these sessions started a turn: " + "; ".join(full_mod.label(r) for r in busy))
            return 3
        shown_silent = {r.session_id for r in silent}
        newly = [r for r in full_mod.silent(rows, session)
                 if r.session_id not in silent_ok and r.session_id not in shown_silent]
        if newly:
            say(REFUSED + "these sessions went silent while you were deciding (they need their own "
                "yes): " + "; ".join(full_mod.label(r) for r in newly))
            return 4
        shown_codex = {_codex_key(r) for r in codex}
        new_jobs = [r for r in running_codex(rows, session)
                    if not _codex_ok(r, codex_ok) and _codex_key(r) not in shown_codex]
        if new_jobs:
            say(REFUSED + "these Codex jobs started while you were deciding (they need their own "
                "yes): " + "; ".join(codex_label(r) for r in new_jobs))
            return 4
    # Reaching here, every silent session and running Codex job was either approved in the
    # environment or shown and answered yes (anything else returned above).
    silent_yes = {r.session_id for r in silent} | {
        r.session_id for r in full_mod.silent(list(first_rows) + list(rows), session)
        if r.session_id in silent_ok}
    codex_yes = {_codex_key(r) for r in codex} | {_codex_key(r) for r in running_codex(rows, session)}
    return _write(cfg, build_snapshot(cfg, rows, op, silent_yes=silent_yes, codex_yes=codex_yes), say)


def _write(cfg, snapshot: dict, say) -> int:
    try:
        path = _write_json(snapshot_path(cfg), snapshot)
    except OSError as exc:
        say(REFUSED + f"could not write the snapshot ({exc})")
        return 2
    say(f"snapshot written to {path}: {len(snapshot['claude'])} Claude conversation id(s) saved"
        + (f", {len(snapshot['no_id'])} window(s) with no id" if snapshot["no_id"] else ""))
    return 0


# --------------------------------------------------------------------------- whose sessions


def _session_query(cfg: config_mod.Config, run: Callable) -> tuple[Optional[list[tuple[str, str]]], bool]:
    """([(name, group)] for every session on the server, or None when tmux failed; True when it
    failed because no server runs at all)."""
    cp = run("list-sessions", "-F", "#{session_name}|#{session_group}", tmux=cfg.tools.tmux)
    if not _ok(cp):
        return None, _no_server(cp)
    out = []
    for line in (cp.stdout or "").splitlines():
        name, _, group = line.strip().partition("|")
        if name:
            out.append((name, group))
    return out, False


def _sessions(cfg: config_mod.Config, run: Callable) -> Optional[list[tuple[str, str]]]:
    """[(name, group)] for every session on the server; None when tmux did not answer (no
    server, or an error)."""
    return _session_query(cfg, run)[0]


def discover(cfg: config_mod.Config, run: Callable) -> Optional[list[tuple[str, str]]]:
    """The session inventory a stop acts on: [] when no server runs at all (nothing to stop);
    None when tmux failed any other way (it did not answer: nothing may be ended on that)."""
    rows, no_server = _session_query(cfg, run)
    return [] if rows is None and no_server else rows


def _own_from(base: str, rows: list[tuple[str, str]]) -> list[str]:
    names = [n for n, _ in rows]
    own = [base] if base in names else []
    return own + [n for n, g in rows if g == base and n != base]


def own_sessions(cfg: config_mod.Config, run: Optional[Callable] = None) -> list[str]:
    """The base session plus every session in its group (one per attached client), base first."""
    return _own_from(cfg.tmux_session, _sessions(cfg, run or tmuxctl.run) or [])


def _others_from(base: str, rows: list[tuple[str, str]]) -> list[str]:
    own = set(_own_from(base, rows))
    return [n for n, _ in rows if n not in own]


def other_sessions(cfg: config_mod.Config, run: Optional[Callable] = None) -> list[str]:
    """For display only: a tmux that did not answer reads as none here. Anything that ends a
    process asks `_sessions` itself and treats None as "other sessions may exist"."""
    return _others_from(cfg.tmux_session, _sessions(cfg, run or tmuxctl.run) or [])


def server_ends(cfg: config_mod.Config, run: Optional[Callable] = None) -> bool:
    """True only when Pantheon's sessions are every session on the server."""
    rows = _sessions(cfg, run or tmuxctl.run)
    if not rows:
        return False
    own = set(_own_from(cfg.tmux_session, rows))
    return bool(own) and own == {n for n, _ in rows}


def end_own_sessions(cfg: config_mod.Config, run: Optional[Callable] = None,
                     own: Optional[list[str]] = None) -> tuple[list, list]:
    """Kill exactly Pantheon's sessions (`own`, else asked now), client sessions first.
    (ended, failed) by return code."""
    run = run or tmuxctl.run
    own = own_sessions(cfg, run) if own is None else own
    ended, failed = [], []
    for name in own[1:] + own[:1]:
        cp = run("kill-session", "-t", f"={name}", tmux=cfg.tools.tmux)
        (ended if _ok(cp) else failed).append(name)
    return ended, failed


def linked_windows(cfg: config_mod.Config, run: Callable,
                   own: Iterable[str]) -> Optional[tuple[set, list[str]]]:
    """Windows of an own session that are ALSO in a session that is not own: (their window ids,
    `["<window name> (also in <session>)"]`). Their panes are someone else's too. None when tmux
    did not answer: then which panes are shared is unknown."""
    own = set(own)
    cp = run("list-windows", "-a", "-F", "#{session_name}|#{window_id}|#{window_name}", tmux=cfg.tools.tmux)
    if not _ok(cp):
        return None
    where: dict[str, set] = {}
    names: dict[str, str] = {}
    for line in (cp.stdout or "").splitlines():
        parts = line.strip().split("|", 2)
        if len(parts) < 2:
            continue
        session, wid = parts[0], parts[1]
        names[wid] = parts[2] if len(parts) > 2 else wid
        where.setdefault(wid, set()).add(session)
    ids, labels = set(), []
    for wid, sessions in where.items():
        if sessions & own and sessions - own:
            ids.add(wid)
            labels.append(f"{names[wid]} (also in {', '.join(sorted(sessions - own))})")
    return ids, sorted(labels)


def pane_pids(cfg: config_mod.Config, sessions: Iterable[str], run: Callable,
              skip_windows: Iterable[str] = ()) -> tuple[list[int], list[int]]:
    """(pane pids of these sessions' windows, pane pids of the skipped windows)."""
    skip = set(skip_windows)
    keep, skipped = [], []
    for name in sessions:
        cp = run("list-panes", "-s", "-t", f"={name}", "-F", "#{window_id}|#{pane_pid}", tmux=cfg.tools.tmux)
        if not _ok(cp):
            continue
        for line in (cp.stdout or "").splitlines():
            wid, _, pid = line.strip().partition("|")
            if not pid.isdigit():
                continue
            bucket = skipped if wid in skip else keep
            if int(pid) not in bucket:
                bucket.append(int(pid))
    return keep, skipped


def server_pid(cfg: config_mod.Config, run: Callable, sessions: Iterable[str] = ()) -> Optional[int]:
    sessions = list(sessions)
    args = ["display-message", "-p"] + (["-t", f"={sessions[0]}"] if sessions else []) + ["#{pid}"]
    cp = run(*args, tmux=cfg.tools.tmux)
    text = (cp.stdout or "").strip() if _ok(cp) else ""
    return int(text) if text.isdigit() else None


# --------------------------------------------------------------------------- processes


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


class _Table(dict):
    at: Optional[int] = None


def scan(proc_root: Path = Path("/proc")) -> dict[int, tuple[int, int, str]]:
    """{msys_pid: (ppid, winpid, name)} from one pass over /proc, and when that pass ended (`at`)."""
    table = _Table()
    try:
        entries = list(Path(proc_root).iterdir())
    except OSError:
        return table
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            ppid = int(_read(entry / "ppid").strip() or "0")
            winpid = int(_read(entry / "winpid").strip() or "0")
        except ValueError:
            continue
        if not winpid:
            continue
        name = _read(entry / "exename").strip().replace("\\", "/").rsplit("/", 1)[-1]
        table[int(entry.name)] = (ppid, winpid, name)
    table.at = winproc.now()
    return table


def winpid_of(msys_pid: int, proc_root: Path = Path("/proc")) -> Optional[int]:
    try:
        return int(_read(Path(proc_root) / str(msys_pid) / "winpid").strip())
    except ValueError:
        return None


def is_alive(proc: dict, proc_root: Path = Path("/proc")) -> bool:
    """Still the same process: its msys pid still maps to the Windows pid recorded for it."""
    return winpid_of(proc["msys_pid"], proc_root) == proc["winpid"]


def start_time(msys_pid: int, proc_root: Path = Path("/proc")) -> Optional[int]:
    """Field 22 of /proc/<pid>/stat (start time, in clock ticks since boot)."""
    text = _read(Path(proc_root) / str(msys_pid) / "stat")
    tail = text.rsplit(")", 1)[-1].split()
    try:
        return int(tail[19])       # fields 3.. follow the ")"; field 22 is index 19 there
    except (IndexError, ValueError):
        return None


def real_proc(proc_root: Path) -> bool:
    """Whether `proc_root` is this PC's own process list; in a made-up one no number means anything
    to Windows."""
    return Path(proc_root) == Path("/proc")


def _proc(pid: int, table: dict, proc_root: Path) -> dict:
    """The record kept of a process: its two numbers, its name and when Windows started it. The
    start time is what tells it from a later process that gets both numbers. One that started after
    `table` was read is that later process already: it is recorded without a start time, which
    `proven` never accepts."""
    _ppid, winpid, name = table[pid]
    out = {"msys_pid": pid, "winpid": winpid, "name": name}
    created = winproc.created(winpid) if real_proc(proc_root) else None
    read_at = getattr(table, "at", None)
    if created is not None and (read_at is None or created <= read_at):
        out["created"] = created
    return out


def _children(table: dict) -> dict[int, list[int]]:
    kids: dict[int, list[int]] = {}
    for pid, (ppid, _w, _n) in table.items():
        kids.setdefault(ppid, []).append(pid)
    return kids


def ancestors(pid: int, table: dict, stop_at: Iterable[int] = ()) -> list[int]:
    """pid's parent, grandparent, ... while they are in `table`, stopping before any in `stop_at`."""
    stop = set(stop_at)
    out, seen = [], {pid}
    cur = table.get(pid, (0, 0, ""))[0]
    while cur in table and cur not in seen and cur not in stop and cur > 1:
        out.append(cur)
        seen.add(cur)
        cur = table[cur][0]
    return out


def _descendants(roots: Iterable[int], kids: dict, skip: set, prune: set) -> set[int]:
    """Every descendant of `roots` (roots included). `skip` and `prune` nodes are never
    returned; the subtrees of `prune` nodes are not walked either."""
    found: set[int] = set()
    stack = list(roots)
    seen: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in seen or pid in prune:
            continue
        seen.add(pid)
        if pid not in skip:
            found.add(pid)
        stack.extend(kids.get(pid, []))
    return found


def _cmdline(pid: int, proc_root: Path) -> str:
    return _read(Path(proc_root) / str(pid) / "cmdline").replace("\0", " ")


def watcher_proc(cfg: config_mod.Config, table: dict, proc_root: Path = Path("/proc")) -> Optional[dict]:
    """The freeze watcher named in its pid file, only when that pid really runs the watcher."""
    try:
        pid = int(_read(watch_mod.pid_path(cfg)).strip())
    except ValueError:
        return None
    if pid not in table or WATCHER_MODULE not in _cmdline(pid, proc_root):
        return None
    return _proc(pid, table, proc_root)


class Manifest(NamedTuple):
    entries: list           # [Proc] under Pantheon's panes (and the server, when it ends)
    server: Optional[dict]  # the tmux server itself, recorded separately
    kept_linked: list       # ["<window> (also in <session>)"]
    linked_panes: list      # pane pids of those windows: never listed, never walked
    not_checked: list       # plain reasons nothing was walked (tmux did not answer)


def manifest(cfg: config_mod.Config, ends: bool, run: Optional[Callable] = None,
             proc_root: Path = Path("/proc"), table: Optional[dict] = None,
             me: Optional[int] = None, own: Optional[list[str]] = None) -> Manifest:
    """Every process under Pantheon's panes -- and under the server when it ends too. Never the
    stop itself, its ancestors, or what hangs off those ancestors outside a pane; never a window
    shared with a session that is not Pantheon's. When tmux does not say which windows are
    shared, no pane (and nothing under the server) is listed at all."""
    run = run or tmuxctl.run
    table = scan(proc_root) if table is None else table
    me = os.getpid() if me is None else me
    own = own_sessions(cfg, run) if own is None else own
    spid = server_pid(cfg, run, own) if own else None
    mine = {me, *ancestors(me, table, stop_at=[spid] if spid else [])}
    server = _proc(spid, table, proc_root) if spid in table and spid not in mine else None
    linked_info = linked_windows(cfg, run, own)
    if linked_info is None:
        return Manifest([], server, [], [], [WINDOWS_UNKNOWN])
    linked_ids, kept_linked = linked_info
    roots, linked_panes = pane_pids(cfg, own, run, linked_ids)
    kids = _children(table)
    linked = set(linked_panes)
    found = _descendants([p for p in roots if p in table], kids, mine, linked)
    if ends and spid in table:
        found |= _descendants(kids.get(spid, []), kids, set(), mine | linked)
    found.discard(spid)
    return Manifest([_proc(p, table, proc_root) for p in sorted(found)], server, kept_linked,
                    sorted(linked), [])


def _exit_record(server: Optional[dict], table: dict, proc_root: Path) -> Optional[dict]:
    """bin/pantheon's exit-record parent of the server (never ended by the stop; reported)."""
    if not server:
        return None
    ppid = table.get(server["msys_pid"], (0, 0, ""))[0]
    if ppid in table and EXIT_RECORD_NAME in _cmdline(ppid, proc_root):
        return _proc(ppid, table, proc_root)
    return None


def rescan(entries: list[dict], server: Optional[dict], server_root: bool, proc_root: Path, me: int,
           linked_panes: Iterable[int] = ()) -> list[dict]:
    """Live processes not yet listed whose parent chain reaches a listed process -- or the server,
    only when `server_root` (it ends with Pantheon): children born after the first scan. A listed
    process (or the server) counts only while it is the same one: gone from the fresh scan, or
    still on the Windows pid recorded for it -- a recycled msys pid is someone else's parent. The
    caller's own chain and the linked windows' panes are left out again."""
    table = scan(proc_root)
    spid = server["msys_pid"] if server else None
    known = {e["msys_pid"] for e in entries}

    def same(proc: dict) -> bool:
        pid = proc["msys_pid"]
        if pid not in table:
            return True
        if table[pid][1] != proc["winpid"]:
            return False
        now = winproc.created(proc["winpid"]) if real_proc(proc_root) else None
        return now is None or now == proc.get("created")       # None: it is on its way out
    targets = {e["msys_pid"] for e in entries if same(e)}
    if server and server_root and same(server):
        targets.add(spid)
    mine = {me, *ancestors(me, table, stop_at=[spid] if spid else [])}
    blocked = mine | set(linked_panes)
    out = []
    for pid in sorted(table):
        if pid in known or pid in blocked or pid == spid:
            continue
        cur, steps = table[pid][0], 0
        while steps < 64 and cur > 1:
            if cur in blocked:
                break
            if cur in targets:
                out.append(_proc(pid, table, proc_root))
                break
            if cur not in table:
                break
            cur, steps = table[cur][0], steps + 1
    return out


def coverage(listed: Iterable[int], since: Optional[int], proc_root: Path, me: int,
             root: Optional[Path] = None) -> list[dict]:
    """Reparented (ppid 1) processes that look like Pantheon's -- this checkout's path or
    `pantheon.` in the command line -- and started after the stop began. Reported as
    unverified, never ended: nothing ties them to Pantheon's panes any more."""
    if since is None:
        return []
    table = scan(proc_root)
    root_text = str(root or config_mod.PROJECT_ROOT)
    marks = {root_text, root_text.replace("\\", "/"), Path(root_text).as_posix(), "pantheon."}
    skip = set(listed) | {me}
    out = []
    for pid, (ppid, _w, _n) in sorted(table.items()):
        if ppid != 1 or pid in skip:
            continue
        cmd = _cmdline(pid, proc_root)
        if not any(m and m in cmd for m in marks):
            continue
        started = start_time(pid, proc_root)
        if started is not None and started >= since:
            out.append(_proc(pid, table, proc_root))
    return out


def _default_spawn(argv: list[str]):
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=KILL_TIMEOUT_SECONDS)


def _taskkill() -> str:
    return TASKKILL if os.path.exists(TASKKILL) else "taskkill"


@contextlib.contextmanager
def proven(proc: dict, proc_root: Path) -> Iterator[bool]:
    """Whether `proc` is still the process it was recorded from, by both numbers and its start
    time. It is held open inside the `with`, so a signal or taskkill sent there reaches it and
    nothing else."""
    held, same = None, is_alive(proc, proc_root)
    try:
        if same and real_proc(proc_root):
            held = winproc.hold(proc["winpid"])
            same = held is not None and held.created == proc.get("created") and is_alive(proc, proc_root)
        yield same
    finally:
        if held is not None:
            held.close()


def force_end(proc: dict, spawn: Callable, proc_root: Path) -> bool:
    """One process, by its own Windows pid. No `//T`: children nobody verified are never ended by a
    tree kill. The process is held open from before its identity check until taskkill is done, so
    Windows cannot give the number to another program in between. False = it was already gone, its
    numbers belong to another process, or it could not be held; nothing was sent."""
    if not is_alive(proc, proc_root):
        return False
    with proven(proc, proc_root) as same:
        if not same:
            log.warning("%s (%s) could not be proven to be the same process; left alone",
                        proc["winpid"], proc["name"])
            return False
        try:
            cp = spawn([_taskkill(), "//F", "//PID", str(proc["winpid"])])
            log.info("taskkill %s (%s): exit %s", proc["winpid"], proc["name"], getattr(cp, "returncode", "?"))
        except Exception as exc:
            log.error("taskkill %s failed: %s", proc["winpid"], exc)
    return True


def _wait_gone(procs: list[dict], seconds: float, sleep: Callable, clock: Callable,
               proc_root: Path) -> None:
    deadline = clock() + seconds
    while any(is_alive(p, proc_root) for p in procs) and clock() < deadline:
        sleep(POLL_SECONDS)


# --------------------------------------------------------------------------- run


def write_marker(cfg: config_mod.Config, op: str) -> None:
    _write_json(watch_mod.stop_path(cfg), {"op": op, "at": time.time()})


def remove_marker(cfg: config_mod.Config) -> None:
    try:
        watch_mod.stop_path(cfg).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        log.exception("could not remove the stop marker")


def _no_server(cp) -> bool:
    """tmux failed because no server runs on the socket (not because it did not answer)."""
    err = (getattr(cp, "stderr", "") or "").lower()
    return "no server running" in err or "error connecting to" in err


WINDOWS_UNREAD = "tmux did not list the windows"


def not_covered(cfg: config_mod.Config, snapshot: dict, source: Callable[[list], list[AgentState]],
                run: Callable) -> tuple[list[str], list[AgentState]]:
    """(what prepare's yes does not cover now -- labels, empty = go ahead -- and the rows read),
    judged against the snapshot's `consent` record, never against the resume list: a Claude
    session mid-turn; a silent session whose yes was not given (in prepare or the environment); a
    running Codex job whose exact key (`_codex_key`: job id first) got no yes. A snapshot with no
    `consent` record, or rows that cannot be read, count as not covered. A conversation that
    opened after prepare and is between turns is NOT refused: it ends with the rest and
    `new_conversations` saves its id."""
    session = cfg.tmux_session
    consent = snapshot.get("consent")
    if not isinstance(consent, dict):
        return ["the saved stop has no record of what you said yes to (written by an older "
                "version, or missing)"], []
    # Rows are folded onto tmux's window list, and one that is not in it is dropped: a list tmux did
    # not give would hide a session mid-turn. So tmux is asked once, and the rows are built from
    # that very answer (no server at all = genuinely no windows).
    cp = run("list-windows", "-a", "-F", tmuxctl._FMT, tmux=cfg.tools.tmux)
    if not _ok(cp) and not _no_server(cp):
        return [WINDOWS_UNREAD], []
    try:
        rows = source(tmuxctl.parse_windows(cp.stdout) if _ok(cp) else [])
    except Exception as exc:
        log.exception("could not read the sessions")
        return [f"the sessions could not be read ({type(exc).__name__})"], []
    silent_ok = set(consent.get("silent_ok") or []) | full_mod.approved_silent_ids()
    jobs_ok = set(consent.get("codex_jobs") or []) | approved_codex_ids()
    out = [full_mod.label(r) for r in full_mod.waiting_on(rows, session)]
    out += [full_mod.label(r) for r in full_mod.silent(rows, session) if r.session_id not in silent_ok]
    out += [codex_label(r) for r in running_codex(rows, session) if _codex_key(r) not in jobs_ok]
    return out, rows


def new_conversations(cfg: config_mod.Config, snapshot: dict, rows: list[AgentState]) -> list[dict]:
    """Snapshot-style entries for Claude conversations with an id that prepare did not save:
    they end with the rest, so their ids go into the result to be resumable."""
    saved = {e.get("session_id") for e in snapshot.get("claude") or []}
    fresh = [r for r in full_mod.claude_rows(rows, cfg.tmux_session)
             if full_mod.has_conversation_id(r) and r.session_id not in saved]
    return build_snapshot(cfg, fresh, snapshot.get("op") or "", assistant_state={})["claude"] if fresh else []


class _Changed(Exception):
    """Something prepare's yes does not cover appeared: the stop refuses."""
    reasons = (CHANGED, CHANGED_AFTER_WATCHER)

    def __init__(self, labels: list[str]):
        super().__init__("; ".join(labels))
        self.labels = labels


class _NoAnswer(_Changed):
    """tmux did not answer the session inventory (and a server may still run): the stop refuses."""
    reasons = (SILENT_TMUX, SILENT_TMUX_AFTER_WATCHER)

    def __init__(self):
        super().__init__(["the tmux session list"])
        self.labels = []


def capture_watcher(cfg: config_mod.Config, table: dict,
                    proc_root: Path) -> tuple[Optional[dict], list[dict]]:
    """(the verified watcher, its descendants), read BEFORE the marker is written: the marker
    makes the watcher release its pid file and exit on its own, and its children then lose their
    link to it."""
    watcher = watcher_proc(cfg, table, proc_root)
    if watcher is None:
        return None, []
    kids = _children(table)
    return watcher, [_proc(p, table, proc_root) for p in sorted(_descendants(kids.get(watcher["msys_pid"], []),
                                                                  kids, set(), set()))]


def end_watcher(watcher: Optional[dict], kill: Callable, spawn: Callable,
                sleep: Callable, clock: Callable, proc_root: Path) -> str:
    """The watcher captured before the marker: already gone (it left on the marker) -> "ended";
    else SIGTERM it and wait; still there -> force-end it by its own Windows pid."""
    if watcher is None:
        return "not running"
    if not is_alive(watcher, proc_root):
        return "ended"
    with proven(watcher, proc_root) as same:
        if same:
            try:
                kill(watcher["msys_pid"], signal.SIGTERM)
            except OSError as exc:
                log.warning("could not signal the watcher: %s", exc)
    _wait_gone([watcher], WATCHER_WAIT_SECONDS, sleep, clock, proc_root)
    if not is_alive(watcher, proc_root):
        return "ended"
    force_end(watcher, spawn, proc_root)
    _wait_gone([watcher], RECHECK_SECONDS, sleep, clock, proc_root)
    return "forced" if not is_alive(watcher, proc_root) else "still running"


KEPT = "pantheon-kept"       # what tmux prints when `end_empty_server` leaves it alone


class NativeAgents:
    """The Claude and Codex programs running under `procs` that /proc does not show (npm's `codex`
    is a node program that starts codex.exe). Any other native program there is left to exit by
    itself.

    Made while the parents are still running. They and everything found under them stay held until
    `close`, and Windows gives no held number away: so `look` can tell later whose child a program
    is, one started after the first look included, even when its parent has ended. One whose parent
    both started and ended between two looks is not found: nothing says whose it was."""

    def __init__(self, procs: Iterable[dict], keep_out: set, in_proc: set) -> None:
        self.keep_out, self.in_proc = set(keep_out), set(in_proc)
        self.roots, self.under = [], []
        try:
            for proc in procs:
                held = winproc.hold(proc["winpid"])
                if held is not None:
                    self.roots.append(held)
                    if held.created != proc.get("created"):
                        self.roots.pop().close()
            self.look()
        except BaseException:
            self.close()
            raise

    def look(self) -> None:
        try:
            self.under += winproc.below([*self.roots, *self.under], self.keep_out)
        except OSError as exc:
            log.warning("could not list the native programs under Pantheon: %s", exc)

    def leave_alone(self, winpids: Iterable[int]) -> None:
        """These turned out to be somebody else's: forget them and all that was found under them,
        by the parents seen then, as one in between may have ended since."""
        self.look()
        self.keep_out |= set(winpids)
        more = True
        while more:
            more = {h.pid for h in self.under if h.parent in self.keep_out} - self.keep_out
            self.keep_out |= more
        for held in [*self.roots, *self.under]:
            if held.pid in self.keep_out:
                held.close()
        self.roots = [h for h in self.roots if h.pid not in self.keep_out]
        self.under = [h for h in self.under if h.pid not in self.keep_out]

    def running(self) -> list:
        return [h for h in self.under if h.name.lower() in watch_mod.NATIVE_AGENTS
                and h.pid not in self.in_proc and h.alive()]

    def _wait(self, sleep: Callable) -> None:
        waited = 0
        while self.running() and waited < watch_mod.NATIVE_WAIT_SECONDS:
            sleep(1.0)
            waited += 1

    def end(self, spawn: Callable, sleep: Callable) -> tuple[list[dict], list[dict]]:
        """Give them a moment to leave with their parents, then end each one still running.
        (the ones a forced end was sent to, the ones still running)."""
        forced = []
        self._wait(sleep)
        for _ in range(2):                     # twice, for one started while the first were ended
            self.look()
            new = [h for h in self.running() if h not in forced]
            for held in new:
                log.warning("%s (%s) outlived its parent; ending it", held.pid, held.name)
                forced.append(held)
                try:
                    spawn([_taskkill(), "//F", "//PID", str(held.pid)])
                except Exception as exc:
                    log.error("taskkill %s failed: %s", held.pid, exc)
            if new:
                self._wait(sleep)
        left = self.records()
        for proc in left:
            log.error("%s (%s) is still running", proc["winpid"], proc["name"])
        return [self._record(h) for h in forced], left

    @staticmethod
    def _record(held) -> dict:
        return {"msys_pid": 0, "winpid": held.pid, "name": held.name}

    def records(self) -> list[dict]:
        return [self._record(h) for h in self.running()]

    def close(self) -> None:
        for held in [*self.roots, *self.under]:
            held.close()
        self.roots, self.under = [], []


def panes_elsewhere(cfg: config_mod.Config, run: Callable, own: Iterable[str]) -> Optional[set[int]]:
    """The pane pids now in sessions that are not `own`: a window of Pantheon's can be linked into
    another session at any moment, and is that session's from then on. None when tmux did not say."""
    own = set(own)
    cp = run("list-panes", "-a", "-F", "#{session_name}|#{pane_pid}", tmux=cfg.tools.tmux)
    if not _ok(cp):
        return None
    rows = [line.strip().rpartition("|") for line in (cp.stdout or "").splitlines()]
    return {int(pid) for name, _, pid in rows if name not in own and pid.isdigit()}


def end_empty_server(cfg: config_mod.Config, server: dict, run: Callable,
                     sleep: Callable, clock: Callable, proc_root: Path) -> str:
    """A dedicated server still up after its sessions ended (a `-D` server can have exit-empty
    off): when it shows NO session at all it is told to leave once empty. Any session present ->
    leave it ("kept"); tmux did not answer -> leave it too ("no answer": other sessions may still
    use it); empty and still there after that -> "not ended", which the stop reports.

    Never by force and never `kill-server`: tmux acts on that a moment later. Either would take a
    session opened in that moment with it. With `exit-empty` on it looks for itself, each time,
    whether it is still empty. Only this server is told, not one that took its place on the socket."""
    if _sessions(cfg, run) is None:
        return "no answer"
    empty = f"#{{&&:#{{==:#{{pid}},{server['msys_pid']}}},#{{==:#{{S:x}},}}}}"
    cp = run("if-shell", "-F", empty, "set-option -s exit-empty on", f"display-message -p {KEPT}",
             tmux=cfg.tools.tmux)
    if KEPT in (cp.stdout or ""):
        return "kept"
    if not _ok(cp) and is_alive(server, proc_root):
        return "no answer"
    _wait_gone([server], RECHECK_SECONDS, sleep, clock, proc_root)
    if not is_alive(server, proc_root):
        return "ended"
    rows = _sessions(cfg, run)                 # did one open after all?
    return "no answer" if rows is None else "kept" if rows else "not ended"


def run_stop(cfg: config_mod.Config, op: str, run: Optional[Callable] = None, kill: Callable = os.kill,
             spawn: Optional[Callable] = None, sleep: Callable[[float], None] = time.sleep,
             clock: Callable[[], float] = time.monotonic, proc_root: Path = Path("/proc"),
             me: Optional[int] = None, root: Optional[Path] = None,
             rows_source: Optional[Callable[[], list[AgentState]]] = None) -> dict:
    """Step 2, the detached part. Never raises: an exception is logged and written as `error`.
    A lock that does not carry this op -> `{"refused": True}`, nothing ended, nothing written.
    The agents are read again before the marker and right before the sessions end; anything
    prepare's yes does not cover (`not_covered`) -> `refused` with a `reason`, nothing (more)
    ended, the marker removed, the result written."""
    run = run or tmuxctl.run

    def source(windows: list) -> list[AgentState]:
        return rows_source() if rows_source else full_mod.current_rows(cfg, windows=windows)
    spawn = spawn or _default_spawn
    proc_root = Path(proc_root)
    me = os.getpid() if me is None else me
    if not take_over_lock(cfg, op):
        log.warning("stop %s: the lock does not carry this operation; nothing was ended", op)
        return {"op": op, "refused": True, "error": ALREADY}
    began = start_time(me, proc_root)
    snapshot = read_snapshot(cfg)
    if snapshot.get("op") != op:
        snapshot = {}
    result: dict = {"op": op, "finished_at": None, "sessions_ended": [], "failed_sessions": [],
                    "server": "not running", "server_kept_for": [], "exit_record": "none",
                    "watcher": "not running", "claude": snapshot.get("claude") or [],
                    "no_id": snapshot.get("no_id") or [], "forced": [], "left": [],
                    "kept_linked": [], "unverified": [], "not_checked": []}
    marked, natives, natives_left = False, None, []
    try:
        # nothing has started since prepare that its yes does not cover
        changed, _rows = not_covered(cfg, snapshot, source, run)
        if changed:
            raise _Changed(changed)
        # tmux must answer the session list (or have no server at all) before anything ends
        if discover(cfg, run) is None:
            raise _NoAnswer()
        # (a) the watcher and its children are read first, then the marker is written before
        # anything is signalled: from the marker on, the watcher neither restarts nor alerts
        watcher, below = capture_watcher(cfg, scan(proc_root), proc_root)
        marked = True
        write_marker(cfg, op)
        result["watcher"] = end_watcher(watcher, kill, spawn, sleep, clock, proc_root)
        # (b) what belongs to Pantheon, recorded before anything ends, from ONE session list
        # that tmux answered (a failed list is never "no sessions")
        inventory = discover(cfg, run)
        if inventory is None:
            raise _NoAnswer()
        own = _own_from(cfg.tmux_session, inventory)
        ends = bool(own) and set(own) == {n for n, _ in inventory}
        table = scan(proc_root)
        found = manifest(cfg, ends, run=run, proc_root=proc_root, table=table, me=me, own=own)
        entries, server = list(found.entries), found.server
        result["kept_linked"] = found.kept_linked
        result["not_checked"] = list(found.not_checked)
        listed = {e["msys_pid"] for e in entries}
        entries += [b for b in below if b["msys_pid"] not in listed and is_alive(b, proc_root)]
        record = _exit_record(server, table, proc_root)
        log.info("stop %s: sessions %s, server ends %s, %d process(es) recorded", op, own, ends, len(entries))
        if real_proc(proc_root):               # while their parents are still there to prove it
            mine = {me, *ancestors(me, table, stop_at=[server["msys_pid"]] if server else [])}
            natives = NativeAgents(
                entries, {table[p][1] for p in (mine | set(found.linked_panes)) if p in table},
                {row[1] for row in table.values()})
        # still nothing new, read again right before anything of Pantheon's ends
        changed, rows = not_covered(cfg, snapshot, source, run)
        if changed:
            raise _Changed(changed)
        # a conversation opened since prepare ends too; its id is saved so it can be resumed
        result["claude"] = list(result["claude"]) + new_conversations(cfg, snapshot, rows)
        # (c) end the sessions
        _ended, failed = end_own_sessions(cfg, run, own)
        result["failed_sessions"] = failed
        # (d) give them the grace time to go by themselves
        _wait_gone(entries + ([server] if server and ends else []), GRACE_SECONDS, sleep, clock, proc_root)
        # (e) late children of anything recorded; the server is a root only if it still ends now.
        # tmux not answering while the server lives = other sessions may exist; panes not walked
        # in (b) are not walked from the server either.
        rows_now = _sessions(cfg, run)
        if not server or found.not_checked:
            server_root = False
        elif rows_now is None:
            server_root = not is_alive(server, proc_root)
        else:
            server_root = not _others_from(cfg.tmux_session, rows_now)
        linked_panes = set(found.linked_panes)
        # What is in another session's windows by now (linked since (b)) is that session's. A server
        # with no session at all has none; one that does not say leaves everything as it is.
        theirs = set()
        if server and is_alive(server, proc_root) and rows_now != []:
            theirs = panes_elsewhere(cfg, run, own)
        if theirs is None:
            log.warning("tmux did not say whose windows are left; nothing in them is ended")
            result["not_checked"].append(PANES_UNKNOWN)
            ours = [e for e in entries if e in below]
            natives_left = natives.records() if natives else []
        else:
            if theirs - linked_panes:
                kept = set()
                for seen in (table, scan(proc_root)):      # then and now: one in between may be gone
                    under = _descendants(theirs & set(seen), _children(seen), set(), linked_panes)
                    kept |= {seen[p][1] for p in under}
                log.info("left alone, now in another session: windows pids %s", sorted(kept))
                entries = [e for e in entries if e["winpid"] not in kept]
                if natives:
                    natives.leave_alone(kept)
            entries += rescan(entries, server, server_root, proc_root, me, linked_panes | theirs)
            ours = entries
        # (f) each survivor, one at a time, by its own Windows pid
        result["forced"] = [p for p in ours if force_end(p, spawn, proc_root)]
        if natives and theirs is not None:
            natives_forced, natives_left = natives.end(spawn, sleep)
            result["forced"] += natives_forced
        # (g) a server left up with no session at all
        server_kept = server_unanswered = False
        if server and is_alive(server, proc_root):
            outcome = end_empty_server(cfg, server, run, sleep, clock, proc_root)
            server_kept = outcome in ("kept", "no answer")
            server_unanswered = outcome == "no answer"
        # (h) look again; then the coverage pass
        if result["forced"]:
            sleep(RECHECK_SECONDS)
        left = [p for p in entries if is_alive(p, proc_root)] + natives_left
        result["unverified"] = coverage([e["msys_pid"] for e in entries] + ([server["msys_pid"]] if server else []),
                                        began, proc_root, me, root)
        # (i) observe, don't assume
        if server is None:
            result["server"] = "not running"
        elif not is_alive(server, proc_root):
            result["server"] = "ended"
        elif server_kept:
            rows_now = None if server_unanswered else _sessions(cfg, run)
            result["server"] = "kept"
            result["server_kept_for"] = ([NO_ANSWER] if rows_now is None
                                         else _others_from(cfg.tmux_session, rows_now))
        else:
            result["server"] = "still running"
            left.append(server)
        result["left"] = left
        result["sessions_ended"] = [n for n in own
                                    if not _ok(run("has-session", "-t", f"={n}", tmux=cfg.tools.tmux))]
        if record is not None:
            result["exit_record"] = "still running" if is_alive(record, proc_root) else "exited"
    except _Changed as exc:
        log.warning("stop %s refused (%s): %s", op, type(exc).__name__, exc)
        if marked:
            remove_marker(cfg)
        watcher_gone = result["watcher"] in ("ended", "forced")
        result.update(refused=True, changed=exc.labels, reason=exc.reasons[1 if watcher_gone else 0])
    except Exception as exc:
        log.exception("the stop failed")
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if natives:
            natives.close()
    # (j)
    result["finished_at"] = _now_iso()
    release_lock(cfg, op)
    try:
        _write_json(result_path(cfg), result)
    except OSError:
        log.exception("could not write %s", result_path(cfg))
    log.info("%s", summary(result))
    return result


# --------------------------------------------------------------------------- reading it back


def _names(procs: list[dict]) -> str:
    return ", ".join(f"{p.get('name') or '?'} (pid {p.get('winpid')})" for p in procs)


def _record_survived(result: dict) -> bool:
    """The server's exit-record shell is still up although the server it waits on ended."""
    return result.get("exit_record") == "still running" and result.get("server") == "ended"


def incomplete(result: dict) -> bool:
    """True when the stop cannot say that everything of Pantheon's is gone: an error, a session
    tmux would not end, a survivor (a process, the watcher, the exit-record shell), or something
    not checked. `unverified` alone is not here: it has its own wording ("Nothing verified left
    running."), and `exit_code` counts it."""
    return bool(result.get("error") or result.get("failed_sessions") or result.get("left")
                or result.get("watcher") == "still running" or _record_survived(result)
                or result.get("not_checked") or NO_ANSWER in (result.get("server_kept_for") or []))


def exit_code(result: dict) -> int:
    """`run` and `wait`: 0 only when the stop went ahead and nothing is known or suspected to be
    left."""
    return 1 if result.get("refused") or incomplete(result) or result.get("unverified") else 0


def summary(result: dict) -> str:
    """One plain paragraph for the terminal and the deck log."""
    if not result:
        return "the stop did not report back; see state/stop.log"
    if result.get("refused"):
        if not result.get("reason"):
            return "not stopped: another stop holds the lock; nothing was ended."
        changed = result.get("changed") or []
        return ("Not stopped: " + result["reason"] + "."
                + (" Not covered by your yes: " + "; ".join(changed) + "." if changed else ""))
    parts = []
    if result.get("error"):
        parts.append(f"The stop ran into a problem ({result['error']}); see state/stop.log.")
    ended = result.get("sessions_ended") or []
    server = result.get("server")
    head = f"Pantheon stopped: {len(ended)} session{'s' if len(ended) != 1 else ''} ended"
    if server == "ended":
        head += ", tmux server ended"
    elif server == "kept":
        head += ", tmux server kept for " + ", ".join(result.get("server_kept_for") or ["other sessions"])
    elif server == "still running":
        head += ", tmux server STILL RUNNING"
    watcher = result.get("watcher")
    if watcher in ("ended", "forced"):
        head += ", freeze watcher ended"
    elif watcher == "still running":
        head += ", freeze watcher STILL RUNNING"
    parts.append(head + ".")
    claude = result.get("claude") or []
    if claude:
        parts.append(f"{len(claude)} Claude conversation{'s' if len(claude) != 1 else ''} saved in "
                     f"state/stop_result.json; they reopen when Pantheon next starts.")
    no_id = result.get("no_id") or []
    if no_id:
        parts.append("Ended without a saved conversation id: " + "; ".join(no_id) + ".")
    linked = result.get("kept_linked") or []
    if linked:
        parts.append("Kept, shared with another session: " + "; ".join(linked) + ".")
    failed = result.get("failed_sessions") or []
    left = result.get("left") or []
    unverified = result.get("unverified") or []
    if failed:
        parts.append("tmux would not end these sessions: " + ", ".join(failed) + ".")
    if left:
        parts.append("Still running: " + _names(left) + ".")
    if _record_survived(result):
        parts.append("The tmux server's exit-record shell is still running.")
    if unverified:
        parts.append("May be Pantheon's; not ended: " + _names(unverified) + ".")
    not_checked = result.get("not_checked") or []
    if not_checked:
        parts.append("Not checked: " + "; ".join(not_checked) + ".")
    if not incomplete(result):
        parts.append("Nothing left running." if not unverified else "Nothing verified left running.")
    return " ".join(parts)


def wait_for_result(cfg: config_mod.Config, op: str, sleep: Callable[[float], None] = time.sleep,
                    clock: Callable[[], float] = time.monotonic,
                    timeout: float = RESULT_WAIT_SECONDS) -> Optional[dict]:
    """The result of THIS operation (matched on `op`, never on time), or None at the timeout."""
    deadline = clock() + timeout
    while True:
        result = read_result(cfg)
        if result.get("op") == op and result.get("finished_at"):
            return result
        if clock() >= deadline:
            return None
        sleep(1.0)


def dry_run(cfg: config_mod.Config, run: Optional[Callable] = None,
            rows_source: Optional[Callable[[], list[AgentState]]] = None,
            proc_root: Path = Path("/proc")) -> str:
    """What a stop would end. Ends nothing, writes nothing, takes no lock."""
    run = run or tmuxctl.run
    own = own_sessions(cfg, run)
    if not own:
        return f"no Pantheon session named {cfg.tmux_session} is running; a stop would end nothing"
    lines = ["sessions it would end: " + ", ".join(own)]
    cp = run("list-windows", "-t", f"={cfg.tmux_session}", "-F", "#{window_index} #{window_name}",
             tmux=cfg.tools.tmux)
    if _ok(cp):
        lines.append("windows: " + ", ".join(w.strip() for w in (cp.stdout or "").splitlines() if w.strip()))
    try:
        rows = (rows_source or (lambda: full_mod.current_rows(cfg)))()
    except Exception as exc:
        rows = []
        lines.append(f"could not read the sessions ({exc})")
    claude = full_mod.claude_rows(rows, cfg.tmux_session)
    lines.append("Claude sessions: " + ("; ".join(full_mod.label(r) for r in claude) or "none"))
    codex = running_codex(rows, cfg.tmux_session)
    lines.append("running Codex jobs: " + ("; ".join(codex_label(r) for r in codex) or "none"))
    ends = server_ends(cfg, run)
    table = scan(proc_root)
    found = manifest(cfg, ends, run=run, proc_root=proc_root, table=table)
    counts: dict[str, int] = {}
    for e in found.entries:
        counts[e["name"]] = counts.get(e["name"], 0) + 1
    lines.append(f"processes under Pantheon: {len(found.entries)}"
                 + (" (" + ", ".join(f"{n} x{c}" for n, c in sorted(counts.items())) + ")" if counts else ""))
    if found.kept_linked:
        lines.append("windows shared with another session (kept): " + "; ".join(found.kept_linked))
    if found.not_checked:
        lines.append("not checked: " + "; ".join(found.not_checked))
    watcher = watcher_proc(cfg, table, proc_root)
    lines.append("freeze watcher: " + (f"pid {watcher['msys_pid']}" if watcher else "not running"))
    others = other_sessions(cfg, run)
    lines.append("tmux server: " + ("ends with them" if ends else
                                    "kept (other sessions use it: " + ", ".join(others) + ")"))
    lookalikes = [n for n in others if n.startswith(cfg.tmux_session)]
    if lookalikes:
        lines.append("named like Pantheon's but not in its group (kept): " + ", ".join(lookalikes))
    return "\n".join(lines)


# --------------------------------------------------------------------------- command line


def _say(message: str) -> None:
    print(f"pantheon: {message}", file=sys.stderr, flush=True)


def _ask_on_terminal(labels: list[str], question: str) -> bool:
    """Name each one, then ask. Only `y` / `yes` is a yes; EOF and Ctrl+C are no. On stderr:
    stdout carries only the `op=` line bin/pantheon reads."""
    for text in labels:
        print(f"pantheon:   {text}", file=sys.stderr, flush=True)
    print(f"pantheon: {question} stop anyway? [y/N] ", end="", file=sys.stderr, flush=True)
    try:
        line = sys.stdin.readline()
    except (EOFError, KeyboardInterrupt):
        return False
    return line.strip().lower() in ("y", "yes")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pantheon.stop")
    sub = parser.add_subparsers(dest="step", required=True)
    p = sub.add_parser("prepare", help="wait for turns, ask, write the snapshot; prints op=<id> last")
    p.add_argument("--no-wait", action="store_true", help="do not wait: refuse when a session is mid-turn")
    r = sub.add_parser("run", help="the detached part: end everything of Pantheon's")
    r.add_argument("--op", required=True)
    sub.add_parser("dry-run", help="say what a stop would end; end nothing")
    w = sub.add_parser("wait", help="wait for this operation's result and print it")
    w.add_argument("--op", required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(name)s %(message)s")
    cfg = full_mod.with_session_override(config_mod.load())
    if args.step == "prepare":
        op = new_op()
        code = prepare(cfg, wait=not args.no_wait, say=_say,
                       confirm=_ask_on_terminal if sys.stdin.isatty() else None, op=op)
        if code == 0:
            print(f"op={op}", flush=True)
        return code
    if args.step == "run":
        result = run_stop(cfg, args.op)
        print("pantheon: " + summary(result), flush=True)
        if result.get("refused") and not result.get("reason"):
            return 5               # another stop holds the lock
        return exit_code(result)   # a refusal with a reason (nothing new ended) is 1
    if args.step == "dry-run":
        print(dry_run(cfg), flush=True)
        return 0
    if args.step == "wait":
        result = wait_for_result(cfg, args.op)
        if result is None:
            print("pantheon: the stop did not report back; see state/stop.log", flush=True)
            return 1
        print("pantheon: " + summary(result), flush=True)
        return exit_code(result)
    return 1


if __name__ == "__main__":
    sys.exit(main())

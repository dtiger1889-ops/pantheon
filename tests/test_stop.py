"""Stop Pantheon cleanly (pantheon/stop.py). Every outside effect is a fake: tmux (FakeTmux),
/proc (a tree of files in tmp_path), taskkill (a recorded spawn), signals, sleep and the clock.
No test reaches a real tmux server (tests/conftest.py) or ends a real process."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from pantheon import config as config_mod
from pantheon import fullrestart as full
from pantheon import stop
from pantheon.health import watch
from pantheon.models import AgentState, AgentStatus

ROOT_TEXT = "/c/checkout/pantheon"


def _cfg(tmp_path):
    return config_mod.Config(state_dir=str(tmp_path / "state"))


def _cp(rc=0, out="", err=""):
    return subprocess.CompletedProcess(["tmux"], rc, out, err)


def _row(sid="s-1", status=AgentStatus.WAITING_INPUT, window=3, name="garden_notes",
         cwd="C:/p/garden_notes", provider="claude", job_id=None, last_action="turn done"):
    return AgentState(session_id=sid, provider=provider, status=status, cwd=cwd,
                      last_action=last_action, window_index=window, window_name=name,
                      tmux_pane=f"%{window}", tmux_session="pantheon", in_pantheon=True, job_id=job_id)


# --------------------------------------------------------------------------- fakes


class FakeProc:
    """A /proc tree on disk: ppid, winpid, exename, cmdline, stat per pid."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def add(self, pid, ppid, winpid=None, name="bash.exe", cmdline="", start=0):
        d = self.root / str(pid)
        d.mkdir(exist_ok=True)
        (d / "ppid").write_text(f"{ppid}\n")
        (d / "winpid").write_text(f"{winpid or pid + 10000}\n")
        (d / "exename").write_text(f"/usr/bin/{name}\n")
        (d / "cmdline").write_text(cmdline.replace(" ", "\0") + "\0")
        (d / "stat").write_text(f"{pid} ({name}) S " + "0 " * 18 + f"{start} 0 0\n")
        return {"msys_pid": pid, "winpid": winpid or pid + 10000, "name": name}

    def remove(self, pid):
        d = self.root / str(pid)
        if d.exists():
            for f in d.iterdir():
                f.unlink()
            d.rmdir()

    def by_winpid(self, winpid):
        for d in self.root.iterdir():
            if (d / "winpid").read_text().strip() == str(winpid):
                return int(d.name)
        return None

    def alive(self, pid):
        return (self.root / str(pid)).exists()


class FakeTmux:
    """One tmux server: sessions with groups, windows (shared ids = linked), panes per window."""

    def __init__(self, sessions=None, windows=None, panes=None, server=10, fail_kill=()):
        self.sessions = list(sessions if sessions is not None else [("pantheon", "")])
        # session -> [(window_id, window_name)]
        self.windows = windows if windows is not None else {"pantheon": [("@1", "DECK"), ("@2", "agent")]}
        self.panes = panes if panes is not None else {"@1": [20], "@2": [30]}
        self.server = server
        self.fail_kill = set(fail_kill)
        self.calls = []
        self.on_kill = None
        self.before_the_look = None
        self.on_empty = None
        # Queries tmux does not answer: "list-sessions", "list-windows -a", ... -- always, or only
        # once a kill-session has been sent.
        self.broken = set()
        self.broken_after_kill = set()
        self.broken_nth = {}                         # key -> {1-based call numbers that fail}
        self.counts = {}
        self.killed_any = False

    def __call__(self, *args, tmux=None, check=False):
        self.calls.append(args)
        cmd = args[0]
        key = cmd + (" -a" if "-a" in args else "")
        self.counts[key] = self.counts.get(key, 0) + 1
        if (key in self.broken or (self.killed_any and key in self.broken_after_kill)
                or self.counts[key] in self.broken_nth.get(key, ())):
            return _cp(1, "", "lost server")
        names = [n for n, _ in self.sessions]
        if cmd == "list-sessions":
            if not self.sessions and self.server is None:
                return _cp(1, "", "no server running on /tmp/x")
            return _cp(0, "".join(f"{n}|{g}\n" for n, g in self.sessions))
        if cmd == "has-session":
            return _cp(0 if args[2].lstrip("=") in names else 1)
        if cmd == "display-message":
            return _cp(0, f"{self.server}\n") if self.server else _cp(1)
        if cmd == "list-windows" and "-a" in args:
            return _cp(0, "".join(f"{s}|{wid}|{wn}\n" for s in names for wid, wn in self.windows.get(s, [])))
        if cmd == "list-windows":
            s = args[2].lstrip("=")
            return _cp(0, "".join(f"{i} {wn}\n" for i, (_w, wn) in enumerate(self.windows.get(s, []))))
        if cmd == "list-panes" and "-a" in args:
            return _cp(0, "".join(f"{s}|{p}\n" for s in names for wid, _ in self.windows.get(s, [])
                                  for p in self.panes.get(wid, [])))
        if cmd == "list-panes":
            s = args[3].lstrip("=")
            if s not in names:
                return _cp(1)
            return _cp(0, "".join(f"{wid}|{p}\n" for wid, _ in self.windows.get(s, []) for p in self.panes.get(wid, [])))
        if cmd == "kill-session":
            name = args[2].lstrip("=")
            if name in self.fail_kill:
                return _cp(1, "", "refused")
            self.sessions = [(n, g) for n, g in self.sessions if n != name]
            self.killed_any = True
            if self.on_kill:
                self.on_kill(name)
            return _cp(0)
        if cmd == "if-shell":            # "exit-empty when this is server <pid> and it has no session"
            if self.before_the_look:
                self.before_the_look()
            if self.server is None:
                return _cp(1, "", "no server running on /tmp/x")
            if self.sessions or f"#{{==:#{{pid}},{self.server}}}" not in args[2]:
                return _cp(0, f"{stop.KEPT}\n")
            assert args[3] == "set-option -s exit-empty on"      # never kill-server: see the code
            self.calls.append(("exit-empty",))
            if self.on_empty:
                self.on_empty()
            return _cp(0)
        return _cp(1, "", "not faked")


class Rig:
    """A Pantheon on a fake server: server 10 (winpid 10010) under the exit-record bash 5; pane
    roots 20 (deck) and 30 (agent), each with a child; the stop itself is pid 900 (ppid 1)."""

    def __init__(self, tmp_path, **tmux):
        self.cfg = _cfg(tmp_path)
        self.proc = FakeProc(tmp_path / "proc")
        self.proc.add(5, 1, name="bash.exe", cmdline="bash -c ... pantheon-exit-record")
        self.server = self.proc.add(10, 5, name="tmux.exe")
        self.proc.add(20, 10)
        self.proc.add(21, 20, name="python3.12.exe", cmdline="python -m pantheon.deck")
        self.proc.add(30, 10)
        self.proc.add(31, 30, name="claude.exe")
        self.proc.add(900, 1, name="python3.12.exe", cmdline="python -m pantheon.stop run", start=100)
        self.tmux = FakeTmux(**tmux)
        self.spawned, self.signals, self.order = [], [], []
        self.t = 0.0
        self.die_on_kill = True        # kill-session ends the pane processes (most of the time it does)
        self.taskkill_works = True
        self.tmux.on_kill = self._killed
        self.leaves_when_empty = True
        self.tmux.on_empty = self._emptied

    def _emptied(self):
        if self.leaves_when_empty:
            self.proc.remove(10)
            self.proc.remove(5)                      # the exit-record shell's `wait` returns

    def _killed(self, name):
        self.order.append(("kill-session", name))
        if self.die_on_kill and not self.tmux.sessions:
            for pid in (20, 21, 30, 31):
                self.proc.remove(pid)

    def spawn(self, argv):
        self.spawned.append(list(argv))
        if self.taskkill_works:
            pid = self.proc.by_winpid(argv[-1])
            if pid is not None:
                self.proc.remove(pid)
            if pid == 10:
                self.proc.remove(5)                  # the exit-record shell's `wait` returns
        return _cp(0)

    def kill(self, pid, sig):
        self.signals.append((pid, sig))

    def sleep(self, s):
        self.t += s

    def clock(self):
        return self.t

    def take(self, op="op1"):
        """The lock and snapshot prepare leaves behind (kept when a real prepare already ran)."""
        if stop._read_json(stop.lock_path(self.cfg)).get("op") != op:
            assert stop.take_lock(self.cfg, op)
        if stop.read_snapshot(self.cfg).get("op") != op:
            stop._write_json(stop.snapshot_path(self.cfg),
                             stop.build_snapshot(self.cfg, [], op, assistant_state={}))
        return op

    def run(self, op="op1", **kw):
        self.take(op)
        kw.setdefault("me", 900)
        kw.setdefault("root", Path(ROOT_TEXT))
        kw.setdefault("rows_source", lambda: [])
        return stop.run_stop(self.cfg, op, run=self.tmux, kill=self.kill, spawn=self.spawn,
                             sleep=self.sleep, clock=self.clock, proc_root=self.proc.root, **kw)


# --------------------------------------------------------------------------- prepare


def _prep(cfg, rows, tmux=None, **kw):
    said = []
    kw.setdefault("sleep", lambda s: None)
    rows_source = rows if callable(rows) else (lambda: list(rows))
    code = stop.prepare(cfg, rows_source=rows_source, say=said.append, run=tmux or FakeTmux(), **kw)
    return code, said


def test_prepare_waits_for_the_turn_then_writes_the_snapshot(tmp_path):
    cfg = _cfg(tmp_path)
    ticks = iter([[_row(status=AgentStatus.WORKING, last_action="Bash")], [_row()], [_row()]])
    code, said = _prep(cfg, lambda: next(ticks), op="abc")
    assert code == 0
    snap = stop.read_snapshot(cfg)
    assert snap["op"] == "abc" and [e["session_id"] for e in snap["claude"]] == ["s-1"]
    assert any("waiting for these sessions" in m for m in said)
    assert json.loads(stop.lock_path(cfg).read_text())["op"] == "abc"   # kept for run


def test_no_wait_with_a_busy_session_refuses_and_writes_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    code, said = _prep(cfg, [_row(status=AgentStatus.WORKING, last_action="Bash")], wait=False)
    assert code == 3
    assert not stop.snapshot_path(cfg).exists() and not stop.lock_path(cfg).exists()
    assert said[-1].startswith("not stopping, nothing was ended:")


def test_a_silent_session_needs_a_yes(tmp_path):
    cfg = _cfg(tmp_path)
    code, said = _prep(cfg, [_row(status=AgentStatus.QUIET)])
    assert code == 4 and not stop.snapshot_path(cfg).exists()
    assert "need your yes first" in said[-1]


def test_a_running_codex_job_needs_a_yes_unless_named(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rows = [_row(), _row("cx-s", AgentStatus.RUNNING, window=5, name="codex:x", provider="codex", job_id="job-7")]
    code, said = _prep(cfg, rows)
    assert code == 4 and "Codex" in said[-1] and not stop.snapshot_path(cfg).exists()
    monkeypatch.setenv(stop.CODEX_OK_ENV, "other,job-7")
    code, _ = _prep(cfg, rows)
    assert code == 0


def test_a_yes_on_the_terminal_lets_it_go_ahead(tmp_path):
    cfg = _cfg(tmp_path)
    asked = []
    code, _ = _prep(cfg, [_row(status=AgentStatus.QUIET)],
                    confirm=lambda labels, q: asked.append((labels, q)) or True)
    assert code == 0 and "window 3 garden_notes" in asked[0][0][0]


def test_a_new_codex_job_after_the_yes_is_refused(tmp_path):
    cfg = _cfg(tmp_path)
    job = _row("cx", AgentStatus.RUNNING, window=5, name="codex:a", provider="codex", job_id="j1")
    later = _row("cx2", AgentStatus.RUNNING, window=6, name="codex:b", provider="codex", job_id="j2")
    reads = iter([[_row(), job], [_row(), job, later]])
    code, said = _prep(cfg, lambda: next(reads), wait=False, confirm=lambda l, q: True)
    assert code == 4 and "codex:b" in said[-1] and not stop.snapshot_path(cfg).exists()


def test_a_newly_silent_session_after_the_yes_is_refused(tmp_path):
    cfg = _cfg(tmp_path)
    a = _row("a", AgentStatus.QUIET)
    b = _row("b", AgentStatus.QUIET, window=4, name="other")
    reads = iter([[a, _row("b", window=4, name="other")], [a, b]])
    code, said = _prep(cfg, lambda: next(reads), wait=False, confirm=lambda l, q: True)
    assert code == 4 and "other" in said[-1]


def test_ctrl_c_while_waiting_ends_nothing(tmp_path):
    cfg = _cfg(tmp_path)

    def rows():
        raise KeyboardInterrupt
    code, said = _prep(cfg, rows)
    assert code == 130 and said[-1] == "stop cancelled; nothing was ended"
    assert not stop.lock_path(cfg).exists()


def test_no_session_writes_an_empty_snapshot(tmp_path):
    cfg = _cfg(tmp_path)
    code, _ = _prep(cfg, [], tmux=FakeTmux(sessions=[]), op="e1")
    assert code == 0
    assert stop.read_snapshot(cfg) == {**stop.read_snapshot(cfg), "op": "e1", "claude": [], "codex": [], "no_id": []}


def test_a_known_id_with_no_folder_is_kept_and_no_id_windows_are_listed(tmp_path):
    cfg = _cfg(tmp_path)
    rows = [_row("s-1", cwd=""), _row("pane:%9", AgentStatus.IDLE, window=9, name="mystery")]
    code, _ = _prep(cfg, rows, op="n1")
    assert code == 0
    snap = stop.read_snapshot(cfg)
    assert snap["claude"][0]["session_id"] == "s-1" and snap["claude"][0]["folder"] is None
    assert len(snap["no_id"]) == 1 and snap["no_id"][0].startswith("window 9 mystery")
    # through to the result and the summary
    rig = Rig(tmp_path)
    result = stop.run_stop(rig.cfg, "n1", run=rig.tmux, kill=rig.kill, spawn=rig.spawn, sleep=rig.sleep,
                           clock=rig.clock, proc_root=rig.proc.root, me=900, rows_source=lambda: [])
    assert "mystery" in result["no_id"][0]
    assert "Ended without a saved conversation id: " in stop.summary(result)


# --------------------------------------------------------------------------- the lock


def test_a_second_prepare_while_a_live_lock_exists_refuses(tmp_path):
    cfg = _cfg(tmp_path)
    assert stop.take_lock(cfg, "first")
    code, said = _prep(cfg, [_row()])
    assert code == 5 and said == [stop.ALREADY]
    assert json.loads(stop.lock_path(cfg).read_text())["op"] == "first"


def test_a_stale_lock_is_replaced(tmp_path):
    cfg = _cfg(tmp_path)
    stop.lock_path(cfg).parent.mkdir(parents=True)
    stop.lock_path(cfg).write_text(json.dumps({"op": "old", "pid": 999999, "at": "2020-01-01T00:00:00Z"}))
    assert stop.take_lock(cfg, "new", alive=lambda pid: False)
    assert json.loads(stop.lock_path(cfg).read_text())["op"] == "new"


def test_the_handoff_gap_keeps_the_lock_live(tmp_path):
    """prepare has exited (pid gone) and run has not taken over yet: under 60 s old = live."""
    cfg = _cfg(tmp_path)
    assert stop.take_lock(cfg, "first", pid=999999)
    assert not stop.take_lock(cfg, "second", alive=lambda pid: False)


def test_a_long_wait_keeps_its_lock(tmp_path):
    """Never expired by age alone: a prepare waiting on a long turn is still alive."""
    cfg = _cfg(tmp_path)
    stop.lock_path(cfg).parent.mkdir(parents=True)
    stop.lock_path(cfg).write_text(json.dumps({"op": "first", "pid": 4242, "at": "2020-01-01T00:00:00Z"}))
    assert not stop.take_lock(cfg, "second", alive=lambda pid: pid == 4242)


def test_run_with_another_op_refuses_and_ends_nothing(tmp_path):
    rig = Rig(tmp_path)
    rig.take("theirs")
    result = stop.run_stop(rig.cfg, "mine", run=rig.tmux, kill=rig.kill, spawn=rig.spawn,
                           sleep=rig.sleep, clock=rig.clock, proc_root=rig.proc.root, me=900)
    assert result["refused"]
    assert not any(c[0] == "kill-session" for c in rig.tmux.calls)
    assert json.loads(stop.lock_path(rig.cfg).read_text())["op"] == "theirs"
    assert not stop.result_path(rig.cfg).exists()


def test_run_takes_the_lock_over_and_releases_it(tmp_path):
    rig = Rig(tmp_path)
    rig.run()
    assert not stop.lock_path(rig.cfg).exists()


def test_wait_ignores_a_result_with_another_op(tmp_path):
    cfg = _cfg(tmp_path)
    stop.result_path(cfg).parent.mkdir(parents=True)
    stop.result_path(cfg).write_text(json.dumps({"op": "other", "finished_at": "x"}))
    t = [0.0]
    got = stop.wait_for_result(cfg, "mine", sleep=lambda s: t.__setitem__(0, t[0] + s),
                               clock=lambda: t[0], timeout=5)
    assert got is None
    stop.result_path(cfg).write_text(json.dumps({"op": "mine", "finished_at": "x"}))
    assert stop.wait_for_result(cfg, "mine", sleep=lambda s: None, clock=lambda: 0.0)["op"] == "mine"


# --------------------------------------------------------------------------- ownership


def test_own_sessions_are_the_base_and_its_group_only(tmp_path):
    cfg = _cfg(tmp_path)
    tmux = FakeTmux(sessions=[("pantheon", "pantheon"), ("pantheon-4756", "pantheon"),
                              ("pantheon-research", ""), ("main", "")])
    assert stop.own_sessions(cfg, tmux) == ["pantheon", "pantheon-4756"]
    assert not stop.server_ends(cfg, tmux)
    assert stop.server_ends(cfg, FakeTmux(sessions=[("pantheon", "pantheon"), ("pantheon-1", "pantheon")]))


def test_end_own_sessions_reports_a_failed_kill_as_failed(tmp_path):
    cfg = _cfg(tmp_path)
    tmux = FakeTmux(sessions=[("pantheon", "pantheon"), ("pantheon-1", "pantheon"), ("main", "")],
                    fail_kill={"pantheon-1"})
    ended, failed = stop.end_own_sessions(cfg, tmux)
    assert ended == ["pantheon"] and failed == ["pantheon-1"]
    assert not any(c == ("kill-session", "-t", "=main") for c in tmux.calls)


# --------------------------------------------------------------------------- the manifest


def test_manifest_never_lists_the_stop_its_ancestors_or_their_other_children(tmp_path):
    """The deck route: run-shell's shell (child of the server) -> bin/pantheon -> the stop."""
    rig = Rig(tmp_path)
    rig.proc.add(40, 10, name="sh.exe")              # the run-shell job
    rig.proc.add(41, 40, name="bash.exe")            # bin/pantheon
    rig.proc.add(42, 41, name="python3.12.exe")      # the stop
    rig.proc.add(43, 41, name="sleep.exe")           # a sibling in the caller's own tree
    found = stop.manifest(rig.cfg, True, run=rig.tmux, proc_root=rig.proc.root, me=42)
    pids = {e["msys_pid"] for e in found.entries}
    assert pids == {20, 21, 30, 31}
    assert found.server["msys_pid"] == 10


def test_a_watch_pid_that_is_not_the_watcher_is_left_alone(tmp_path):
    rig = Rig(tmp_path)
    rig.proc.add(77, 1, name="python3.12.exe", cmdline="python -m something.else")
    watch.pid_path(rig.cfg).parent.mkdir(parents=True, exist_ok=True)
    watch.pid_path(rig.cfg).write_text("77\n")
    assert stop.watcher_proc(rig.cfg, stop.scan(rig.proc.root), rig.proc.root) is None
    result = rig.run()
    assert result["watcher"] == "not running"
    assert rig.signals == [] and rig.proc.alive(77)


def test_a_window_linked_into_another_session_is_kept(tmp_path):
    rig = Rig(tmp_path, sessions=[("pantheon", ""), ("main", "")],
              windows={"pantheon": [("@1", "DECK"), ("@2", "agent")], "main": [("@2", "agent"), ("@9", "sh")]},
              panes={"@1": [20], "@2": [30], "@9": [60]})
    rig.proc.add(60, 10)
    found = stop.manifest(rig.cfg, False, run=rig.tmux, proc_root=rig.proc.root, me=900)
    assert {e["msys_pid"] for e in found.entries} == {20, 21}
    assert found.kept_linked == ["agent (also in main)"]
    rig.die_on_kill = False
    result = rig.run()
    assert result["kept_linked"] == ["agent (also in main)"]
    assert rig.proc.alive(30) and rig.proc.alive(31) and rig.proc.alive(60)
    assert "Kept, shared with another session" in stop.summary(result)


def test_rescan_picks_up_a_child_born_after_the_first_scan(tmp_path):
    rig = Rig(tmp_path)
    entries = stop.manifest(rig.cfg, True, run=rig.tmux, proc_root=rig.proc.root, me=900).entries
    rig.proc.remove(31)                              # its parent already exited ...
    rig.proc.add(32, 31, name="node.exe")            # ... after starting this one
    late = stop.rescan(entries, rig.server, True, rig.proc.root, 900)
    assert [p["msys_pid"] for p in late] == [32]


def test_rescan_does_not_trust_a_recycled_parent_pid(tmp_path):
    """Pane child 31 exits; an unrelated process takes msys pid 31 and starts 32: not Pantheon's."""
    rig = Rig(tmp_path)
    entries = stop.manifest(rig.cfg, True, run=rig.tmux, proc_root=rig.proc.root, me=900).entries
    rig.proc.remove(31)
    rig.proc.add(31, 1, winpid=55555, name="unrelated.exe")
    rig.proc.add(32, 31, name="unrelated-child.exe")
    assert stop.rescan(entries, rig.server, True, rig.proc.root, 900) == []
    # the server's pid recycled the same way is no root either
    rig.proc.remove(10)
    rig.proc.add(10, 1, winpid=66666, name="other.exe")
    rig.proc.add(33, 10, name="other-child.exe")
    assert stop.rescan([], rig.server, True, rig.proc.root, 900) == []


def test_on_a_shared_server_the_rescan_adds_none_of_the_other_sessions_panes(tmp_path):
    rig = Rig(tmp_path, sessions=[("pantheon", ""), ("main", "")],
              windows={"pantheon": [("@1", "DECK"), ("@2", "agent")], "main": [("@9", "sh")]},
              panes={"@1": [20], "@2": [30], "@9": [60]})
    rig.proc.add(60, 10)
    rig.proc.add(61, 60, name="vim.exe")
    result = rig.run()
    assert result["server"] == "kept" and result["server_kept_for"] == ["main"]
    assert rig.proc.alive(60) and rig.proc.alive(61) and rig.proc.alive(10)
    assert not any(c[0] == "exit-empty" for c in rig.tmux.calls)
    assert all(a[-1] not in ("10060", "10061", "10010") for a in rig.spawned)


def _nothing_of_theirs_ended(rig, result):
    assert rig.proc.alive(60) and rig.proc.alive(61) and rig.proc.alive(10)
    assert not any(c[0] == "exit-empty" for c in rig.tmux.calls)
    assert all(a[-1] not in ("10060", "10061", "10010") for a in rig.spawned)
    assert result["server"] == "kept" and "did not answer" in result["server_kept_for"][0]
    assert "Nothing left running" not in stop.summary(result)


def test_a_failed_session_query_on_a_shared_server_ends_none_of_the_other_sessions(tmp_path):
    """tmux stops answering list-sessions after the kill: that is "unknown", never "no one else"."""
    rig = Rig(tmp_path, sessions=[("pantheon", ""), ("main", "")],
              windows={"pantheon": [("@1", "DECK"), ("@2", "agent")], "main": [("@9", "sh")]},
              panes={"@1": [20], "@2": [30], "@9": [60]})
    rig.proc.add(60, 10)
    rig.proc.add(61, 60, name="vim.exe")
    rig.tmux.broken_after_kill = {"list-sessions"}
    _nothing_of_theirs_ended(rig, rig.run())


def test_a_failed_session_query_on_an_emptied_server_sends_no_kill_server(tmp_path):
    rig = Rig(tmp_path)
    rig.tmux.broken_after_kill = {"list-sessions"}

    def on_kill(name):
        Rig._killed(rig, name)
        rig.proc.add(60, 10)                         # someone opened a session meanwhile
        rig.proc.add(61, 60, name="vim.exe")
    rig.tmux.on_kill = on_kill
    _nothing_of_theirs_ended(rig, rig.run())


def test_a_failed_session_query_at_discovery_ends_nothing(tmp_path, monkeypatch, capsys):
    """list-sessions fails (not "no server") while the server and panes are alive: not "no sessions"."""
    rig = Rig(tmp_path)
    rig.tmux.broken = {"list-sessions"}
    result = rig.run()
    assert result["refused"] and result["reason"].startswith("tmux did not answer")
    assert not any(c[0] in ("kill-session", "exit-empty") for c in rig.tmux.calls)
    assert rig.spawned == [] and all(rig.proc.alive(p) for p in (10, 20, 21, 30, 31))
    assert not watch.stop_path(rig.cfg).exists()
    text = stop.summary(result)
    assert "Nothing left running" not in text and "tmux did not answer" in text
    monkeypatch.setenv("PANTHEON_STATE_DIR", rig.cfg.state_dir)
    assert stop.main(["wait", "--op", "op1"]) == 1


def test_a_failed_session_query_once_the_watcher_ended_still_ends_no_session(tmp_path):
    rig = _prepared_rig(tmp_path, rows=[_row()])
    rig.tmux.broken_nth = {"list-sessions": {2}}     # 1 = before the marker, 2 = at (b)
    result = rig.run(rows_source=lambda: [_row()])
    assert result["refused"] and result["watcher"] == "ended"
    assert "pantheon --restart" in result["reason"] and "pantheon --restart" in stop.summary(result)
    assert not any(c[0] in ("kill-session", "exit-empty") for c in rig.tmux.calls)
    assert rig.spawned == [] and not watch.stop_path(rig.cfg).exists()


def test_no_server_at_all_is_nothing_to_stop(tmp_path):
    rig = Rig(tmp_path, sessions=[], windows={}, server=None)
    result = rig.run()
    assert not result.get("refused") and result["sessions_ended"] == []
    assert stop.summary(result).endswith("Nothing left running.")


def test_a_failed_window_query_walks_and_force_ends_no_pane(tmp_path):
    """Which windows are shared is unknown: the sessions still end, no pane process is swept."""
    rig = Rig(tmp_path, sessions=[("pantheon", ""), ("main", "")],
              windows={"pantheon": [("@1", "DECK"), ("@2", "agent")], "main": [("@2", "agent")]},
              panes={"@1": [20], "@2": [30]})
    rig.tmux.broken_nth = {"list-windows -a": {2}}   # call 1 = run's agent check; 2 = the manifest's
    rig.die_on_kill = False
    result = rig.run()
    assert ("kill-session", "-t", "=pantheon") in rig.tmux.calls
    assert rig.spawned == [] and rig.proc.alive(30) and rig.proc.alive(31)
    assert result["not_checked"]
    text = stop.summary(result)
    assert "Not checked:" in text and "Nothing left running" not in text


# --------------------------------------------------------------------------- run_stop


def test_the_marker_is_written_before_any_session_is_ended(tmp_path):
    rig = Rig(tmp_path)
    seen = {}

    def on_kill(name):
        seen.setdefault("marker", watch.stop_path(rig.cfg).exists())
        Rig._killed(rig, name)
    rig.tmux.on_kill = on_kill
    rig.run()
    assert seen["marker"] is True
    assert json.loads(watch.stop_path(rig.cfg).read_text())["op"] == "op1"


def test_a_clean_stop_ends_everything_and_says_so(tmp_path):
    rig = Rig(tmp_path)
    rig.tmux.server = 10

    def on_kill(name):
        Rig._killed(rig, name)
        rig.proc.remove(10)                          # last session gone: the server exits
        rig.proc.remove(5)                           # and its exit-record parent with it
    rig.tmux.on_kill = on_kill
    result = rig.run()
    assert result["server"] == "ended" and result["left"] == [] and result["forced"] == []
    assert result["sessions_ended"] == ["pantheon"] and result["exit_record"] == "exited"
    assert stop.read_result(rig.cfg)["op"] == "op1"
    assert stop.summary(result).endswith("Nothing left running.")


def test_a_survivor_is_force_ended_by_its_windows_pid_without_tree_kill(tmp_path):
    rig = Rig(tmp_path)
    rig.die_on_kill = False
    result = rig.run()
    killed = [a for a in rig.spawned if "//PID" in a]
    assert killed and all("//T" not in a and "/T" not in a for a in killed)
    assert {a[-1] for a in killed} >= {"10021", "10031"}
    assert all(a[1:3] == ["//F", "//PID"] for a in killed)
    assert result["left"] == []


def test_a_recycled_pid_is_not_ended(tmp_path):
    rig = Rig(tmp_path)
    rig.die_on_kill = False

    def on_kill(name):
        (rig.proc.root / "31" / "winpid").write_text("55555\n")    # 31 now belongs to someone else
    rig.tmux.on_kill = on_kill
    rig.run()
    assert all(a[-1] not in ("55555", "10031") for a in rig.spawned)
    assert rig.proc.alive(31)


def test_the_server_is_still_running_when_its_pid_stays(tmp_path):
    rig = Rig(tmp_path)
    rig.leaves_when_empty = False
    result = rig.run()
    assert all(a[-1] != "10010" for a in rig.spawned)          # never by force: a session may open
    assert result["server"] == "still running"
    assert 10 in {p["msys_pid"] for p in result["left"]}
    assert "Still running:" in stop.summary(result) and "Nothing left running" not in stop.summary(result)


def test_an_empty_dedicated_server_is_told_to_leave(tmp_path):
    rig = Rig(tmp_path)
    result = rig.run()
    assert "exit-empty" in [c[0] for c in rig.tmux.calls]
    assert rig.spawned == [] and result["server"] == "ended"


@pytest.mark.parametrize("what", ["a session opened", "another server"])
def test_the_server_is_kept_when_it_is_not_empty_or_not_ours_at_the_last_moment(tmp_path, what):
    """Whatever happened since the last look, the end is decided inside the server."""
    rig = Rig(tmp_path)

    def change():
        if what == "a session opened":
            rig.tmux.sessions.append(("main", ""))
        else:
            rig.tmux.server = 77
    rig.tmux.before_the_look = change
    result = rig.run()
    assert not any(c[0] == "exit-empty" for c in rig.tmux.calls)
    assert result["server"] == "kept" and rig.proc.alive(10)


def test_the_sessions_are_judged_by_the_one_window_list_tmux_gave(tmp_path, monkeypatch):
    """The real row source used to ask tmux a second time, and no answer then hid a busy session."""
    rig = _prepared_rig(tmp_path, rows=[_row()])
    asked = []
    monkeypatch.setattr(stop.tmuxctl, "list_windows", lambda *a, **k: pytest.fail("asked tmux again"))
    monkeypatch.setattr(stop.tmuxctl, "parse_windows", lambda text: ["the list"])
    monkeypatch.setattr(stop.full_mod, "current_rows",
                        lambda cfg, windows=None: asked.append(windows) or
                        [_row(status=AgentStatus.WORKING, last_action="Bash")])
    _refused_nothing_ended(rig, rig.run(rows_source=None))
    assert asked == [["the list"]]


class _Handle:
    def __init__(self, world, pid):
        self.world, self.pid, self.name, self.session, self.closed = world, pid, "", 0, False
        self.created = world.created[pid]

    def alive(self):
        return self.world.running(self.pid)

    def close(self):
        self.closed = True


class _Windows:
    """The Windows side of a rig: its /proc programs plus native ones /proc does not show, each with
    a parent number and a start time. pantheon/winproc.py's own rules run over it."""

    def __init__(self, rig, monkeypatch):
        self.rig, self.native, self.stubborn, self.handles = rig, {}, set(), []
        self.created = {}
        for d in rig.proc.root.iterdir():
            self.created[int((d / "winpid").read_text())] = 10
        self.ended = {}
        real_below, inner = stop.winproc.below, rig.spawn
        monkeypatch.setattr(stop, "real_proc", lambda root: True)
        monkeypatch.setattr(stop.winproc, "hold", self.hold)
        monkeypatch.setattr(stop.winproc, "created",
                            lambda pid: self.created.get(pid) if self.running(pid) else None)
        monkeypatch.setattr(stop.winproc, "below", lambda roots, keep_out=(): real_below(
            roots, keep_out, table=lambda: {p: v for p, v in self.native.items() if self.running(p)},
            opener=self.hold))

        def spawn(argv):
            pid = int(argv[-1])
            if pid in self.native:
                rig.spawned.append(list(argv))
                if pid not in self.stubborn:
                    self.ended[pid] = True
                return _cp(0)
            return inner(argv)
        rig.spawn = spawn

    def start(self, pid, parent, name="codex.exe", at=20):
        self.native[pid], self.created[pid] = (parent, name), at

    def running(self, pid):
        return pid not in self.ended if pid in self.native else self.rig.proc.by_winpid(pid) is not None

    def hold(self, pid):
        if not pid or not self.running(pid):
            return None
        self.handles.append(_Handle(self, pid))
        return self.handles[-1]

    def sent(self):
        return [int(a[-1]) for a in self.rig.spawned if int(a[-1]) in self.native]


def test_a_codex_that_outlives_its_parent_is_ended_and_one_that_stays_is_reported(tmp_path, monkeypatch):
    """codex.exe runs under a node program: /proc shows neither it nor whose it is afterwards."""
    rig = Rig(tmp_path)
    world = _Windows(rig, monkeypatch)
    world.start(501, 10031)
    world.start(502, 10031)
    world.start(503, 10031, name="python.exe")                     # not an agent: leaves by itself
    world.start(504, 999)                                          # somebody else's
    world.start(505, 10031, at=5)                                  # older than the parent it names
    world.stubborn = {502}
    result = rig.run()
    assert world.sent() == [501, 502]
    assert [p["winpid"] for p in result["left"]] == [502]
    assert "codex.exe (pid 502)" in stop.summary(result)
    assert world.handles and all(h.closed for h in world.handles)


def test_a_codex_started_while_the_stop_is_under_way_is_ended_too(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    world = _Windows(rig, monkeypatch)

    def on_kill(name):
        world.start(501, 10031)                                    # its parent ends right after
        Rig._killed(rig, name)
    rig.tmux.on_kill = on_kill
    rig.run()
    assert not rig.proc.alive(31) and world.sent() == [501]


def test_a_window_linked_into_another_session_meanwhile_is_left_alone(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    world = _Windows(rig, monkeypatch)
    world.start(501, 10031)
    world.start(502, 10021)

    def on_kill(name):
        rig.tmux.sessions.append(("main", ""))
        rig.tmux.windows["main"] = [("@2", "agent")]               # panes 30 and 31 are main's now
    rig.tmux.on_kill = on_kill
    result = rig.run()
    assert rig.proc.alive(30) and rig.proc.alive(31) and world.running(501)
    assert not rig.proc.alive(20) and not rig.proc.alive(21) and world.sent() == [502]
    assert result["server"] == "kept" and result["left"] == []


def test_a_stop_that_breaks_off_lets_go_of_what_it_held(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    world = _Windows(rig, monkeypatch)
    world.start(501, 10031)

    def on_kill(name):
        raise UnicodeDecodeError("utf-8", b"x", 0, 1, "bad answer")
    rig.tmux.on_kill = on_kill
    result = rig.run()
    assert "UnicodeDecodeError" in result["error"] and world.sent() == []
    assert world.handles and all(h.closed for h in world.handles)


def test_the_sessions_are_judged_last_right_before_they_end(tmp_path, monkeypatch):
    """Nothing slow may come between the last look at the sessions and their end."""
    rig = _prepared_rig(tmp_path, rows=[_row()])
    world, order = _Windows(rig, monkeypatch), []
    real_below, real_covered = stop.winproc.below, stop.not_covered
    monkeypatch.setattr(stop.winproc, "below", lambda *a, **k: order.append("look") or real_below(*a, **k))
    monkeypatch.setattr(stop, "not_covered", lambda *a: order.append("judge") or real_covered(*a))
    inner = rig.tmux.on_kill
    rig.tmux.on_kill = lambda name: (order.append("end"), inner(name))
    rig.run(rows_source=lambda: [_row()])
    assert world.handles and order[:order.index("end") + 1] == ["judge", "look", "judge", "end"]


def test_a_session_that_opens_after_the_server_was_told_to_leave_keeps_it(tmp_path):
    rig = Rig(tmp_path)
    rig.tmux.on_empty = lambda: rig.tmux.sessions.append(("main", ""))
    result = rig.run()
    assert result["server"] == "kept" and rig.proc.alive(10) and rig.spawned == []


def test_a_server_that_falls_silent_after_it_was_told_to_leave_is_not_forced(tmp_path):
    rig = Rig(tmp_path)
    rig.tmux.on_empty = lambda: rig.tmux.broken.add("list-sessions")
    result = rig.run()
    assert result["server"] == "kept" and rig.proc.alive(10) and rig.spawned == []


@pytest.mark.parametrize("silent", [{"list-panes -a"}, {"list-panes -a", "list-sessions"}])
def test_when_tmux_does_not_say_whose_windows_are_left_nothing_in_them_is_ended(tmp_path, monkeypatch, silent):
    rig = Rig(tmp_path)
    world = _Windows(rig, monkeypatch)
    world.start(501, 10031)

    def on_kill(name):
        rig.tmux.sessions.append(("main", ""))
        rig.tmux.windows["main"] = [("@2", "agent")]
        rig.tmux.broken |= silent
    rig.tmux.on_kill = on_kill
    result = rig.run()
    assert rig.spawned == [] and world.running(501) and rig.proc.alive(31)
    said = stop.summary(result)
    assert "tmux did not answer" in said and "codex.exe (pid 501)" in said


def test_a_linked_window_keeps_a_codex_whose_node_has_ended(tmp_path, monkeypatch):
    """The parent seen before is what ties it to the window; nothing shows it any more."""
    rig = Rig(tmp_path)
    world = _Windows(rig, monkeypatch)
    world.start(500, 10030, name="node.exe")
    world.start(501, 500, at=30)
    world.start(502, 10031)                                        # 31 is in the window too, and ends

    def on_kill(name):
        rig.tmux.sessions.append(("main", ""))
        rig.tmux.windows["main"] = [("@2", "agent")]
        world.ended[500] = True
        rig.proc.remove(31)
    rig.tmux.on_kill = on_kill
    rig.run()
    assert world.sent() == [] and world.running(501) and world.running(502)


def test_a_first_look_that_fails_lets_go_of_what_it_opened(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    world = _Windows(rig, monkeypatch)
    monkeypatch.setattr(stop.winproc, "below", lambda *a, **k: (_ for _ in ()).throw(ValueError("odd")))
    result = rig.run()
    assert "ValueError" in result["error"] and not rig.tmux.killed_any
    assert world.handles and all(h.closed for h in world.handles)


def test_an_unrelated_session_means_no_kill_server(tmp_path):
    rig = Rig(tmp_path, sessions=[("pantheon", ""), ("main", "")],
              windows={"pantheon": [("@1", "DECK"), ("@2", "agent")], "main": []})
    result = rig.run()
    assert not any(c[0] == "exit-empty" for c in rig.tmux.calls)
    assert result["server"] == "kept"


def test_the_watcher_is_signalled_and_its_children_swept(tmp_path):
    rig = Rig(tmp_path)
    rig.proc.add(70, 1, name="python3.12.exe", cmdline="python -m pantheon.health.watch")
    rig.proc.add(71, 70, name="pwsh.exe")
    watch.pid_path(rig.cfg).parent.mkdir(parents=True, exist_ok=True)
    watch.pid_path(rig.cfg).write_text("70\n")

    def kill(pid, sig):
        assert watch.stop_path(rig.cfg).exists(), "signalled before the marker was written"
        rig.signals.append((pid, sig))
        rig.proc.remove(70)                          # os._exit at once; its child is reparented
        (rig.proc.root / "71" / "ppid").write_text("1\n")
    rig.kill = kill
    result = rig.run()
    assert rig.signals == [(70, signal.SIGTERM)]
    assert result["watcher"] == "ended"
    assert any(a[-1] == "10071" for a in rig.spawned) and not rig.proc.alive(71)


def test_a_watcher_that_leaves_on_the_marker_still_has_its_child_swept(tmp_path, monkeypatch):
    """The marker makes the watcher release its pid file and exit on its own, before the stop
    reads it: its identity and children were captured before the marker, so 71 is still ended."""
    rig = Rig(tmp_path)
    rig.proc.add(70, 1, name="python3.12.exe", cmdline="python -m pantheon.health.watch")
    rig.proc.add(71, 70, name="pwsh.exe")
    watch.pid_path(rig.cfg).parent.mkdir(parents=True, exist_ok=True)
    watch.pid_path(rig.cfg).write_text("70\n")
    real_marker = stop.write_marker

    def marker_then_watcher_leaves(cfg, op):
        real_marker(cfg, op)
        watch.pid_path(rig.cfg).unlink()             # release()
        rig.proc.remove(70)
        (rig.proc.root / "71" / "ppid").write_text("1\n")
    monkeypatch.setattr(stop, "write_marker", marker_then_watcher_leaves)
    result = rig.run()
    assert rig.signals == []                         # nothing left to signal
    assert result["watcher"] == "ended"
    assert any(a[-1] == "10071" for a in rig.spawned) and not rig.proc.alive(71)
    assert stop.summary(result).endswith("Nothing left running.")


def test_a_reparented_lookalike_that_started_after_the_stop_is_reported_not_ended(tmp_path):
    rig = Rig(tmp_path)
    rig.proc.add(80, 1, name="python3.12.exe", cmdline=f"python {ROOT_TEXT}/x.py", start=150)
    rig.proc.add(81, 1, name="python3.12.exe", cmdline="python -m pantheon.old", start=50)   # older
    rig.proc.add(82, 1, name="notepad.exe", cmdline="notepad", start=150)                    # unrelated
    result = rig.run()
    assert [p["msys_pid"] for p in result["unverified"]] == [80]
    assert rig.proc.alive(80) and all(a[-1] != "10080" for a in rig.spawned)
    assert "May be Pantheon's; not ended" in stop.summary(result)
    assert "Nothing verified left running." in stop.summary(result)


def _codex(job, window):
    return _row(f"cx-{job}", AgentStatus.RUNNING, window=window, name=f"codex:{job}", provider="codex",
                job_id=job)


def _prepared_rig(tmp_path, rows=None):
    """A real prepare for op1 (every question answered yes): by default Claude s-1 between turns
    and Codex job j1 running, which needed and got a yes."""
    rig = Rig(tmp_path)
    rig.proc.add(70, 1, name="python3.12.exe", cmdline="python -m pantheon.health.watch")
    watch.pid_path(rig.cfg).parent.mkdir(parents=True, exist_ok=True)
    watch.pid_path(rig.cfg).write_text("70\n")
    rig.kill = lambda pid, sig: (rig.signals.append((pid, sig)), rig.proc.remove(pid))
    rows = [_row(), _codex("j1", 5)] if rows is None else rows
    code, _ = _prep(rig.cfg, rows, tmux=rig.tmux, wait=False, op="op1", confirm=lambda l, q: True)
    assert code == 0
    return rig


LATER = {
    "a Claude session started a turn": [_row(status=AgentStatus.WORKING, last_action="Bash"), _codex("j1", 5)],
    "a new Codex job started": [_row(), _codex("j1", 5), _codex("j2", 6)],
}


def test_what_prepare_covered_does_not_refuse(tmp_path):
    rig = _prepared_rig(tmp_path)
    result = rig.run(rows_source=lambda: [_row(), _codex("j1", 5)])
    assert not result.get("refused") and result["sessions_ended"] == ["pantheon"]


@pytest.mark.parametrize("what", sorted(LATER))
def test_something_new_before_the_marker_refuses_and_ends_nothing(tmp_path, what):
    rig = _prepared_rig(tmp_path)
    result = rig.run(rows_source=lambda: LATER[what])
    assert result["refused"] and result["changed"]
    assert not watch.stop_path(rig.cfg).exists()
    assert rig.signals == [] and rig.spawned == [] and rig.proc.alive(70)
    assert not any(c[0] in ("kill-session", "exit-empty") for c in rig.tmux.calls)
    assert not stop.lock_path(rig.cfg).exists()
    assert stop.read_result(rig.cfg)["refused"] is True
    text = stop.summary(result)
    assert text.startswith("Not stopped: something started after you pressed stop") and "nothing was ended" in text


@pytest.mark.parametrize("what", sorted(LATER))
def test_something_new_while_the_watcher_ends_refuses_before_any_session(tmp_path, what):
    reads = iter([[_row(), _codex("j1", 5)], LATER[what]])
    rig = _prepared_rig(tmp_path)
    result = rig.run(rows_source=lambda: next(reads))
    assert result["refused"] and result["watcher"] == "ended"
    assert not watch.stop_path(rig.cfg).exists(), "the marker would keep a restarted watcher away"
    assert not any(c[0] in ("kill-session", "exit-empty") for c in rig.tmux.calls)
    assert rig.spawned == [] and rig.proc.alive(20) and rig.proc.alive(31)
    assert not stop.lock_path(rig.cfg).exists()
    assert "pantheon --restart brings it back" in stop.summary(result)


def _refused_nothing_ended(rig, result):
    assert result["refused"] and result["changed"]
    assert not any(c[0] in ("kill-session", "exit-empty") for c in rig.tmux.calls)
    assert rig.spawned == [] and rig.proc.alive(31)


def test_a_new_codex_job_in_a_saved_codex_session_is_not_covered(tmp_path):
    """j1 was already done at prepare (no yes asked); the same Codex session starts j2."""
    done = _row("cx-s", AgentStatus.DONE, window=5, name="codex:x", provider="codex", job_id="j1")
    rig = _prepared_rig(tmp_path, rows=[_row(), done])
    later = _row("cx-s", AgentStatus.RUNNING, window=5, name="codex:x", provider="codex", job_id="j2")
    _refused_nothing_ended(rig, rig.run(rows_source=lambda: [_row(), later]))


def test_a_session_that_went_silent_after_prepare_needs_its_own_yes(tmp_path):
    rig = _prepared_rig(tmp_path, rows=[_row()])
    _refused_nothing_ended(rig, rig.run(rows_source=lambda: [_row(status=AgentStatus.QUIET)]))


def test_a_silent_session_that_got_its_yes_in_prepare_goes_ahead(tmp_path):
    rig = _prepared_rig(tmp_path, rows=[_row(status=AgentStatus.QUIET)])
    result = rig.run(rows_source=lambda: [_row(status=AgentStatus.QUIET)])
    assert not result.get("refused") and result["sessions_ended"] == ["pantheon"]


@pytest.mark.parametrize("new", [
    _row("s-2", AgentStatus.WAITING_INPUT, window=4, name="new_one"),
    _row("s-2", AgentStatus.WORKING, window=4, name="new_one", last_action="session started"),
    _row("pane:%9", AgentStatus.IDLE, window=9, name="mystery"),
], ids=["settled", "just-started", "no-id"])
def test_a_conversation_opened_after_prepare_is_ended_and_its_id_saved(tmp_path, new):
    """Between turns, a conversation prepare never saw ends with the rest, and its id (when it
    has one) is saved in the result so it can be resumed."""
    rig = _prepared_rig(tmp_path, rows=[_row()])
    result = rig.run(rows_source=lambda: [_row(), new])
    assert not result.get("refused") and result["sessions_ended"] == ["pantheon"]
    ids = [e["session_id"] for e in result["claude"]]
    assert ids == (["s-1"] if new.session_id.startswith("pane:") else ["s-1", "s-2"])
    assert stop.read_result(rig.cfg)["claude"] == result["claude"]


def test_a_new_conversation_mid_turn_still_refuses(tmp_path):
    rig = _prepared_rig(tmp_path, rows=[_row()])
    busy = _row("s-2", AgentStatus.WORKING, window=4, name="new_one", last_action="Bash")
    _refused_nothing_ended(rig, rig.run(rows_source=lambda: [_row(), busy]))


def test_a_failed_window_read_hides_no_busy_session(tmp_path):
    """The real row source folds rows onto tmux's windows; when tmux does not list them it
    returns no in-session rows at all (tmuxctl.list_windows -> []), hiding a session mid-turn."""
    rig = _prepared_rig(tmp_path, rows=[_row()])
    rig.tmux.broken = {"list-windows -a"}
    busy = _row(status=AgentStatus.WORKING, last_action="Bash")

    def production_like():
        return [] if "list-windows -a" in rig.tmux.broken else [busy]
    result = rig.run(rows_source=production_like)
    _refused_nothing_ended(rig, result)
    assert "tmux did not list the windows" in result["changed"]
    assert not watch.stop_path(rig.cfg).exists() and rig.proc.alive(70)


def test_a_snapshot_with_no_consent_record_refuses(tmp_path):
    rig = Rig(tmp_path)
    rig.take()
    old = stop.read_snapshot(rig.cfg)
    old.pop("consent", None)
    stop._write_json(stop.snapshot_path(rig.cfg), old)
    _refused_nothing_ended(rig, rig.run())


def test_run_stop_never_raises(tmp_path):
    rig = Rig(tmp_path)

    def broken(*a, **k):
        raise RuntimeError("tmux exploded")
    rig.take()
    result = stop.run_stop(rig.cfg, "op1", run=broken, kill=rig.kill, spawn=rig.spawn, sleep=rig.sleep,
                           clock=rig.clock, proc_root=rig.proc.root, me=900, rows_source=lambda: [])
    assert "tmux exploded" in result["error"]
    assert stop.read_result(rig.cfg)["error"] == result["error"]
    assert not stop.lock_path(rig.cfg).exists()


def test_summary_names_leftovers_and_failed_sessions():
    text = stop.summary({"sessions_ended": ["pantheon"], "server": "kept", "server_kept_for": ["main"],
                         "watcher": "ended", "claude": [{"session_id": "a"}], "no_id": [],
                         "failed_sessions": ["pantheon-2"],
                         "left": [{"msys_pid": 5, "winpid": 6, "name": "node.exe"}]})
    assert "node.exe (pid 6)" in text and "pantheon-2" in text
    assert "Nothing left running" not in text
    assert "tmux server kept for main" in text and "1 Claude conversation saved" in text


_CLEAN = {"op": "w1", "finished_at": "x", "sessions_ended": ["pantheon"], "server": "ended",
          "watcher": "ended", "exit_record": "exited", "failed_sessions": [], "left": [],
          "unverified": [], "not_checked": []}


@pytest.mark.parametrize("change, words", [
    ({"watcher": "still running"}, "freeze watcher STILL RUNNING"),
    ({"exit_record": "still running"}, "exit-record shell is still running"),
])
def test_a_surviving_helper_is_never_called_clean(tmp_path, monkeypatch, capsys, change, words):
    result = {**_CLEAN, **change}
    text = stop.summary(result)
    assert words in text and "Nothing left running" not in text
    assert stop.incomplete(result)
    # the CLI status path: `stop wait` prints it and exits 1
    monkeypatch.setenv("PANTHEON_STATE_DIR", str(tmp_path / "state"))
    stop.result_path(_cfg(tmp_path)).parent.mkdir(parents=True)
    stop.result_path(_cfg(tmp_path)).write_text(json.dumps(result))
    assert stop.main(["wait", "--op", "w1"]) == 1
    assert words in capsys.readouterr().out


def test_cli_wait_exit_codes_for_clean_and_unverified(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PANTHEON_STATE_DIR", str(tmp_path / "state"))
    path = stop.result_path(_cfg(tmp_path))
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_CLEAN))
    assert stop.main(["wait", "--op", "w1"]) == 0
    assert capsys.readouterr().out.rstrip().endswith("Nothing left running.")
    path.write_text(json.dumps({**_CLEAN, "unverified": [{"msys_pid": 8, "winpid": 9, "name": "py.exe"}]}))
    assert stop.main(["wait", "--op", "w1"]) == 1
    assert capsys.readouterr().out.rstrip().endswith("Nothing verified left running.")
    # an exit-record shell still up while the server is kept is not a leftover of the stop
    path.write_text(json.dumps({**_CLEAN, "server": "kept", "server_kept_for": ["main"],
                                "exit_record": "still running"}))
    assert stop.main(["wait", "--op", "w1"]) == 0


# --------------------------------------------------------------------------- reopen on next start

_STOPPED_AT = "2026-12-18T19:01:33Z"
_STOPPED_EPOCH = 1797620493.0   # _STOPPED_AT as epoch seconds


def _stopped(tmp_path, claude=None, **extra):
    cfg = _cfg(tmp_path)
    entries = claude if claude is not None else [
        {"session_id": "a-1", "folder": "C:/p/assistant", "window_name": "ASSISTANT", "window_index": 3,
         "role": "assistant"},
        {"session_id": "e-1", "folder": str(tmp_path), "window_name": "equity_pulse", "window_index": 4,
         "role": "session"},
    ]
    stop._write_json(stop.result_path(cfg), {"op": "op1", "finished_at": _STOPPED_AT, "claude": entries, **extra})
    return cfg


def _created(epoch):
    return lambda *a, **k: _cp(0, f"{int(epoch)}\n")


class _Started:
    def __init__(self, ok=True):
        self.calls, self.ok = [], ok

    def __call__(self, folder, cfg, provider, interactive, msg, options):
        self.calls.append((folder, options))
        return type("R", (), {"ok": self.ok, "window_index": 7, "message": "" if self.ok else "no"})()


def test_stop_epoch_constant_matches_the_iso_time():
    assert stop._epoch(_STOPPED_AT) == _STOPPED_EPOCH


def test_first_deck_after_a_stop_reopens_each_saved_session_once_not_the_assistant(tmp_path):
    cfg, start = _stopped(tmp_path), _Started()
    run, now = _created(_STOPPED_EPOCH + 600), _STOPPED_EPOCH + 610
    record = stop.reopen_after_stop(cfg, run=run, start=start, provider=object(), now=now)
    assert start.calls == [(str(tmp_path), {"resume": "e-1", "window_name": "equity_pulse"})]
    assert [e["session_id"] for e in record["resumed"]] == ["e-1"] and record["failed"] == []
    assert stop.reopen_message(record) == ("after the stop: 1 session back on their conversations", False)
    # a second deck (or a deck-only restart) for the same stop opens nothing
    assert stop.reopen_after_stop(cfg, run=run, start=start, provider=object(), now=now) is None
    assert len(start.calls) == 1


def test_an_old_tmux_session_means_a_deck_restart_and_reopens_nothing(tmp_path):
    cfg, start = _stopped(tmp_path), _Started()
    run = _created(_STOPPED_EPOCH + 600)
    assert stop.reopen_after_stop(cfg, run=run, start=start, provider=object(),
                                  now=_STOPPED_EPOCH + 600 + stop.REOPEN_WINDOW_S + 1) is None
    assert start.calls == [] and not stop.reopen_path(cfg).exists()


def test_a_session_made_before_the_stop_finished_reopens_nothing(tmp_path):
    cfg, start = _stopped(tmp_path), _Started()
    assert stop.reopen_after_stop(cfg, run=_created(_STOPPED_EPOCH - 5), start=start, provider=object(),
                                  now=_STOPPED_EPOCH + 5) is None
    assert start.calls == []


def test_a_full_restart_after_the_stop_owns_the_reopen(tmp_path):
    cfg, start = _stopped(tmp_path), _Started()
    snap = Path(cfg.state_dir) / full.SNAPSHOT_FILE
    snap.write_text("{}")
    os.utime(snap, (_STOPPED_EPOCH + 60, _STOPPED_EPOCH + 60))
    assert stop.reopen_after_stop(cfg, run=_created(_STOPPED_EPOCH + 120), start=start, provider=object(),
                                  now=_STOPPED_EPOCH + 130) is None
    assert start.calls == []


def test_a_refused_or_missing_stop_reopens_nothing(tmp_path):
    start = _Started()
    run, now = _created(_STOPPED_EPOCH + 600), _STOPPED_EPOCH + 610
    assert stop.reopen_after_stop(_cfg(tmp_path), run=run, start=start, now=now) is None
    cfg = _stopped(tmp_path, refused=True)
    assert stop.reopen_after_stop(cfg, run=run, start=start, now=now) is None
    assert start.calls == []


def test_an_open_conversation_is_left_and_a_failure_is_named(tmp_path):
    entries = [
        {"session_id": "e-1", "folder": str(tmp_path), "window_name": "equity_pulse", "role": "session"},
        {"session_id": "g-1", "folder": str(tmp_path), "window_name": "garden", "role": "session"},
        {"session_id": "n-1", "folder": None, "window_name": "nofolder", "role": "session"},
    ]
    cfg, start = _stopped(tmp_path, claude=entries), _Started(ok=False)
    record = stop.reopen_after_stop(cfg, live_ids=["e-1"], run=_created(_STOPPED_EPOCH + 600), start=start,
                                    provider=object(), now=_STOPPED_EPOCH + 610)
    assert [c[1]["resume"] for c in start.calls] == ["g-1"]
    assert [e["session_id"] for e in record["already_open"]] == ["e-1"]
    assert sorted(f["session_id"] for f in record["failed"]) == ["g-1", "n-1"]
    message, warn = stop.reopen_message(record)
    assert warn and "did NOT reopen: nofolder (n-1); garden (g-1)" in message
    assert json.loads(stop.reopen_path(cfg).read_text())["op"] == "op1"


def test_dry_run_ends_and_writes_nothing(tmp_path):
    rig = Rig(tmp_path, sessions=[("pantheon", ""), ("pantheon-research", "")],
              windows={"pantheon": [("@1", "DECK"), ("@2", "agent")]})
    text = stop.dry_run(rig.cfg, run=rig.tmux, rows_source=lambda: [_row()], proc_root=rig.proc.root)
    assert "sessions it would end: pantheon" in text and "pantheon-research" in text
    assert "processes under Pantheon: 4" in text
    assert not any(c[0] in ("kill-session", "exit-empty") for c in rig.tmux.calls)
    assert rig.spawned == [] and not Path(rig.cfg.state_dir).exists()

"""pantheon/winproc.py: a Windows number is acted on only while its process is held.

The rules run against made-up process lists. The tests of the real Windows calls only look: at this
test process, and at a `sleep` it started itself. Nothing is ended by number here.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from pantheon import stop, winproc
from pantheon.health import watch

ON_WINDOWS = Path("/proc/self/winpid").exists()
windows_only = pytest.mark.skipif(not ON_WINDOWS, reason="needs MSYS2 on Windows")


class FakeHeld:
    def __init__(self, pid, created, session=0, name="", running=True):
        self.pid, self.created, self.session, self.name = pid, created, session, name
        self.running, self.closed = running, False

    def alive(self):
        return self.running

    def close(self):
        self.closed = True


def _found(people, tables, roots=(10,), keep_out=()):
    """`below` over made-up processes. `tables` = the process list at each of its two readings."""
    readings = iter(tables)
    held = winproc.below([people[r] for r in roots], keep_out, table=lambda: next(readings), opener=people.get)
    return sorted(h.pid for h in held)


def test_only_children_younger_than_their_parent_are_under_it():
    people = {10: FakeHeld(10, 100), 11: FakeHeld(11, 110), 12: FakeHeld(12, 120), 13: FakeHeld(13, 50)}
    table = {10: (1, "tmux.exe"), 11: (10, "node.exe"), 12: (11, "codex.exe"),
             13: (10, "game.exe")}              # started by an earlier program that had number 10
    assert _found(people, [table, table]) == [11, 12]
    assert people[13].closed and not people[12].closed


def test_a_number_that_changed_hands_between_the_list_and_the_opening_is_dropped():
    people = {10: FakeHeld(10, 100), 11: FakeHeld(11, 130)}
    before = {10: (1, "tmux.exe"), 11: (10, "codex.exe")}
    after = {10: (1, "tmux.exe"), 11: (900, "game.exe")}
    assert _found(people, [before, after]) == []
    assert people[11].closed


def test_another_windows_session_and_what_is_kept_out_are_not_walked():
    people = {n: FakeHeld(n, n * 10) for n in (10, 11, 12, 13, 14)}
    people[11].session = 1                       # on the user's own desktop
    table = {10: (1, "tmux.exe"), 11: (10, "claude.exe"), 12: (11, "claude.exe"),
             13: (10, "python.exe"), 14: (13, "codex.exe")}
    assert _found(people, [table, table], keep_out=[13]) == []


@windows_only
def test_the_real_calls_describe_this_process_and_its_child():
    me = int(Path("/proc/self/winpid").read_text())
    child = subprocess.Popen(["/usr/bin/sleep", "20"], stdin=subprocess.DEVNULL)
    try:
        with winproc.hold(me) as mine:
            number = int(Path(f"/proc/{child.pid}/winpid").read_text())
            with winproc.hold(number) as held:
                assert mine.alive() and held.alive() and held.created >= mine.created
                assert held.session == mine.session and winproc.created(number) == held.created
                assert winproc.processes()[me][1].lower().startswith("python")
                child.kill()
                child.wait()
                deadline = time.monotonic() + 10       # MSYS2 reports the end a moment before Windows
                while held.alive() and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert not held.alive()
                assert winproc.hold(number) is None     # gone, though its number is still held
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


@pytest.mark.parametrize("number", [None, 0, -4, 4294967292])
def test_no_number_and_a_number_nobody_has_hold_nothing(number):
    assert winproc.hold(number) is None and winproc.created(number) is None


# ------------------------------------------------------------------ the forced end


def _record(tmp_path, monkeypatch, held):
    folder = tmp_path / "proc" / "31"
    folder.mkdir(parents=True)
    (folder / "winpid").write_text("10031")
    monkeypatch.setattr(stop, "real_proc", lambda root: True)
    monkeypatch.setattr(winproc, "hold", lambda pid: held)
    return {"msys_pid": 31, "winpid": 10031, "name": "bash", "created": 500}


def test_a_forced_end_holds_the_process_until_taskkill_is_done(tmp_path, monkeypatch):
    held, seen = FakeHeld(10031, 500), []
    proc = _record(tmp_path, monkeypatch, held)
    assert stop.force_end(proc, lambda argv: seen.append((argv[-1], held.closed)), tmp_path / "proc")
    assert seen == [("10031", False)] and held.closed


@pytest.mark.parametrize("held", [None, FakeHeld(10031, 501)], ids=["cannot be held", "started later"])
def test_a_process_that_is_not_proven_the_same_is_left_alone(tmp_path, monkeypatch, held):
    """Both numbers match, but it started at another moment: a later process got them both."""
    proc = _record(tmp_path, monkeypatch, held)
    assert not stop.force_end(proc, lambda argv: pytest.fail("ended"), tmp_path / "proc")
    assert held is None or held.closed


def test_a_process_recorded_without_its_start_time_is_left_alone(tmp_path, monkeypatch):
    proc = _record(tmp_path, monkeypatch, FakeHeld(10031, 500))
    del proc["created"]
    assert not stop.force_end(proc, lambda argv: pytest.fail("ended"), tmp_path / "proc")


@pytest.mark.parametrize("created, signalled", [(500, True), (501, False)], ids=["the same", "a later one"])
def test_the_watcher_is_signalled_only_while_it_is_held_and_the_same(tmp_path, monkeypatch, created, signalled):
    held, seen = FakeHeld(10031, created), []
    proc = _record(tmp_path, monkeypatch, held)
    clock = iter(range(0, 10_000, 50))
    stop.end_watcher(proc, lambda pid, sig: seen.append((pid, held.closed)), lambda argv: None,
                     lambda s: None, lambda: next(clock), tmp_path / "proc")
    assert seen == ([(31, False)] if signalled else []) and held.closed


def test_a_process_that_started_after_the_list_was_read_is_not_recorded_as_the_listed_one(monkeypatch):
    table = stop._Table({31: (1, 10031, "bash")})
    table.at = 500
    monkeypatch.setattr(winproc, "created", lambda pid: 501)
    assert "created" not in stop._proc(31, table, Path("/proc"))
    monkeypatch.setattr(winproc, "created", lambda pid: 499)
    assert stop._proc(31, table, Path("/proc"))["created"] == 499


def test_nothing_is_picked_up_under_a_listed_process_whose_numbers_were_both_reused(tmp_path, monkeypatch):
    for pid, ppid, winpid in ((31, 1, 10031), (32, 31, 10032)):
        folder = tmp_path / str(pid)
        folder.mkdir()
        (folder / "ppid").write_text(str(ppid))
        (folder / "winpid").write_text(str(winpid))
    monkeypatch.setattr(stop, "real_proc", lambda root: True)
    monkeypatch.setattr(winproc, "created", lambda pid: 900)
    listed = {"msys_pid": 31, "winpid": 10031, "name": "bash", "created": 900}
    assert [p["msys_pid"] for p in stop.rescan([listed], None, False, tmp_path, 5)] == [32]
    assert stop.rescan([{**listed, "created": 500}], None, False, tmp_path, 5) == []


# ------------------------------------------------------------------ native agents under a frozen server


class _Watcher:
    """Only what `Watcher.end_server` uses."""
    end_server, _native_agents = watch.Watcher.end_server, watch.Watcher._native_agents
    _end_native_agents = watch.Watcher._end_native_agents

    def __init__(self, proc_root):
        self.proc_root, self.ended, self.slept = str(proc_root), [], 0

    def spawn(self, argv, timeout):
        assert argv[1:3] == ["//F", "//PID"]
        self.ended.append(int(argv[-1]))

    def sleep(self, seconds):
        self.slept += seconds

    def alive(self, pid):
        return False


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    """A server (msys 77) with a node pane. Under node, unseen by /proc: codex, a web server and,
    from an earlier owner of node's number, somebody's game that calls itself claude.exe."""
    for pid, ppid, winpid, name in ((77, 1, 9001, "tmux"), (80, 77, 9010, "node")):
        folder = tmp_path / "proc" / str(pid)
        folder.mkdir(parents=True)
        for key, value in (("ppid", ppid), ("winpid", winpid), ("exename", f"/usr/bin/{name}")):
            (folder / key).write_text(str(value))
    people = {9001: FakeHeld(9001, 100), 9010: FakeHeld(9010, 110), 9020: FakeHeld(9020, 120),
              9021: FakeHeld(9021, 121), 9022: FakeHeld(9022, 5)}
    table = {9001: (1, "tmux.exe"), 9010: (9001, "node.exe"), 9020: (9010, "codex.exe"),
             9021: (9010, "python.exe"), 9022: (9010, "claude.exe")}
    monkeypatch.setattr(stop, "real_proc", lambda root: True)
    monkeypatch.setattr(winproc, "hold", people.get)
    monkeypatch.setattr(winproc, "created", lambda pid: people[pid].created)
    real_below = winproc.below
    monkeypatch.setattr(winproc, "below", lambda roots, keep_out: real_below(
        roots, keep_out, table=lambda: table, opener=people.get))
    return _Watcher(tmp_path / "proc"), people


def test_a_codex_that_outlives_the_server_is_ended_and_nothing_else_is(frozen):
    watcher, people = frozen
    watcher.end_server({"msys_pid": 77, "winpid": 9001, "created": 100})
    assert watcher.ended == [9001, 9010, 9020] and watcher.slept >= watch.NATIVE_WAIT_SECONDS
    assert all(h.closed for h in people.values())


def test_a_codex_that_leaves_with_its_parent_is_not_touched(frozen):
    watcher, people = frozen
    people[9020].running = False
    watcher.end_server({"msys_pid": 77, "winpid": 9001, "created": 100})
    assert watcher.ended == [9001, 9010]


@pytest.mark.parametrize("server", [
    {"msys_pid": 77, "winpid": None, "created": None},      # its Windows number was never read
    {"msys_pid": 77, "winpid": 9001, "created": None},      # saved without its start time
    {"msys_pid": 77, "winpid": 9001, "created": 42},        # both numbers reused by a later tmux
], ids=["no number", "no start time", "another start time"])
def test_a_server_that_is_not_proven_is_left_with_everything_under_it(frozen, server):
    watcher, _people = frozen
    assert watcher.end_server(server) is False
    assert watcher.ended == []


@windows_only
def test_a_real_record_carries_the_start_time():
    table = stop.scan()
    mine = stop._proc(os.getpid(), table, Path("/proc"))
    assert mine["created"] == winproc.created(mine["winpid"])

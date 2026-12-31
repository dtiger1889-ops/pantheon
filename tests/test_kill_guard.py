"""The guard that keeps the tests from ending anything that is not theirs (tests/kill_guard.py).

The process list is made up and a recorder stands in for the real signal. Where the real hook is
tried, the event is announced to it (`sys.audit`) without the call behind it, so even a broken guard
would end nothing here.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pantheon import config
from tests import kill_guard

ME = os.getpid()
CHILD, GRANDCHILD, PANE, OLDER, STRANGER, SERVER, OTHER_SERVER = (ME + n for n in range(1, 8))
BASH = "/usr/bin/bash"


def _write(root: Path, pid: int, ppid: int, winpid: int, started: int, name: str = "bash") -> None:
    folder = root / str(pid)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "ppid").write_text(f"{ppid}\n", encoding="utf-8")
    (folder / "winpid").write_text(f"{winpid}\n", encoding="utf-8")
    (folder / "exename").write_text(f"/usr/bin/{name}\n", encoding="utf-8")
    fields = ["S", str(ppid)] + ["0"] * 17 + [str(started)]
    (folder / "stat").write_text(f"{pid} ({name}) {' '.join(fields)}\n", encoding="utf-8")


class Held:
    def __init__(self, pid):
        self.pid, self.closed = pid, False

    def close(self):
        self.closed = True


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """This run (started at 100), its child and grandchild, its own tmux server with a pane, a
    program open since before the run, and a stranger's program and server started after it."""
    proc, sent = tmp_path / "proc", []
    _write(proc, ME, 1, 9000, 100)
    _write(proc, CHILD, ME, 9001, 110)
    _write(proc, GRANDCHILD, CHILD, 9002, 120)
    _write(proc, SERVER, 1, 9006, 125, "tmux")
    _write(proc, PANE, SERVER, 9003, 130)
    _write(proc, OLDER, 1, 9004, 50)
    _write(proc, STRANGER, 1, 9005, 140)
    _write(proc, OTHER_SERVER, 1, 9007, 141, "tmux")
    monkeypatch.setattr(kill_guard, "PROC", proc)
    monkeypatch.setattr(kill_guard, "_claimed", {})
    monkeypatch.setattr(kill_guard, "_hold", Held)
    monkeypatch.setattr(kill_guard, "_created", {9000: 100, 9001: 110, 9002: 120, 9003: 130, 9004: 50,
                                                 9005: 140, 9006: 125, 9007: 141}.get)
    monkeypatch.setattr(kill_guard, "refused", [])      # refusals caused here on purpose
    monkeypatch.setattr(kill_guard, "_send", lambda pid, sig: sent.append((pid, sig)))
    return SimpleNamespace(proc=proc, sent=sent)


def _answers(monkeypatch, pid):
    """tmux answers `pid` on whatever socket it is asked."""
    monkeypatch.setattr(kill_guard.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, f"{pid}\n", ""))


def refuses(*args, **kwargs):
    with pytest.raises(kill_guard.ForeignKill):
        kill_guard.check_program(*args, **kwargs)


# ------------------------------------------------------------------ signals


def test_our_own_children_can_be_ended(lab):
    kill_guard.check_kill(CHILD, signal.SIGKILL)
    assert kill_guard.end_if_ours(GRANDCHILD) and lab.sent == [(GRANDCHILD, signal.SIGKILL)]


@pytest.mark.parametrize("pid", [OLDER, STRANGER, PANE, 0, -5],
                         ids=["older", "stranger", "unclaimed pane", "zero", "group"])
def test_what_is_not_ours_is_never_signalled(lab, pid):
    with pytest.raises(kill_guard.ForeignKill):
        kill_guard.check_kill(pid, signal.SIGKILL)
    assert kill_guard.end_if_ours(pid) is False
    assert lab.sent == [] and len(kill_guard.refused) == 1


def test_a_number_nobody_holds_gets_no_signal_and_asking_is_allowed(lab):
    """Somebody could get the number between the look and the signal."""
    with pytest.raises(ProcessLookupError):
        kill_guard.check_kill(ME + 77, signal.SIGKILL)
    kill_guard.check_kill(STRANGER, 0)


def test_one_that_exits_while_it_is_looked_at_is_gone_not_foreign(lab, monkeypatch):
    def leaves(pid):
        (lab.proc / str(pid) / "winpid").unlink()
        return False
    monkeypatch.setattr(kill_guard, "is_ours", leaves)
    with pytest.raises(ProcessLookupError):
        kill_guard.check_kill(GRANDCHILD, signal.SIGKILL)
    assert kill_guard.refused == []


def test_the_sweep_reads_the_slow_file_only_of_what_carries_the_mark(lab, tmp_path, monkeypatch):
    for pid, folder in ((PANE, tmp_path / "tmux"), (STRANGER, tmp_path / "other")):
        (lab.proc / str(pid) / "environ").write_text(f"TMUX_TMPDIR={folder}\0", encoding="utf-8")
    read, real = [], kill_guard._started
    monkeypatch.setattr(kill_guard, "_started", lambda pid: read.append(pid) or real(pid))
    assert kill_guard.claim_started_in(str(tmp_path / "tmux")) == [PANE]
    assert set(read) == {ME, PANE}


def test_a_process_is_held_open_before_it_is_signalled(lab, monkeypatch):
    kill_guard.check_kill(GRANDCHILD, signal.SIGKILL)
    assert not kill_guard._claimed[GRANDCHILD].held.closed
    monkeypatch.setattr(kill_guard, "_claimed", {})
    monkeypatch.setattr(kill_guard, "_hold", lambda winpid: None)      # it is gone already
    with pytest.raises(ProcessLookupError):
        kill_guard.check_kill(GRANDCHILD, signal.SIGKILL)
    kill_guard.check_kill(CHILD, signal.SIGKILL)       # not reaped by us yet: the number is still its own


# ------------------------------------------------------------------ claims


def test_a_pane_is_claimed_only_through_the_server_on_our_own_socket(lab, tmp_path, monkeypatch):
    pane = {"msys_pid": PANE, "winpid": 9003}
    assert not kill_guard.claim_under_server(SERVER, pane)          # nothing says whose server it is
    _answers(monkeypatch, SERVER)
    assert kill_guard.claim_own_server("tmux", str(tmp_path / "s")) == SERVER
    assert not kill_guard.claim_under_server(SERVER, {"msys_pid": STRANGER, "winpid": 9005})
    assert not kill_guard.claim_under_server(SERVER, {"msys_pid": PANE, "winpid": 1})
    assert kill_guard.claim_under_server(SERVER, pane)
    _write(lab.proc, PANE, 1, 9003, 130)                            # its server is gone
    kill_guard.check_kill(PANE, signal.SIGKILL)


def test_a_server_on_any_other_socket_is_never_claimed(lab, monkeypatch):
    _answers(monkeypatch, OTHER_SERVER)
    for socket in ("/tmp/tmux-1000/default", "/tmp/pytest-of-x/s", "relative/s"):
        with pytest.raises(kill_guard.ForeignKill):
            kill_guard.claim_own_server("tmux", socket)
    assert kill_guard._claimed == {}


@pytest.mark.parametrize("pid", [OLDER, STRANGER], ids=["older", "not a tmux"])
def test_an_answer_that_is_not_a_new_tmux_is_not_claimed(lab, tmp_path, monkeypatch, pid):
    _answers(monkeypatch, pid)
    assert kill_guard.claim_own_server("tmux", str(tmp_path / "s")) is None


def test_only_what_carries_the_tests_own_folder_is_claimed_by_it(lab, tmp_path):
    mine, other = str(tmp_path / "tmux"), "/tmp/pytest-of-x/pytest-1/tmux"
    # CHILD is under this worker, which is never asked
    for pid, folder in ((PANE, mine), (OLDER, mine), (CHILD, mine), (STRANGER, mine + "2"), (OTHER_SERVER, other)):
        (lab.proc / str(pid) / "environ").write_text(f"HOME=/x\0TMUX_TMPDIR={folder}\0A=1\0", encoding="utf-8")
    assert kill_guard.claim_started_in(mine) == [PANE]           # OLDER was running before this run
    assert kill_guard.end_if_ours(PANE) and lab.sent == [(PANE, signal.SIGKILL)]
    for folder in (other, "/tmp", ""):
        with pytest.raises(kill_guard.ForeignKill):
            kill_guard.claim_started_in(folder)


def test_a_server_that_was_replaced_while_it_was_being_claimed_is_not_claimed(lab, tmp_path, monkeypatch):
    answers = iter([SERVER, OTHER_SERVER])
    monkeypatch.setattr(kill_guard.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, f"{next(answers)}\n", ""))
    assert kill_guard.claim_own_server("tmux", str(tmp_path / "s")) is None and kill_guard._claimed == {}


def test_a_claim_holds_the_process_open_and_ends_with_its_number(lab):
    assert kill_guard.claim(GRANDCHILD) and not kill_guard.claim(STRANGER)
    assert not kill_guard._claimed[GRANDCHILD].held.closed
    _write(lab.proc, GRANDCHILD, 1, 9002, 120)          # its parent left: still the same process
    assert kill_guard.is_ours(GRANDCHILD)
    (lab.proc / str(GRANDCHILD) / "stat").unlink()       # on its way out: no start time to read
    assert kill_guard.is_ours(GRANDCHILD)
    _write(lab.proc, GRANDCHILD, 1, 9999, 150)          # the number now belongs to another
    with pytest.raises(kill_guard.ForeignKill):
        kill_guard.check_kill(GRANDCHILD, signal.SIGKILL)


def test_a_number_that_changes_hands_while_it_is_being_claimed_is_not_claimed(lab, monkeypatch):
    opened = []

    def hold(winpid):
        _write(lab.proc, CHILD, 1, 9100, 150)           # gone, and its number taken, right here
        opened.append(Held(winpid))
        return opened[-1]
    monkeypatch.setattr(kill_guard, "_hold", hold)
    assert not kill_guard.claim(CHILD) and opened[0].closed


# ------------------------------------------------------------------ programs


@pytest.mark.parametrize("argv", [
    ["taskkill", "//F", "//PID", "9005"],
    ["/usr/bin/kill", "-9", "9005"],
    [BASH, "-c", "kill -9 9005"],
    [BASH, "-c", "/x/bin/pantheon --stop"],
    [BASH, "/etc/profile"],
])
def test_a_program_that_could_end_something_does_not_start(lab, argv):
    refuses(argv[0], argv)


def test_the_program_counts_not_the_name_it_is_given(lab, tmp_path):
    refuses("/usr/bin/kill", ["true", "-9", "9005"])
    refuses("./profile", ["./profile"], cwd="/etc")                 # relative to the child's folder
    mine = tmp_path / "tool"
    mine.write_text("x", encoding="utf-8")
    kill_guard.check_program("./tool", ["./tool"], cwd=tmp_path)


def test_only_this_runs_own_temp_folder_counts_not_all_of_tmp(lab, tmp_path, monkeypatch):
    tool = tmp_path / "tool"
    tool.write_text("x", encoding="utf-8")
    kill_guard.check_program(str(tool), [str(tool)])
    monkeypatch.setattr(kill_guard, "_own_folder", tmp_path / "another-run")
    refuses(str(tool), [str(tool)])


def test_a_shell_may_not_get_the_deed_from_a_script_or_a_variable(lab, tmp_path):
    script = tmp_path / "s.sh"
    script.write_text("#!/usr/bin/env bash\nkill -9 $1\n", encoding="utf-8")
    refuses(BASH, [BASH, str(script), "9005"])
    refuses(str(script), [str(script), "9005"])
    refuses(BASH, [BASH, "-c", 'eval "$DO"'], env={**os.environ, "DO": "kill -9 9005"})
    script.write_text("#!/usr/bin/env bash\nkill -0 $1\n", encoding="utf-8")
    kill_guard.check_program(BASH, [BASH, str(script), "9005"])
    wrapper = tmp_path / "w.sh"
    wrapper.write_text(f"#!/bin/sh\nexec '{script}' 9005\n", encoding="utf-8")
    kill_guard.check_program(BASH, [BASH, str(wrapper)])
    script.write_text("#!/usr/bin/env bash\nkill -9 $1\n", encoding="utf-8")
    refuses(BASH, [BASH, str(wrapper)])
    refuses(BASH, [BASH, "-c", f"{wrapper} now"])


def test_python_without_the_guard_may_not_run_a_file_that_ends_things(lab, tmp_path):
    script = tmp_path / "p.py"
    script.write_text("import os; os.kill(9005, 9)\n", encoding="utf-8")
    env = kill_guard.child_env({})
    kill_guard.check_program(sys.executable, [sys.executable, str(script)], env=env)
    refuses(sys.executable, [sys.executable, "-I", str(script)], env=env)


def test_python_without_the_guard_may_not_end_anything(lab):
    code = "import os; os.kill(9005, 9)"
    env = kill_guard.child_env({})
    kill_guard.check_program(sys.executable, [sys.executable, "-c", code], env=env)
    refuses(sys.executable, [sys.executable, "-c", code], env={})
    refuses(sys.executable, [sys.executable, "-I", "-c", code], env=env)


def test_taskkill_is_allowed_for_one_claimed_process_and_never_for_its_tree(lab):
    refuses("taskkill", ["taskkill", "//F", "//PID", "9001"])       # ours, but not held open
    assert kill_guard.claim(CHILD)
    kill_guard.check_program("taskkill", ["taskkill", "//F", "//PID", "9001"])
    refuses("taskkill", ["taskkill", "//F", "//T", "//PID", "9001"])


def test_only_a_test_marked_real_tmux_may_start_tmux(lab, tmp_path):
    env = {"TMUX_TMPDIR": str(tmp_path), "PANTHEON_SESSION": "pantheon-test"}
    refuses("/usr/bin/tmux", ["tmux", "-S", str(tmp_path / "s"), "list-panes"], env=env)
    refuses("/x/bin/pantheon", ["pantheon", "--no-attach"], env=env)
    kill_guard.check_program("/usr/bin/tmux", ["tmux", "-V"], env=env)      # only asks for the version


def test_tmux_and_the_launcher_need_a_server_in_our_own_folder(lab, tmp_path, monkeypatch):
    monkeypatch.setattr(kill_guard, "real_tmux_allowed", True)
    tmux, live = "/usr/bin/tmux", "/tmp/tmux-1000/default"
    own = {"TMUX_TMPDIR": str(tmp_path), "PANTHEON_SESSION": "pantheon-test"}
    kill_guard.check_program(tmux, [tmux, "-S", str(tmp_path / "s"), "kill-server"], env={})
    kill_guard.check_program(tmux, [tmux, "kill-server"], env=own)
    refuses(tmux, [tmux, "-S", live, "kill-server"], env=own)
    for env in ({}, {"TMUX_TMPDIR": "/tmp"}, {**own, "TMUX": f"{live},1,0"}):
        refuses(tmux, [tmux, "kill-server"], env=env)
    launcher = "/x/bin/pantheon"
    kill_guard.check_program(launcher, [launcher, "--stop"], env=own)
    gone = {**own, "TMUX_TMPDIR": str(tmp_path / "gone")}            # tmux would fall back to /tmp
    refuses(tmux, [tmux, "kill-server"], env=gone)
    for env in ({}, gone,{**own, "TMUX_TMPDIR": "/tmp"}, {**own, "PANTHEON_SESSION": "pantheon"},
                {**own, "TMUX": f"{live},1,0"}):
        refuses(launcher, [launcher, "--stop"], env=env)


# ------------------------------------------------------------------ it is really in place


@pytest.mark.parametrize("event", [
    ("os.kill", STRANGER, 9), ("os.killpg", STRANGER, 9), ("os.system", "true"),
    ("os.exec", "/usr/bin/kill", ["kill"], None), ("os.posix_spawn", "/usr/bin/kill", ["kill"], {}),
    ("subprocess.Popen", "/usr/bin/kill", ["true"], None, None), ("ctypes.dlsym", None, "TerminateProcess"),
], ids=lambda e: e[0])
def test_every_way_python_ends_or_starts_something_is_checked(lab, event):
    with pytest.raises(kill_guard.ForeignKill):
        sys.audit(*event)


def test_what_really_starts_is_what_is_checked(monkeypatch):
    """`shell=True` with one string, and `executable=` under another name. Harmless if it did run."""
    monkeypatch.setattr(kill_guard, "refused", [])
    with pytest.raises(kill_guard.ForeignKill):
        subprocess.run("false && kill -9 0", shell=True)
    with pytest.raises(kill_guard.ForeignKill):
        subprocess.run(["true", "--version"], executable="/usr/bin/kill")


@pytest.mark.parametrize("env", [None, {"PATH": "/usr/bin"}], ids=["inherited", "built from nothing"])
def test_a_python_program_a_test_starts_is_guarded_too(env):
    code = ("import sys\ntry: sys.audit('os.killpg', 1, 9)\n"
            "except AssertionError as e: print(type(e).__name__)")
    cp = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert cp.stdout.strip() == "ForeignKill", cp.stderr


def test_a_test_never_sees_the_real_home_folder():
    assert not (Path.home() / ".claude").exists() and not (Path.home() / ".codex").exists()


def test_no_config_a_test_builds_names_a_real_provider_folder():
    """`Config()` and the checkout's own pantheon.toml both named the user's real folders."""
    for cfg in (config.Config(), config.load()):
        for folder in (cfg.claude_home, cfg.codex_home):
            assert not Path(folder).exists(), folder

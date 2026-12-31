"""The launcher-test cleanup never ends a program that is not one of its own pane processes.

`#{pane_pid}` is an MSYS2 pid and taskkill takes a Windows pid; the two number ranges overlap, so
a pane pid handed to taskkill can end any Windows program that holds the number. The cleanup
signals MSYS2 pids instead. Everything here runs against a fake `/proc` folder, a fake tmux and a
recorded signal: no real process is ended.
"""
from __future__ import annotations

import signal
import subprocess
import tomllib
from pathlib import Path

import pytest

from tests import tmux_harness
from tests.test_orphan_live import terminate_server
from tests.tmux_harness import Launcher, end_survivors, pane_processes, with_setting


def _proc(root: Path, table: dict) -> Path:
    """A fake /proc: {msys pid: (parent msys pid, windows pid)}."""
    for msys, (ppid, winpid) in table.items():
        folder = root / str(msys)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "ppid").write_text(f"{ppid}\n", encoding="utf-8")
        (folder / "winpid").write_text(f"{winpid}\n", encoding="utf-8")
        (folder / "exename").write_text("/usr/bin/bash\n", encoding="utf-8")
    return root


def _pairs(recorded) -> list[tuple[int, int]]:
    return [(p["msys_pid"], p["winpid"]) for p in recorded]


def test_a_pane_is_recorded_with_its_children_and_nothing_else(tmp_path):
    proc = _proc(tmp_path / "proc", {400: (1, 9400), 401: (400, 9401), 402: (401, 9402),
                                     500: (1, 9500)})
    assert _pairs(pane_processes(["400 1"], proc)) == [(400, 9400), (401, 9401), (402, 9402)]


def test_a_pane_number_that_is_not_the_servers_child_is_dropped(tmp_path):
    """The pane left and its number went to a program the server never started."""
    proc = _proc(tmp_path / "proc", {10: (1, 9010), 400: (77, 9400), 500: (10, 9500)})
    assert _pairs(pane_processes(["400 10", "500 10"], proc)) == [(500, 9500)]


def test_a_pid_that_cannot_be_translated_is_dropped(tmp_path):
    proc = _proc(tmp_path / "proc", {400: (1, 9400), 500: (1, 0)})
    (proc / "600").mkdir()                                  # no winpid file
    assert _pairs(pane_processes(["26552 1", "500 1", "600 1", "", "x 1", "400", "400 1"], proc)) == [(400, 9400)]


def test_only_a_survivor_that_is_still_the_same_process_is_ended(tmp_path):
    proc = _proc(tmp_path / "proc", {100: (1, 1100), 200: (1, 2200), 300: (1, 3300)})
    recorded = pane_processes(["100 1", "200 1", "300 1"], proc)
    (proc / "100" / "winpid").unlink()                      # gone after kill-server
    _proc(proc, {200: (1, 9999)})                           # the number now belongs to another
    sent = []
    assert end_survivors(recorded, proc, kill=lambda pid, sig: sent.append((pid, sig))) == [300]
    assert sent == [(300, signal.SIGKILL)]


def test_the_orphan_test_ends_its_server_only_while_the_number_is_still_the_servers(tmp_path):
    proc = _proc(tmp_path / "proc", {100: (1, 1100)})
    server, ran = {"msys_pid": 100, "winpid": 1100}, []
    run = lambda argv, **_kw: ran.append(argv)
    _proc(proc, {100: (1, 9999)})                           # reused by another process
    assert terminate_server(server, proc, run) is False
    (proc / "100" / "winpid").unlink()                      # gone
    assert terminate_server(server, proc, run) is False
    assert ran == []
    _proc(proc, {100: (1, 1100)})
    assert terminate_server(server, proc, run) is True
    assert ran == [["taskkill", "//F", "//PID", "1100"]]


@pytest.mark.parametrize("text", [
    "", "[keys]\nother = 1\n", '[keys]  # note\nback_to_deck = "F12"\n[health]\nback_to_deck = "no"\n',
    '[health]\nenabled = true\n\n[keys]\nother = 1\nback_to_deck = "F12"'],
    ids=["empty", "table", "table and key", "last table"])
def test_a_changed_setting_leaves_a_config_that_parses(text):
    """The launcher tests give each deck such a copy and never write the checkout's own file."""
    before = tomllib.loads(text)
    after = tomllib.loads(with_setting(text, "keys", "back_to_deck", '"F9"'))
    before.setdefault("keys", {})["back_to_deck"] = "F9"
    assert after == before


def test_a_survivor_that_exits_first_is_no_error(tmp_path):
    proc = _proc(tmp_path / "proc", {100: (1, 1100)})

    def gone(_pid, _sig):
        raise ProcessLookupError
    assert end_survivors(pane_processes(["100 1"], proc), proc, kill=gone) == []


def test_the_whole_cleanup_runs_nothing_but_tmux(tmp_path, monkeypatch):
    """`Launcher.kill` with pane 26552 while a Windows program holds Windows pid 26552: the only
    program it starts is tmux on its own sockets, and the only signal goes to its own pane."""
    proc = _proc(tmp_path / "proc", {26552: (1, 41000)})
    calls, sent = [], []

    def fake_run(argv, **_kw):
        calls.append([str(a) for a in argv])
        ours = "list-panes" in argv and lab.socket in argv
        return subprocess.CompletedProcess(argv, 0, stdout="26552 1\n" if ours else "", stderr="")

    lab = Launcher(tmp_path / "lab")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(tmux_harness.kill_guard, "claim_under_server", lambda server, p: p["msys_pid"] == 26552)
    monkeypatch.setattr(tmux_harness.pane_processes, "__defaults__", (proc,))
    monkeypatch.setattr(tmux_harness.end_survivors, "__defaults__",
                        (proc, lambda pid, sig: sent.append((pid, sig))))
    lab.kill()
    assert calls and all(argv[:2] == [tmux_harness.TMUX, "-S"] and argv[2] in
                         (lab.socket, lab.outer_socket) for argv in calls)
    assert sent == [(26552, signal.SIGKILL)]

"""The launcher's own test lane: `bin/pantheon` driven against a throwaway tmux server.

Why: two launcher changes shipped from a Claude Desktop-app session, where tmux
cannot be exercised at all, and both broke the desk (a deck that took no arrow keys, then a blank
terminal). These tests run the real `bin/pantheon` -- on a private socket, against a throwaway
session named by `PANTHEON_SESSION` -- so the start and attach paths can never again ship unrun.

They skip themselves when tmux is not reachable, so the rest of the suite still passes from a
Desktop-app session; run them from a Claude session INSIDE the deck's tmux.

Isolation: `TMUX_TMPDIR` points at a fresh temp directory and `TMUX` is unset, so the launcher's
plain `tmux` reaches a server of its own -- the user's live deck is never touched. Every launcher
call writes its output to a file rather than a pipe: a pipe is inherited by the daemonised tmux
server, and `subprocess.run` would then wait for the server to die instead of returning.

Not libtmux's own `server` fixture: its `config_file` fixture writes a `~/.tmux.conf` carrying
`base-index 1`, which would renumber the deck's windows 0/1/2 to 1/2/3.
"""
from __future__ import annotations

import subprocess
import time

import pytest

from tests import kill_guard
from tests.tmux_harness import (  # noqa: F401  (fixtures are used by name)
    LAUNCHER, PANES_AND_SERVER, ROOT, SESSION, TMUX, Launcher, _tmux_exe, _tmux_reachable,
    end_survivors, launcher, pane_processes, started, wait_until, with_setting,
)

pytestmark = [
    pytest.mark.real_tmux,
    pytest.mark.skipif(not _tmux_reachable(), reason="no reachable tmux (Desktop-app session)"),
]


def test_no_attach_opens_deck_and_budget_and_no_queue(started):
    """QUEUE is off by default; PANTHEON_QUEUE=on brings it back."""
    rows = started.windows()
    assert [(index, name) for index, name, _ in rows][:2] == [(0, "DECK"), (1, "BUDGET")]
    assert "QUEUE" not in {name for _, name, _ in rows}


def test_the_throwaway_deck_writes_into_its_own_state_folder(started):
    """PANTHEON_STATE_DIR is honoured end to end, so a test run never lands in the live deck's
    log or events file."""
    wait_until(lambda: any(started.state_dir.iterdir()), "nothing was written to the test state dir")
    assert (started.state_dir / "agents").exists()


def test_the_server_it_starts_by_default_runs_without_its_log(started):
    """tmux -v logs every drawn character on its only thread and lagged every window,
    so a default start leaves it off."""
    folder = started.state_dir / "health" / SESSION / "tmux-log"
    assert not list(folder.glob("tmux-server-*.log")), "the server logged by default"
    assert not list(ROOT.glob("tmux-server-*.log")), "a server log landed in the checkout"


def test_the_server_it_starts_leaves_an_exit_record_when_it_ends(started):
    """The exit record: the launcher starts the server as tmux -D under a parent
    that appends the exit code and time to server-exits.jsonl."""
    import json
    records = started.state_dir / "health" / SESSION / "server-exits.jsonl"
    pid = started.tmux("display-message", "-p", "#{pid}").stdout.strip()
    started.tmux("kill-server")
    wait_until(lambda: records.exists() and pid in records.read_text(), "no exit record for the server")
    row = [json.loads(line) for line in records.read_text().splitlines() if line.strip()][-1]
    assert str(row["msys_pid"]) == pid and row["exit_code"] == 0 and row["signal"] is None


def _own_config(launcher, tmp_path, table: str, key: str, value: str) -> None:
    """Give this test's deck its own copy of the checkout's pantheon.toml with one setting changed;
    a second call changes one more. Never the file itself: other tests and anything else run from
    this checkout read it."""
    copy = tmp_path / "pantheon.toml"
    live = copy if copy.exists() else ROOT / "pantheon.toml"
    copy.write_text(with_setting(live.read_text(encoding="utf-8") if live.exists() else "",
                                 table, key, value), encoding="utf-8", newline="")
    launcher.env["PANTHEON_CONFIG"] = str(copy)


def _new_window_browser(launcher, out) -> str:
    """$BROWSER as a program in a brand-new window sees it."""
    launcher.tmux("new-window", "-d", "-t", f"{SESSION}:", f"printf '[%s]' \"$BROWSER\" > '{out}'")
    wait_until(lambda: out.exists() and out.read_text().endswith("]"), "the new window wrote nothing")
    return out.read_text()[1:-1]


def test_a_new_window_in_session_0_cannot_open_an_invisible_browser(launcher, tmp_path):
    """Session 0 has no screen, so links there go to a program that does nothing: on a server the
    launcher starts, and on one that was already running without the setting. On the desktop
    BROWSER stays as it was."""
    from pantheon.browser_lane import WinOps
    expected = ""
    if WinOps().session_id() == 0:
        expected = subprocess.run(["cygpath", "-m", "/usr/bin/true.exe"], capture_output=True,
                                  text=True, timeout=10).stdout.strip()
    launcher.env.pop("BROWSER", None)
    launcher.run("--no-attach")
    assert _new_window_browser(launcher, tmp_path / "started") == expected

    launcher.tmux("set-environment", "-gu", "BROWSER")
    assert _new_window_browser(launcher, tmp_path / "unset") == ""
    launcher.run("--no-attach")
    assert _new_window_browser(launcher, tmp_path / "running") == expected


def test_server_log_switched_on_keeps_its_own_log_in_the_health_folder(launcher, tmp_path):
    """The server-exit log, opt-in: with `[health] server_log = true` the launcher
    starts the server with tmux's -v from the session's health folder. The setting goes in a copy
    named by PANTHEON_CONFIG, so a killed run never leaves the live pantheon.toml logging."""
    _own_config(launcher, tmp_path, "health", "server_log", "true")
    launcher.run("--no-attach")
    folder = launcher.state_dir / "health" / SESSION / "tmux-log"
    wait_until(lambda: list(folder.glob("tmux-server-*.log")), "the server wrote no log of its own")
    assert not list(ROOT.glob("tmux-server-*.log")), "a server log landed in the checkout"


def test_a_test_deck_never_opens_voice_even_with_voice_switched_on(launcher, tmp_path):
    """bin/pantheon opens VOICE only with the Assistant on too; the lane's decks run with
    PANTHEON_ASSISTANT=off, so a test run can never take the live endpoint's port."""
    copy = tmp_path / "pantheon.toml"
    copy.write_text('[voice]\nenabled = true\nbind = "127.0.0.1"\nport = 0\n', encoding="utf-8")
    launcher.env["PANTHEON_CONFIG"] = str(copy)
    launcher.run("--no-attach")
    launcher.run("--restart")
    assert "VOICE" not in {name for _, name, _ in launcher.windows()}


def test_two_voice_windows_from_racing_launches_end_as_one(launcher):
    """Two launches at once can each open VOICE; the next launch keeps the oldest and closes the rest."""
    launcher.run("--no-attach")
    for _ in range(2):
        launcher.tmux("new-window", "-d", "-t", f"{SESSION}:", "-n", "VOICE", "sleep 600")
    first = launcher.tmux("list-windows", "-t", SESSION, "-F", "#{window_id} #{window_name}").stdout
    oldest = min((w for w in first.split("\n") if w.endswith(" VOICE")), key=lambda w: int(w[1:].split()[0]))
    launcher.run("--no-attach")
    left = launcher.tmux("list-windows", "-t", SESSION, "-F", "#{window_id} #{window_name}").stdout
    assert [w for w in left.split("\n") if w.endswith(" VOICE")] == [oldest]


def test_health_switched_off_starts_the_server_without_its_log(launcher, tmp_path):
    """With `[health] enabled = false` no watcher
    runs to cap tmux's -v log, so the launcher must not turn that log on."""
    _own_config(launcher, tmp_path, "health", "server_log", "true")      # asked for, and still off
    _own_config(launcher, tmp_path, "health", "enabled", "false")
    launcher.run("--no-attach")
    wait_until(lambda: len(launcher.windows()) >= 2, "the deck windows (DECK, BUDGET) never appeared")
    folder = launcher.state_dir / "health" / SESSION / "tmux-log"
    assert not list(folder.glob("tmux-server-*.log")), "the server logged with the watcher off"
    assert not list(ROOT.glob("tmux-server-*.log")), "a server log landed in the checkout"


def test_attaching_lands_on_the_deck_window(started):
    started.tmux("new-window", "-d", "-t", f"{SESSION}:3", "-n", "agent", "sleep 600")
    started.tmux("select-window", "-t", f"{SESSION}:3")
    started.attach_client()
    time.sleep(1.0)
    where = started.where_clients_are()
    assert list(where.values()) == [0], f"the client did not land on the deck: {where}"


def test_the_attached_client_sees_the_deck_drawn_and_it_takes_keys(started):
    """The 2026-09-03 breakage in one test: a deck that drew nothing, then took no arrow keys."""
    started.attach_client()
    tty, session, _ = started.clients()[0]
    wait_until(lambda: "PANTHEON" in started.capture(f"{session}:0"),
               "the deck never drew for the attached client")
    for key in ("Down", "Down", "Up", "Tab"):
        started.tmux("send-keys", "-t", f"{session}:0", key)
    time.sleep(1.0)
    assert "PANTHEON" in started.capture(f"{session}:0"), "the deck stopped drawing after arrow keys"
    assert not started.pane_dead(f"{session}:0"), "the deck pane died"
    assert tty  # the client is still there to see it


def test_a_second_client_does_not_move_the_first(started):
    started.tmux("new-window", "-d", "-t", f"{SESSION}:3", "-n", "agent", "sleep 600")
    started.attach_client()
    first_tty, first_session, _ = started.clients()[0]
    # The user is looking at his agent in window 3 when the phone attaches.
    started.tmux("switch-client", "-c", first_tty, "-t", f"{first_session}:3")
    wait_until(lambda: started.where_clients_are().get(first_tty) == 3,
               "the first client never reached window 3")
    started.attach_client()
    time.sleep(1.0)
    where = started.where_clients_are()
    assert where[first_tty] == 3, f"the second client dragged the first to window {where[first_tty]}"
    assert sorted(where.values()) == [0, 3], f"the new client did not land on the deck: {where}"


def test_the_back_to_deck_key_is_bound_root_table_no_prefix(started):
    """the configured back key (F12 default) is bound in tmux's ROOT key
    table (no prefix), straight to `select-window -t :=DECK` -- the same binding shape as F1/F2/F3,
    which is what makes it work from inside a stock agent window (a root-table binding is
    intercepted by tmux before the pane ever sees the keystroke).

    `send-keys` cannot exercise this end-to-end: it writes bytes straight into a pane's pty as
    if the program running there received them, bypassing tmux's own client-side key-table
    lookup entirely -- so it can prove a key an APP handles (`Down`/`Tab`, the other test in this
    file), never a root-table tmux binding. Whether F12 itself actually reaches tmux from a real
    terminal is the acceptance's live-walk half -- `spikes/phone_client.py` is the tool for that, not this throwaway-server lane.
    """
    cp = started.tmux("list-keys", "-T", "root")
    assert cp.returncode == 0
    lines = [ln for ln in cp.stdout.splitlines() if ln.strip()]
    assert any(ln.startswith("bind-key -T root F12") and "select-window -t :=DECK" in ln for ln in lines), \
        f"F12 was not bound root-table to the deck window: {lines}"
    # F1 keeps its own, independent binding to the same target.
    assert any(ln.startswith("bind-key -T root F1 ") and "select-window -t :=DECK" in ln for ln in lines)


def test_the_back_to_deck_key_follows_pantheon_toml(launcher, tmp_path):
    """A different `[keys] back_to_deck` value in pantheon.toml changes which key tmux binds --
    proves the launcher actually reads the config rather than hard-coding F12."""
    _own_config(launcher, tmp_path, "keys", "back_to_deck", '"F9"')
    launcher.run("--no-attach")
    wait_until(lambda: len(launcher.windows()) >= 2, "the deck windows (DECK, BUDGET) never appeared")
    cp = launcher.tmux("list-keys", "-T", "root")
    lines = [ln for ln in cp.stdout.splitlines() if ln.strip()]
    assert any(ln.startswith("bind-key -T root F9") and "select-window -t :=DECK" in ln for ln in lines), \
        f"F9 was not bound after [keys] back_to_deck = F9: {lines}"


def test_window_names_are_uppercase_role_labels_not_program_paths(started):
    """`tmux list-windows` shows DECK/BUDGET, never a program path."""
    names = {name for _index, name, _pane in started.windows()}
    assert {"DECK", "BUDGET"} <= names
    assert not any("python" in n.lower() or "\\" in n or "/" in n for n in names)


def _press_on_client(started, *keys: str) -> None:
    """Type into the attached client's own terminal (the outer server's pane), so the inner tmux
    reads the keys the way it reads a real keyboard -- root-table bindings included, which a
    `send-keys` on the inner server would bypass."""
    subprocess.run([TMUX, "-S", started.outer_socket, "send-keys", "-t", "clients:c1", *keys],
                   env=started.env, capture_output=True, timeout=30)


def _client_on_agent(started) -> str:
    started.tmux("new-window", "-d", "-t", f"{SESSION}:3", "-n", "agent", "sleep 600")
    started.attach_client()
    tty, session, _ = started.clients()[0]
    started.tmux("switch-client", "-c", tty, "-t", f"{session}:3")
    wait_until(lambda: started.where_clients_are().get(tty) == 3, "the client never reached window 3")
    return tty


def _outer_screen(started) -> str:
    cp = subprocess.run([TMUX, "-S", started.outer_socket, "capture-pane", "-p", "-t", "clients:c1"],
                        env=started.env, capture_output=True, text=True, timeout=30)
    return cp.stdout


def test_f8_closes_an_agent_window_after_y(started):
    """the user 2026-10-08: a kill-window key in the bottom bar beside F1-F3. F8, then y."""
    _client_on_agent(started)
    wait_until(lambda: "F8 close window" in _outer_screen(started),
               "the status line on an agent window never showed the F8 label")
    _press_on_client(started, "F8")
    wait_until(lambda: "close agent?" in _outer_screen(started), "F8 never asked y/n")
    _press_on_client(started, "y")
    wait_until(lambda: 3 not in {i for i, _, _ in started.windows()}, "y did not close the agent window")
    assert {"DECK", "BUDGET"} <= {name for _, name, _ in started.windows()}


def test_f8_then_n_keeps_the_agent_window(started):
    _client_on_agent(started)
    _press_on_client(started, "F8")
    wait_until(lambda: "close agent?" in _outer_screen(started), "F8 never asked y/n")
    _press_on_client(started, "n")
    time.sleep(1.0)
    assert 3 in {i for i, _, _ in started.windows()}, "n closed the agent window anyway"


def test_f8_on_the_deck_closes_nothing_and_shows_no_label(started):
    started.attach_client()
    tty, session, _ = started.clients()[0]
    wait_until(lambda: "PANTHEON" in started.capture(f"{session}:0"), "the deck never drew")
    assert "F8 close window" not in _outer_screen(started), "the deck window offered F8"
    before = {i for i, _, _ in started.windows()}
    _press_on_client(started, "F8")
    wait_until(lambda: "own q" in _outer_screen(started), "F8 on the deck never said why it did nothing")
    assert "(y/n)" not in _outer_screen(started), "F8 asked to close the deck"
    assert {i for i, _, _ in started.windows()} == before, "F8 closed a window on the deck"
    assert not started.pane_dead(f"{session}:0")


def test_the_deck_starts_the_tmux_feed_and_it_reads_agent_screens(started):
    """2026-10-08 lag fix: the deck's helper (pantheon/tmuxfeed.py) writes a fresh feed with every
    window and each agent window's screen, so the deck itself stops calling tmux each tick."""
    import json

    started.tmux("new-window", "-d", "-t", f"{SESSION}:3", "-n", "agent", "echo feed-probe-text; sleep 600")
    feed = started.state_dir / "tmux-feed.json"

    def fresh():
        try:
            data = json.loads(feed.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if time.time() - data.get("at", 0) > 8:
            return None
        names = {w["name"] for w in data["windows"]}
        texts = " ".join(c["text"] for c in data["captures"].values())
        return data if {"DECK", "agent"} <= names and "feed-probe-text" in texts else None

    data = wait_until(fresh, "the deck never wrote a fresh tmux feed with the agent's screen", timeout=90)
    pid = int((started.state_dir / "tmux-feed.pid").read_text().strip())
    assert pid == data["pid"]
    assert not any(c["text"] and "PANTHEON" in c["text"] for c in data["captures"].values()), \
        "the deck's own window was read into the feed"


def test_restart_keeps_agent_windows_and_respawns_the_deck(started):
    started.tmux("new-window", "-d", "-t", f"{SESSION}:3", "-n", "agent", "sleep 600")
    before = {index: pane for index, _, pane in started.windows()}
    started.run("--restart")
    wait_until(lambda: len(started.windows()) >= 3, "windows disappeared over --restart")
    after = {index: (name, pane) for index, name, pane in started.windows()}
    assert 3 in after and after[3][1] == before[3], "the agent window did not survive --restart"
    assert "QUEUE" not in {name for name, _ in after.values()}, "--restart brought QUEUE back"
    for index, name in ((0, "DECK"), (1, "BUDGET")):
        assert after[index][0] == name
        assert after[index][1] != before[index], f"window {index} was not respawned"


def test_restart_all_removes_everything_then_starts_fresh(started):
    started.tmux("new-window", "-d", "-t", f"{SESSION}:3", "-n", "agent", "sleep 600")
    before = {index: pid for index, _, pid in started.windows()}
    started.run("--restart", "--all")
    # the restart now finishes in a detached process, so the old windows are still there
    # for a moment after the launcher returns -- wait for the fresh set, not just any three.
    wait_until(lambda: (lambda w: len(w) >= 2 and 3 not in {i for i, _, _ in w}
                        and all(x[2] != before.get(x[0]) for x in w))(started.windows()),
               "the deck never came back after --restart --all")
    after = {index: (name, pid) for index, name, pid in started.windows()}
    assert 3 not in after, "the agent window survived --restart --all"
    assert [(index, name) for index, (name, _) in sorted(after.items())] == [
        (0, "DECK"), (1, "BUDGET"),
    ]
    for index in (0, 1):
        assert after[index][1] != before[index], f"window {index} was not started fresh"


def _deck_names(launcher) -> set:
    wait_until(lambda: {"DECK", "BUDGET"} <= {n for _, n, _ in launcher.windows()},
               "the deck and budget windows never appeared")
    return {name for _, name, _ in launcher.windows()}


def test_a_fresh_start_opens_queue_only_when_the_budget_switch_says_so(launcher):
    """The QUEUE window is off by default; the budget window's `w` switch
    (<state>/hud_switches.json, pantheon/hud/switches.py) is what brings it back."""
    launcher.env.pop("PANTHEON_QUEUE", None)
    switch = launcher.state_dir / "hud_switches.json"
    switch.write_text('{"ccusage": false, "queue": true}\n', encoding="utf-8")
    launcher.run("--no-attach")
    assert "QUEUE" in _deck_names(launcher), "the switch was on but no QUEUE window opened"


def test_a_fresh_start_leaves_queue_closed_with_the_switch_off(launcher):
    launcher.env.pop("PANTHEON_QUEUE", None)
    switch = launcher.state_dir / "hud_switches.json"
    switch.write_text('{"ccusage": false, "queue": false}\n', encoding="utf-8")
    launcher.run("--no-attach")
    names = _deck_names(launcher)
    time.sleep(1.0)   # the launcher has returned; nothing opens QUEUE later either
    assert "QUEUE" not in names | {n for _, n, _ in launcher.windows()}


def test_restart_reopens_queue_when_the_switch_was_turned_on(launcher):
    launcher.env.pop("PANTHEON_QUEUE", None)
    launcher.run("--no-attach")
    assert "QUEUE" not in _deck_names(launcher)
    (launcher.state_dir / "hud_switches.json").write_text('{"queue": true}\n', encoding="utf-8")
    launcher.run("--restart")
    assert "QUEUE" in _deck_names(launcher), "--restart ignored the queue switch"


# ---- `--stop` (specs/S-stop.md step 4): every stop here runs on the throwaway server only


def _stop_result(launcher) -> dict:
    import json
    try:
        return json.loads((launcher.state_dir / "stop_result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _alive_pids(pids) -> set:
    from pathlib import Path as _P
    return {p for p in pids if _P(f"/proc/{p}").exists()}


def _pantheon_tree(launcher) -> tuple[int, set]:
    """(server pid, every pid under the throwaway session's panes and under the server)."""
    from pantheon import stop as stop_mod
    server = int(launcher.tmux("display-message", "-p", "#{pid}").stdout.strip())
    panes = [int(p) for p in launcher.tmux("list-panes", "-s", "-t", f"={SESSION}", "-F",
                                           "#{pane_pid}").stdout.split()]
    table = stop_mod.scan()
    kids = stop_mod._children(table)
    tree = stop_mod._descendants(panes + kids.get(server, []), kids, set(), set())
    return server, tree


def _watcher_pid(launcher) -> int:
    path = launcher.state_dir / "health" / SESSION / "watch.pid"

    def alive():
        try:
            pid = int(path.read_text().strip())
        except (OSError, ValueError):
            return None
        return pid if _alive_pids([pid]) else None
    return wait_until(alive, "the throwaway watcher never started", timeout=90)


def _check_everything_ended(launcher, server, tree, watcher) -> None:
    gone = lambda: not _alive_pids({server, watcher, *tree})   # noqa: E731
    wait_until(gone, f"still alive after --stop: {_alive_pids({server, watcher, *tree})}", timeout=150)
    result = wait_until(lambda: _stop_result(launcher).get("finished_at") and _stop_result(launcher),
                        "no stop_result.json", timeout=60)
    assert result["server"] == "ended", result
    assert result["left"] == [], result
    assert result["watcher"] == "ended", result
    assert launcher.tmux("list-sessions").returncode != 0, "the throwaway server still answers"


def test_stop_ends_the_session_the_server_and_every_pane_process(started):
    watcher = _watcher_pid(started)
    started.tmux("new-window", "-d", "-t", f"{SESSION}:", "-n", "agent", "sleep 600")
    wait_until(lambda: "agent" in {n for _, n, _ in started.windows()}, "the agent window never opened")
    server, tree = _pantheon_tree(started)
    cp = started.run("--stop")
    assert cp.returncode == 0, cp.stdout
    _check_everything_ended(started, server, tree, watcher)


def test_stop_keeps_the_server_when_another_session_shares_it(started):
    _new_session(started, "other")
    _new_session(started, "pantheon-test-x")           # named like Pantheon's, not in its group
    cp = started.run("--stop")
    assert cp.returncode == 0, cp.stdout
    result = wait_until(lambda: _stop_result(started).get("finished_at") and _stop_result(started),
                        "no stop_result.json", timeout=150)
    sessions = started.sessions()
    assert "other" in sessions and "pantheon-test-x" in sessions
    assert SESSION not in sessions
    assert result["server"] == "kept", result


def test_a_real_server_is_ended_only_when_it_has_no_session_left(started):
    """`end_empty_server` decides inside tmux: only a real one can say its format means that."""
    from pathlib import Path

    from pantheon import config as config_mod
    from pantheon import stop as stop_mod

    cfg = config_mod.Config(state_dir=str(started.state_dir), tmux_session=SESSION)
    pid = int(started.tmux("display-message", "-p", "#{pid}").stdout)
    server = stop_mod._proc(pid, stop_mod.scan(), Path("/proc"))

    def end(record):
        return stop_mod.end_empty_server(
            cfg, record, lambda *a, tmux=None: started.tmux(*a),
            lambda argv: pytest.fail("no forced end was needed"), time.sleep, time.monotonic, Path("/proc"))
    assert end(server) == "kept"
    started.tmux("set-option", "-g", "exit-empty", "off")
    for name in started.sessions():
        started.tmux("kill-session", "-t", f"={name}")
    assert end({**server, "msys_pid": pid + 1}) == "kept"       # another server's number
    assert end(server) == "ended"


def test_stop_reads_when_the_real_session_was_made(started):
    """The reopen-after-stop guard needs the session's creation time from a real tmux: a fake
    hid that `display-message -t =name` answers blank."""
    from pantheon import config as config_mod
    from pantheon import stop as stop_mod

    cfg = config_mod.Config(state_dir=str(started.state_dir), tmux_session=SESSION)
    created = stop_mod.session_created(cfg, run=lambda *a, **k: started.tmux(*a))
    assert created is not None and abs(time.time() - created) < 600


def test_stop_dry_run_ends_nothing(started):
    before = (started.sessions(), started.windows())
    cp = started.run("--stop", "--dry-run")
    assert cp.returncode == 0, cp.stdout
    assert "sessions it would end: " + SESSION in cp.stdout
    assert (started.sessions(), started.windows()) == before
    assert not (started.state_dir / "stop_result.json").exists()


def test_stop_from_inside_the_deck_survives_the_server(started, monkeypatch):
    """The `R` route: the exact line `restart.hand_stop` gives tmux, run by the server itself."""
    from pantheon import config as config_mod
    from pantheon import restart as restart_mod
    monkeypatch.setenv("PANTHEON_STATE_DIR", str(started.state_dir))
    cfg = config_mod.Config(state_dir=str(started.state_dir), tmux_session=SESSION)
    watcher = _watcher_pid(started)
    started.tmux("new-window", "-d", "-t", f"{SESSION}:", "-n", "agent", "sleep 600")
    wait_until(lambda: "agent" in {n for _, n, _ in started.windows()}, "the agent window never opened")
    server, tree = _pantheon_tree(started)
    line = restart_mod.launcher_line(cfg, root=ROOT, stop=True)
    assert " --stop --ready --no-attach " in line
    assert started.tmux("run-shell", "-b", line).returncode == 0
    _check_everything_ended(started, server, tree, watcher)


PTY_ATTACH = ROOT / "bin" / "pty-attach"


def _pty_attach_in_outer_pane(launcher, *tmux_args: str, shell: str = "") -> None:
    """Run `bin/pty-attach <tmux_args>` as a client of the throwaway server, in its own pane on
    the outer server (the pane gives it a terminal, as attach_client does for bin/pantheon).
    `shell` sets $SHELL for it."""
    quoted = " ".join("'" + a.replace("'", "'\\''") + "'" for a in tmux_args)
    shell_export = f'export SHELL="{shell}"; ' if shell else ""
    command = (f'unset TMUX; export TMUX_TMPDIR="{launcher.tmpdir}"; {shell_export}'
               f'exec "{PTY_ATTACH}" {quoted}')
    subprocess.run([TMUX, "-S", launcher.outer_socket, "new-session", "-d", "-x", "120", "-y",
                    "30", "-s", "pa", command], env=launcher.env, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)


def _new_session(launcher, name: str) -> None:
    """A plain throwaway session, started the way bin/pantheon starts its server (plain `tmux`
    with TMUX_TMPDIR): `-S` with the socket path fails on a fresh test, since tmux makes the
    socket's folder only when it picks the path itself."""
    with open(launcher.logs / "new-session.log", "w", encoding="utf-8") as fh:
        subprocess.run([TMUX, "new-session", "-d", "-s", name, "sleep 600"], env=launcher.env,
                       stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, timeout=30)
    wait_until(lambda: name in launcher.tmux("list-sessions", "-F", "#{session_name}").stdout,
               f"the throwaway session {name!r} never started")


def test_pty_attach_keeps_a_session_name_with_a_space_whole(launcher):
    """`$*` rebuilt the arguments as shell source, so `-t 'a b'`
    reached tmux as `-t a b` and the attach failed."""
    _new_session(launcher, "spaced name")
    _pty_attach_in_outer_pane(launcher, "attach", "-t", "spaced name")
    wait_until(lambda: [c for c in launcher.clients() if c[1] == "spaced name"],
               "pty-attach never attached to the session named with a space")
    tty = launcher.clients()[0][0]
    assert tty.startswith("/dev/pty"), f"the client is not on a pty: {tty}"


def test_pty_attach_does_not_depend_on_the_callers_shell(launcher):
    """`script` runs its command with $SHELL, and the quoting
    and watcher are bash; a caller with another $SHELL must still attach."""
    _new_session(launcher, "any shell")
    _pty_attach_in_outer_pane(launcher, "attach", "-t", "any shell", shell="/usr/bin/false")
    wait_until(lambda: [c for c in launcher.clients() if c[1] == "any shell"],
               "pty-attach did not attach when $SHELL was not bash")


def test_pty_attach_hangs_up_its_client_when_script_dies(launcher):
    """A closed window kills `script` but left the client attached to the dead pty (measured
    2026-10-29 over ssh); the watcher must send that client away."""
    _new_session(launcher, "ghost")
    _pty_attach_in_outer_pane(launcher, "attach", "-t", "ghost")
    wait_until(lambda: launcher.clients(), "pty-attach never attached")
    line = subprocess.run([TMUX, "-S", launcher.outer_socket, "display-message", "-p",
                           "-t", "pa", PANES_AND_SERVER], env=launcher.env, text=True,
                          capture_output=True, timeout=30).stdout.strip()
    script_pid = int(line.split()[0])
    script = [p for p in pane_processes([line]) if p["msys_pid"] == script_pid]
    server = kill_guard.claim_own_server(TMUX, launcher.outer_socket, launcher.env)
    assert script and kill_guard.claim_under_server(server, script[0]), f"not our pane: {line!r}"
    assert end_survivors(script) == [script_pid], f"the pane's script was not found: {line!r}"
    wait_until(lambda: not launcher.clients(), "the client outlived its script (ghost)")
    assert launcher.tmux("has-session", "-t", "ghost").returncode == 0, "the server went down"

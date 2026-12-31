"""The freeze watcher against a real frozen tmux server: a throwaway one, on its own socket.

Every other test of the forced end uses made-up processes. Here a real server is stopped with
SIGSTOP, and the watcher the launcher started has to end that server, and only that one, and bring
the deck back. No agent runs in it, so nothing is resumed and no Claude is started. Alerts go to the
deck only: no toast, no phone.

Runs only inside the deck's tmux, like tests/test_launcher_tmux.py.
"""
from __future__ import annotations

import os
import signal
from pathlib import Path

import pytest

from tests import kill_guard
from tests.tmux_harness import (  # noqa: F401  (`launcher` is a fixture)
    ROOT, SESSION, TMUX, _tmux_reachable, launcher, wait_until, with_setting,
)

pytestmark = [
    pytest.mark.real_tmux,
    pytest.mark.skipif(not _tmux_reachable(), reason="no reachable tmux (Desktop-app session)"),
]

QUICK = {"probe_seconds": "2", "freeze_after_misses": "2", "capture_seconds": "10",
         "auto_restart": "true", "planned_restart": "false", "alerts": '["deck"]'}


def _server(lab):
    cp = lab.tmux("display-message", "-p", "#{pid}")
    return int(cp.stdout.strip()) if cp.returncode == 0 and cp.stdout.strip().isdigit() else None


def test_a_frozen_server_is_ended_and_the_deck_comes_back(launcher, tmp_path):
    text = (ROOT / "pantheon.toml").read_text(encoding="utf-8")
    for key, value in QUICK.items():
        text = with_setting(text, "health", key, value)
    config = tmp_path / "pantheon.toml"
    config.write_text(text, encoding="utf-8", newline="")
    launcher.env["PANTHEON_CONFIG"] = str(config)
    launcher.isolate_home()
    del launcher.env["PANTHEON_AUTO_RESTART"]              # the one test that wants the forced end
    launcher.run("--no-attach")
    health = launcher.state_dir / "health" / SESSION
    wait_until(lambda: (health / "server.json").exists(), "the watcher never saw the server", timeout=90)

    frozen = kill_guard.claim_own_server(TMUX, launcher.socket, launcher.env)
    assert frozen, "the throwaway server did not answer"
    os.kill(frozen, signal.SIGSTOP)
    try:
        wait_until(lambda: not Path(f"/proc/{frozen}").exists(),
                   "the watcher never ended the frozen server", timeout=150)
    finally:
        if Path(f"/proc/{frozen}").exists():               # or the cleanup would wait on it
            kill_guard.end_if_ours(frozen)
    wait_until(lambda: len(launcher.windows()) >= 2, "the deck did not come back", timeout=120)
    assert _server(launcher) not in (None, frozen)
    assert len(list(health.glob("freeze-*"))) == 1

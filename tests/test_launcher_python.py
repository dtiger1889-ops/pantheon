"""The launcher test lane runs from any checkout, worktrees included.

A worktree has no `.venv`, so `bin/pantheon` reads `PANTHEON_PYTHON` first and the harness
(tests/tmux_harness.py) points it at the Python running the tests. The harness also turns the real
ccusage off for every throwaway deck, and fails a wait at once when the deck has crashed instead of
waiting out its timeout.
"""
from __future__ import annotations

import sys
import time

import pytest

from tests import tmux_harness
from tests.tmux_harness import LAUNCHER, Launcher, _tmux_reachable, wait_until


def test_bin_pantheon_reads_pantheon_python_before_its_venv():
    lines = LAUNCHER.read_text(encoding="utf-8").splitlines()
    assert 'PY="${PANTHEON_PYTHON:-$ROOT/.venv/bin/python}"' in lines


def test_a_checkout_without_a_venv_gets_pantheon_python(tmp_path, monkeypatch):
    monkeypatch.setattr(tmux_harness, "ROOT", tmp_path / "checkout")
    lab = Launcher(tmp_path / "lab")
    try:
        assert lab.env["PANTHEON_PYTHON"] == sys.executable
    finally:
        tmux_harness._LIVE.remove(lab)


def test_a_checkout_with_a_venv_keeps_its_own(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    monkeypatch.setattr(tmux_harness, "ROOT", root)
    monkeypatch.delenv("PANTHEON_PYTHON", raising=False)
    lab = Launcher(tmp_path / "lab")
    try:
        assert "PANTHEON_PYTHON" not in lab.env
    finally:
        tmux_harness._LIVE.remove(lab)


def test_every_throwaway_deck_has_ccusage_off(tmp_path):
    lab = Launcher(tmp_path / "lab")
    try:
        assert lab.env["PANTHEON_CCUSAGE"] == "off"
        assert lab.env["PANTHEON_AUTO_RESTART"] == "off"
        assert lab.env["PANTHEON_CLAUDE_HOME"].startswith(str(tmp_path))
    finally:
        tmux_harness._LIVE.remove(lab)


def test_a_throwaway_deck_takes_its_size_from_its_window(tmp_path, monkeypatch):
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setenv("LINES", "24")
    lab = Launcher(tmp_path / "lab")
    try:
        assert not {"COLUMNS", "LINES"} & set(lab.env)
    finally:
        tmux_harness._LIVE.remove(lab)


@pytest.mark.real_tmux
@pytest.mark.skipif(not _tmux_reachable(), reason="no reachable tmux (Desktop-app session)")
def test_a_deck_that_cannot_start_fails_fast_with_its_screen(tmp_path):
    """A wrong Python crashes the deck at once; the wait reports the DECK window's text within
    15 s instead of waiting out 60 s."""
    lab = Launcher(tmp_path / "lab")
    lab.env["PANTHEON_PYTHON"] = "/nonexistent/python"
    try:
        lab.run("--no-attach")
        start = time.monotonic()
        with pytest.raises(AssertionError) as caught:
            wait_until(lambda: False, "a deck that never draws", timeout=60)
        assert time.monotonic() - start < 15
        assert "the deck crashed" in str(caught.value)
        assert tmux_harness.DECK_CRASH in str(caught.value)
    finally:
        lab.kill()

"""The budget window's two switches (pantheon/hud/switches.py): ccusage and the QUEUE window.
Both start off; only the user turns them on, from the budget window (`c`, `w`, or a click)."""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path

import pytest

from pantheon import config
from pantheon.hud import app as hud_app
from pantheon.hud import sources, switches

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def cfg(tmp_path):
    return config.Config(state_dir=str(tmp_path / "state"), codex_home=str(tmp_path / "codex"),
                         tmux_session="testdeck")


class FakeTmux:
    """Records every tmux call; `windows` is what list-windows answers."""

    def __init__(self, windows=("DECK", "BUDGET")):
        self.windows = list(windows)
        self.calls: list[tuple] = []

    def __call__(self, *args, tmux=None, check=False):
        self.calls.append(args)
        if args[0] == "list-windows":
            return subprocess.CompletedProcess(args, 0, "\n".join(self.windows) + "\n", "")
        if args[0] == "new-window":
            self.windows.append(args[args.index("-n") + 1])
        if args[0] == "kill-window":
            self.windows = [w for w in self.windows if w != "QUEUE"]
        return subprocess.CompletedProcess(args, 0, "", "")

    def verbs(self):
        return [c[0] for c in self.calls if c[0] != "list-windows"]


# ---- the file ----------------------------------------------------------------

def test_both_switches_are_off_with_no_file(cfg):
    assert switches.read(cfg) == {"ccusage": False, "queue": False}


@pytest.mark.parametrize("text", ["not json", "[]", '{"ccusage": "yes", "queue": 1}', ""])
def test_an_unreadable_or_odd_file_means_off(cfg, text):
    switches.path(cfg).parent.mkdir(parents=True, exist_ok=True)
    switches.path(cfg).write_text(text, encoding="utf-8")
    assert switches.read(cfg) == {"ccusage": False, "queue": False}
    assert switches.ccusage_on(cfg) is False


QUEUE_CASES = [
    ('{"queue": truefalse}', False),                 # malformed
    ('{"other": {"queue": true}}', False),           # nested, not top level
    ('{"queue": true, "queue": false}', False),      # duplicate key, final false
    ('{"queue": false, "queue": true}', False),      # duplicate key, final true: still rejected
    ('{"queue": "true"}', False),
    ('{"ccusage": false, "queue": true}', True),
]


@pytest.mark.parametrize("text, on", QUEUE_CASES)
def test_the_queue_switch_is_read_strictly(cfg, text, on):
    switches.path(cfg).parent.mkdir(parents=True, exist_ok=True)
    switches.path(cfg).write_text(text, encoding="utf-8")
    assert switches.read(cfg)["queue"] is on


def _queue_wanted(state_dir, env_queue=None):
    """bin/pantheon's own queue_wanted, run in bash the way the launcher runs it."""
    import os
    import sys
    launcher = (ROOT / "bin" / "pantheon").read_text(encoding="utf-8")
    func = re.search(r"^queue_wanted\(\) \{\n.*?^\}\n", launcher, re.M | re.S).group(0)
    env = {k: v for k, v in os.environ.items() if k != "PANTHEON_QUEUE"}
    env["PANTHEON_STATE_DIR"] = str(state_dir)
    if env_queue:
        env["PANTHEON_QUEUE"] = env_queue
    script = f'PY="$1"; ROOT="$2"\n{func}queue_wanted'
    return subprocess.run(["bash", "-c", script, "bash", sys.executable, str(ROOT)], cwd=str(ROOT),
                          env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=60).returncode == 0


@pytest.mark.parametrize("text, on", QUEUE_CASES)
def test_the_launcher_opens_the_queue_only_on_a_real_true(cfg, text, on):
    switches.path(cfg).parent.mkdir(parents=True, exist_ok=True)
    switches.path(cfg).write_text(text, encoding="utf-8")
    assert _queue_wanted(cfg.state_dir) is on


def test_the_launcher_env_route_still_opens_the_queue(cfg):
    assert _queue_wanted(cfg.state_dir) is False                 # no file
    assert _queue_wanted(cfg.state_dir, env_queue="on") is True


def test_set_switch_writes_the_file_and_leaves_no_temp_behind(cfg):
    switches.set_switch(cfg, "queue", True)
    assert json.loads(switches.path(cfg).read_text()) == {"ccusage": False, "queue": True}
    assert [p.name for p in switches.path(cfg).parent.iterdir()] == ["hud_switches.json"]


def test_the_wrapped_queue_command_matches_the_launcher():
    """bin/pantheon's `wrap` and PANE_HOLD are what the switch copies; the two must not drift."""
    launcher = (ROOT / "bin" / "pantheon").read_text(encoding="utf-8")
    hold = re.search(r"^PANE_HOLD='(.*)'$", launcher, re.M).group(1)
    assert hold == switches.PANE_HOLD
    wrap = re.search(r'^wrap\(\) \{ echo "(.*)"; \}$', launcher, re.M).group(1)
    expected = (wrap.replace('\\"', '"').replace("$PY", "/r/.venv/bin/python")
                .replace("$1", "pantheon.queue").replace("$PANE_HOLD", hold))
    assert switches.queue_command("/r") == expected


# ---- ccusage -----------------------------------------------------------------

def _record_runs(monkeypatch):
    ran = []

    def fake_run_json(argv, env=None, timeout=60):
        ran.append(argv)
        return None

    monkeypatch.setattr(sources, "run_json", fake_run_json)
    return ran


def test_collect_runs_no_ccusage_while_the_switch_is_off(cfg, monkeypatch):
    ran = _record_runs(monkeypatch)
    switches.write(cfg, {"ccusage": False, "queue": True})
    sources.collect(cfg)
    assert not any("ccusage" in " ".join(map(str, a)) for a in ran)
    assert ran == []


def test_collect_runs_ccusage_once_the_switch_is_on_without_a_restart(cfg, monkeypatch):
    ran = _record_runs(monkeypatch)
    sources.collect(cfg)
    assert ran == []
    switches.set_switch(cfg, "ccusage", True)        # flipped between two passes
    sources.collect(cfg)
    assert ran and all(any("ccusage" in str(part) for part in argv) for argv in ran)
    ran.clear()
    switches.set_switch(cfg, "ccusage", False)
    sources.collect(cfg)
    assert ran == []


def test_the_config_flag_still_turns_ccusage_on(cfg):
    import dataclasses
    assert switches.ccusage_on(dataclasses.replace(cfg, ccusage_enabled=True)) is True


def test_pantheon_ccusage_off_beats_the_switch_and_the_config_flag(cfg, monkeypatch):
    """The launcher tests set PANTHEON_CCUSAGE=off (tests/tmux_harness.py): their throwaway deck
    must never run the real ccusage over every Claude log on the machine."""
    import dataclasses
    switches.set_switch(cfg, "ccusage", True)
    flagged = dataclasses.replace(config.Config(state_dir=str(cfg.state_dir) + "-flag"),
                                  ccusage_enabled=True)
    monkeypatch.delenv("PANTHEON_CCUSAGE", raising=False)
    assert switches.ccusage_on(cfg) is True
    assert switches.ccusage_on(flagged) is True
    monkeypatch.setenv("PANTHEON_CCUSAGE", "off")
    assert switches.ccusage_on(cfg) is False
    assert switches.ccusage_on(flagged) is False


# ---- the budget window ------------------------------------------------------------

def _press(cfg, *keys, tmux=None, size=(92, 30)):
    async def _go():
        application = hud_app.HudApp(cfg, start_refresher=False, tmux_run=tmux or FakeTmux())
        async with application.run_test(size=size) as pilot:
            await pilot.pause()
            lines = [str(application.query_one("#hud-switches").render())]
            for key in keys:
                await pilot.press(key)
                await pilot.pause()
                lines.append(str(application.query_one("#hud-switches").render()))
            message = application._message
        return lines, message

    return asyncio.run(_go())


def test_the_budget_window_shows_both_switches_off_by_default(cfg):
    lines, _ = _press(cfg)
    assert "ccusage off" in lines[0] and "queue window off" in lines[0]
    assert not switches.path(cfg).exists(), "drawing the switches wrote the file"


def test_c_turns_ccusage_on_and_off(cfg):
    tmux = FakeTmux()
    lines, message = _press(cfg, "c", tmux=tmux)
    assert "ccusage on" in lines[1]
    assert switches.read(cfg) == {"ccusage": True, "queue": False}
    assert "ccusage is on" in message
    assert tmux.calls == [], "the ccusage switch touched tmux"
    lines, message = _press(cfg, "c", tmux=tmux)
    assert "ccusage off" in lines[1] and switches.read(cfg)["ccusage"] is False


def test_w_opens_the_queue_window_by_name_and_w_again_closes_it(cfg):
    tmux = FakeTmux()
    lines, message = _press(cfg, "w", tmux=tmux)
    assert "queue window on" in lines[1]
    assert switches.read(cfg) == {"ccusage": False, "queue": True}
    new = [c for c in tmux.calls if c[0] == "new-window"]
    assert len(new) == 1
    args = new[0]
    assert args[args.index("-n") + 1] == "QUEUE" and "-d" in args
    assert args[args.index("-t") + 1] == "testdeck:1"
    assert "-m pantheon.queue" in args[-1]
    assert "F2" in message

    lines, message = _press(cfg, "w", tmux=tmux)
    assert "queue window off" in lines[1]
    assert switches.read(cfg)["queue"] is False
    assert ("kill-window", "-t", "testdeck:=QUEUE") in tmux.calls
    assert "QUEUE" not in tmux.windows


def test_w_does_not_open_a_second_queue_window(cfg):
    tmux = FakeTmux(windows=("DECK", "QUEUE", "BUDGET"))
    _press(cfg, "w", tmux=tmux)
    assert "new-window" not in tmux.verbs()


def test_the_switches_fit_a_phone_width_window(cfg):
    lines, _ = _press(cfg, size=(60, 26))
    assert "ccusage off" in lines[0] and "queue window off" in lines[0]
    assert len(lines[0]) <= 58

"""The two on/off switches on the budget window: ccusage, and the QUEUE window.

Both read a lot of disk (ccusage re-reads every Claude and Codex log on each pass; the queue
re-reads the Sprints notes every few seconds), so both stay OFF until the user turns them on from
the budget window itself (`c` and `w`, or a click). Off by default since 2026-12-17.

The choice lives in `<state_dir>/hud_switches.json` (`{"ccusage": false, "queue": false}`),
written atomically. A missing, unreadable or malformed file, a duplicate key, or anything but a
top-level JSON `true`, means off (`read`).

  - ccusage: `sources.collect` asks `ccusage_on(cfg)` on every pass, so a flip takes effect on
    the collector's next pass without a restart. `Config.ccusage_enabled` still turns it on too.
  - the queue window: flipping it on opens the `QUEUE` window right away, the way bin/pantheon
    does (same name, same wrapped `pantheon.queue` command, by name, never a fixed index); off
    closes it by name. bin/pantheon reads the same file on `--restart` and on a fresh start, so
    the choice survives both. `PANTHEON_QUEUE=on` still brings it back too.

The tmux calls are made on the caller's thread; the budget window calls them from its key
handler, which runs on the main thread (a fork from a worker thread can hang under MSYS2, see
pantheon/restart.py).
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Callable, Optional

from .. import config as config_mod
from .. import tmuxctl

log = logging.getLogger("pantheon.hud.switches")

FILE_NAME = "hud_switches.json"
NAMES = ("ccusage", "queue")
QUEUE_WINDOW = "QUEUE"
QUEUE_INDEX = 1        # its usual slot (bin/pantheon); used only when that slot is free

# Copied from bin/pantheon's PANE_HOLD (tests/test_hud_switches.py checks the two stay the same):
# after the app exits, hold the message until Enter, or leave once the tmux server is gone.
PANE_HOLD = ('P=${TMUX#*,}; P=${P%%,*}; while ! read -t 30 -r _; do kill -0 "$P" 2>/dev/null '
             '|| exit 0; done')


def path(cfg) -> Path:
    return Path(cfg.state_dir) / FILE_NAME


def _no_duplicates(pairs: list) -> dict:
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key in the switch file")
    return dict(pairs)


def read(cfg) -> dict:
    """`{"ccusage": bool, "queue": bool}`. A switch is on only when the file is one well-formed
    JSON object with that key at the top level, set to JSON `true`; anything missing, malformed,
    nested or written twice (any duplicate key) means off. bin/pantheon asks this same reader
    (`python -m pantheon.hud.switches queue`), so the two never disagree."""
    out = {name: False for name in NAMES}
    try:
        data = json.loads(path(cfg).read_text(encoding="utf-8"), object_pairs_hook=_no_duplicates)
    except (OSError, ValueError):
        return out
    if isinstance(data, dict):
        for name in NAMES:
            out[name] = data.get(name) is True
    return out


def write(cfg, values: dict) -> dict:
    """Save both switches at once (atomic) and return what was saved."""
    from .sources import write_atomic
    clean = {name: values.get(name) is True for name in NAMES}
    write_atomic(path(cfg), json.dumps(clean) + "\n")
    return clean


def set_switch(cfg, name: str, on: bool) -> dict:
    values = read(cfg)
    values[name] = bool(on)
    return write(cfg, values)


def ccusage_on(cfg) -> bool:
    """True when ccusage may run: the config says so, or the budget window's switch is on.

    `PANTHEON_CCUSAGE=off` in the environment wins over both: the launcher tests set it, because
    `PANTHEON_STATE_DIR` moves only Pantheon's own files and ccusage would still read every real
    Claude log on the machine."""
    if os.environ.get("PANTHEON_CCUSAGE", "").strip().lower() == "off":
        return False
    return bool(getattr(cfg, "ccusage_enabled", False)) or read(cfg)["ccusage"]


# --------------------------------------------------------------------------- the QUEUE window

def queue_command(root: Optional[str] = None) -> str:
    """bin/pantheon's `wrap pantheon.queue`, character for character."""
    root = (root or config_mod.PROJECT_ROOT.as_posix()).rstrip("/")
    py = f"{root}/.venv/bin/python"
    return (f"bash -c '\"{py}\" -m pantheon.queue; echo; echo \"pantheon.queue exited - details "
            f"in state/pantheon.log; press Enter to close\"; {PANE_HOLD}'")


def _ok(result) -> bool:
    return getattr(result, "returncode", 1) == 0


def queue_window_open(cfg, run: Callable = tmuxctl.run) -> bool:
    result = run("list-windows", "-t", cfg.tmux_session, "-F", "#{window_name}",
                 tmux=cfg.tools.tmux)
    if not _ok(result):
        return False
    return QUEUE_WINDOW in (getattr(result, "stdout", "") or "").splitlines()


def open_queue(cfg, run: Callable = tmuxctl.run, root: Optional[str] = None) -> bool:
    """Open the QUEUE window in the background if it is not there. True when it is there now."""
    try:
        if queue_window_open(cfg, run):
            return True
        root = (root or config_mod.PROJECT_ROOT.as_posix()).rstrip("/")
        cmd = queue_command(root)
        session = cfg.tmux_session
        result = run("new-window", "-d", "-t", f"{session}:{QUEUE_INDEX}", "-n", QUEUE_WINDOW,
                     "-c", root, cmd, tmux=cfg.tools.tmux)
        if not _ok(result):
            result = run("new-window", "-d", "-t", f"{session}:", "-n", QUEUE_WINDOW,
                         "-c", root, cmd, tmux=cfg.tools.tmux)
        return _ok(result)
    except Exception:
        log.exception("could not open the QUEUE window")
        return False


def close_queue(cfg, run: Callable = tmuxctl.run) -> bool:
    """Close the QUEUE window by name, if it is there. True when it is gone now."""
    try:
        if not queue_window_open(cfg, run):
            return True
        result = run("kill-window", "-t", f"{cfg.tmux_session}:={QUEUE_WINDOW}",
                     tmux=cfg.tools.tmux)
        return _ok(result)
    except Exception:
        log.exception("could not close the QUEUE window")
        return False


def main(argv: Optional[list] = None) -> int:
    """`python -m pantheon.hud.switches <name>`: exit 0 when that switch is on, 1 when it is off
    (or anything goes wrong), 2 for an unknown name. bin/pantheon's queue_wanted calls this."""
    import sys
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in NAMES:
        print("usage: python -m pantheon.hud.switches {" + "|".join(NAMES) + "}", file=sys.stderr)
        return 2
    try:
        return 0 if read(config_mod.load())[args[0]] else 1
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

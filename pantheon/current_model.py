"""Which Opus a Claude session starts on: `[models]` in pantheon.toml decides.

`opus` names the current one. With it set:

- the word `opus` means that model, and every start names a model on the command line -- a resume
  too. A start that names none runs on Claude Code's own pin (`ANTHROPIC_MODEL` in its settings),
  which keeps an old version long after a new one is out.
- a version listed in `retired` never starts: asked for by any route, the current one starts
  instead, and the pickers do not list it.
- any other older Opus starts only when it is asked for by name; its conversation stays on it when
  it is reopened.
- a NEWER Opus can be picked by hand for testing, but nothing starts on it by itself. The deck and
  `pantheon open` say it is out (`notice`) until the line is changed.

With `opus` empty, `opus` is the newest version Claude Code knows and nothing is retired.
Fable, Sonnet and Haiku are never retired here.
"""
from __future__ import annotations

import re
from typing import Optional

from . import model_picker
from . import transcripts as transcripts_mod

_OPUS = re.compile(r"opus[\s-]*(\d{1,2})(?!\d)(?:[.-](\d{1,2})(?!\d))?", re.I)
_OPUS_ID = re.compile(r"^claude-opus-\d{1,2}(-\d{1,2})?(-\d{8})?$")
# What is typed into a bash prompt as a model name: letters, digits, `-`, `.`, `_`, `[`, `]`.
SAFE_NAME = re.compile(r"^[A-Za-z0-9._\[\]-]+$")


def _version(value: Optional[str]) -> Optional[tuple[int, int]]:
    m = _OPUS.search(str(value or ""))
    return (int(m.group(1)), int(m.group(2) or 0)) if m else None


def _bare(value: Optional[str]) -> str:
    return str(value or "").strip().lower().replace("[1m]", "")


def _home(cfg):
    return getattr(cfg, "claude_home", "") or ""


def _setting(cfg) -> str:
    settings = getattr(cfg, "models_settings", None)
    return settings().opus.strip() if settings else ""


def current_opus(cfg) -> str:
    """The full id `opus` stands for. A setting that is not a full Opus id (`Opus 5.6`, a typo)
    falls back to the newest known one, never to an older one."""
    setting = _bare(_setting(cfg))
    return setting if _OPUS_ID.match(setting) else model_picker.newest_for_start("opus", _home(cfg))


def is_retired(value: Optional[str], cfg) -> bool:
    """A version listed in `[models] retired`. An Opus name with no version in it (`opusplan`)
    counts too: Claude Code would pick the version."""
    word = _bare(value)
    if not _setting(cfg) or "opus" not in word or word == "opus":
        return False
    version = _version(word)
    return version is None or version in {_version(r) for r in cfg.models_settings().retired}


def start_model(value: Optional[str], cfg) -> str:
    """The id to start Claude on for a requested model. Empty only when no current Opus is set and
    nothing was asked for (= Claude Code's own default)."""
    text = str(value or "").strip()
    managed = bool(_setting(cfg))
    if managed and (_bare(text) in ("", "default") or not SAFE_NAME.match(text)):
        text = str(cfg.new_session_settings().model or "").strip()
        if _bare(text) in ("", "default") or not SAFE_NAME.match(text):
            text = "opus"
    if managed and (_bare(text) == "opus" or is_retired(text, cfg)):
        return current_opus(cfg) + ("[1m]" if "[1m]" in text.lower() else "")
    return model_picker.newest_for_start(text, _home(cfg))


def _last_model(resume, folder: str, cfg) -> str:
    """The model the conversation about to be resumed last answered on, or empty."""
    from .providers.claude import transcript_folder

    kept = transcript_folder(str(_home(cfg)), folder)
    try:
        path = (kept / f"{resume}.jsonl" if isinstance(resume, str)
                else max(kept.glob("*.jsonl"), key=lambda p: p.stat().st_mtime))
        return transcripts_mod.last_model(path) or ""
    except (OSError, ValueError):       # no such folder, file, or conversation in it
        return ""


def launch_model(value: Optional[str], resume, folder: str, cfg) -> str:
    """`start_model`, except that a resume which names no model keeps the one its conversation last
    ran on (unless that one is retired). `resume` is a session id, or True = the folder's newest."""
    if _setting(cfg) and _bare(value) in ("", "default") and resume:
        last = _last_model(resume, folder, cfg)
        default = start_model("", cfg)
        # A transcript never shows the 1M variant, so the default model keeps its own spelling.
        if (last.startswith("claude-") and SAFE_NAME.match(last)
                and _bare(last) != _bare(default) and not is_retired(last, cfg)):
            value = last
    return start_model(value, cfg)


def notice(cfg) -> str:
    """`Opus 5.7 is out; sessions start on Opus 5.6`, or empty when the current one is the newest."""
    if not _setting(cfg):
        return ""
    current = _version(current_opus(cfg))
    newest = _version(model_picker.newest_for_start("opus", _home(cfg)))
    if not current or not newest or newest <= current:
        return ""
    return "Opus {}.{} is out; sessions start on Opus {}.{}".format(*newest, *current)

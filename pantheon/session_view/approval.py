"""Permission prompts, answered from the deck.

The rule: a short line must never be a way to approve something that
was not shown. So this module is three plain pieces, all pure (no tmux, no clock, no files):

1. **What is being asked** (`pending`): the newest open permission request per session, from
   the event log. Claude Code's `PermissionRequest` hook (`hooks/pantheon_event.ps1`) carries
   the exact `tool_input`; until that hook entry is registered, only the `Notification` event
   ("Claude needs your permission", no tool, no command) arrives, and the window's own screen
   is the only other source (`read_screen`).
2. **The one-line summary** (`summarize` + `line`): `{marker} {risk} · {tool} · {target}`, at most 80
   characters, cut only at the end with `… +N` (N = characters not shown), never Claude's own
   description instead of the command.
3. **The answer** (`answer`): read the window, confirm the SAME prompt is still up, press the
   dialog's own key for plain "Yes" (never "Yes, and don't ask again") or "No", read again to
   confirm it closed. Any doubt sends nothing.

What the dialog looks like, and which key answers it, was read off live screens: the options are
numbered (`> 1. Yes` ... `4. No`), a digit answers at once with no Enter, `No` prints
"Interrupted · What should Claude do instead?" and runs nothing. AskUserQuestion draws a
different screen (a choice list, no "Do you want"), so it can never be mistaken for a yes/no.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional
from urllib.parse import urlparse

from ..dialogs import _clean, dialog_region

WIDTH = 80

# The fixed list, heaviest first (the spec's table). The first four are the Warning tier.
RISKS = ("outside", "settings", "delete", "publish", "network", "run", "edit", "read", "trust",
         "question")
WARNING_RISKS = frozenset(("outside", "settings", "delete", "publish"))

# Tools whose answer is a choice or a plan, not a yes: shown in full, answered only in the window.
QUESTION_TOOLS = frozenset(("askuserquestion", "exitplanmode"))
EDIT_TOOLS = frozenset(("edit", "write", "multiedit", "notebookedit"))
READ_TOOLS = frozenset(("read", "glob", "grep", "ls", "notebookread"))
SHELL_TOOLS = frozenset(("bash", "powershell"))
NETWORK_TOOLS = frozenset(("webfetch", "websearch"))

# The events that mean the prompt is over (the spec's "Pending state" note). A `PostToolUse` only
# closes a prompt for the same tool: parallel tool calls can finish one while another still asks.
_ENDS_ALWAYS = frozenset(("stop", "sessionend", "sessionstart", "userpromptsubmit"))
_ENDS_SAME_TOOL = frozenset(("posttooluse", "posttoolusefailure", "pretooluse"))

# A Notification this soon after a PermissionRequest is the same prompt announcing itself (seen
# live: about six seconds apart), not a new one.
_SAME_PROMPT_SECONDS = 120


# --------------------------------------------------------------------------- the request


@dataclass(frozen=True)
class Request:
    """One open permission prompt for one session."""
    session_id: str
    tool: str = ""                        # Claude Code's name, "" when only a Notification came
    tool_input: Optional[dict] = None     # the exact request; None = the hook record is missing
    cwd: str = ""
    mode: str = ""                        # the permission mode the hook recorded
    since: Optional[str] = None           # ISO time the prompt first showed
    message: str = ""                     # the Notification's words, when one came
    subagent: bool = False
    # The helper agent that asked; "" = the main agent; None = not known (a prompt known only
    # from a Notification: those events never carry an agent id).
    agent_id: Optional[str] = ""

    @property
    def known(self) -> bool:
        """True when the full request (the hook's `tool_input`) is in hand."""
        return self.tool_input is not None


def _epoch(ts: Optional[str]) -> float:
    from ..models import parse_ts
    t = parse_ts(ts) if ts else None
    try:
        return t.timestamp() if t is not None else 0.0
    except (OverflowError, OSError, ValueError):  # pragma: no cover - defensive
        return 0.0


def pending(events: Iterable) -> dict[str, Request]:
    """session_id -> the open prompt, from the event log (oldest first is not required)."""
    by_sid: dict[str, list] = {}
    for e in events or []:
        sid = getattr(e, "session_id", None)
        if sid and (getattr(e, "source", None) or "claude").lower() == "claude":
            by_sid.setdefault(sid, []).append(e)
    out: dict[str, Request] = {}
    for sid, evs in by_sid.items():
        evs.sort(key=lambda e: (_epoch(e.ts), e.ts or ""))
        cur: Optional[Request] = None
        for e in evs:
            name = (e.event or "").lower()
            extra = getattr(e, "extra", None) or {}
            if name == "permissionrequest":
                ti = extra.get("tool_input")
                cur = Request(sid, e.tool_name or "", ti if isinstance(ti, dict) else None,
                              e.cwd or "", str(extra.get("permission_mode") or ""), e.ts, "",
                              bool(e.agent_id), e.agent_id or "")
            elif name == "notification" and (e.notification_type or "").lower() == "permission_prompt":
                msg = (e.message or "").strip()
                if cur is not None and _epoch(e.ts) - _epoch(cur.since) <= _SAME_PROMPT_SECONDS:
                    cur = Request(cur.session_id, cur.tool, cur.tool_input, cur.cwd or e.cwd or "",
                                  cur.mode, cur.since, msg, cur.subagent, cur.agent_id)
                else:
                    cur = Request(sid, e.tool_name or _tool_from_message(msg), None, e.cwd or "",
                                  str(extra.get("permission_mode") or ""), e.ts, msg, bool(e.agent_id),
                                  e.agent_id or None)
            elif cur is not None and name in _ENDS_ALWAYS and not e.agent_id:
                cur = None
            elif cur is not None and name in _ENDS_SAME_TOOL and (
                    cur.agent_id is None or (e.agent_id or "") == cur.agent_id):
                # Only the agent that asked closes its own prompt: one helper finishing a Bash
                # call says nothing about another helper's (or the main agent's) Bash prompt.
                # When who asked is not known, any agent's same-tool event closes it.
                if not cur.tool or (e.tool_name or "").lower() == cur.tool.lower():
                    cur = None
        if cur is not None:
            out[sid] = cur
    return out


def _tool_from_message(msg: str) -> str:
    """`Claude needs your permission to use Bash` -> `Bash` (older Claude Code builds said so)."""
    m = re.search(r"permission to use (\S+)", msg or "")
    return m.group(1).rstrip(".") if m else ""


# --------------------------------------------------------------------------- paths


def _norm(path: str) -> str:
    """One comparable form: forward slashes, lower case, `/c/x` -> `c:/x`, no trailing slash."""
    p = (path or "").strip().strip("'\"").replace("\\", "/")
    m = re.match(r"^/([a-zA-Z])/(.*)$", p)
    if m:
        p = f"{m.group(1)}:/{m.group(2)}"
    return p.rstrip("/").lower()


def _is_abs(path: str) -> bool:
    p = (path or "").strip().strip("'\"")
    return bool(re.match(r"^([a-zA-Z]:[\\/]|/|~)", p))


def inside(path: str, cwd: str) -> bool:
    """Is `path` in the session's folder? A relative path is (it resolves against the folder);
    `..` anywhere is not."""
    if not path:
        return True
    raw = path.strip().strip("'\"").replace("\\", "/")
    if ".." in raw.split("/"):
        return False
    if not _is_abs(raw):
        return True
    if raw.startswith("~") or not cwd:
        return False
    p, c = _norm(raw), _norm(cwd)
    return p == c or p.startswith(c + "/")


def shown_path(path: str, cwd: str) -> str:
    """Relative to the session's folder when inside it, the full path when outside."""
    raw = (path or "").strip().replace("\\", "/")
    if cwd and _is_abs(raw) and inside(raw, cwd):
        c = cwd.replace("\\", "/").rstrip("/")
        rel = raw[len(c):].lstrip("/") if raw.lower().startswith(c.lower()) else raw
        return rel or "."
    return raw


_SETTINGS_RE = re.compile(
    r"(^|[\s/\"'=])(settings[^/\s\"']*\.json|claude\.md|checkpoint\.md)\b"
    r"|(^|[\s/\"'])hooks/|(^|[\s/\"'])\.git(/|\s|$)|(^|[\s/\"'~])\.claude", re.I)


def touches_settings(text: str) -> bool:
    return bool(_SETTINGS_RE.search((text or "").replace("\\", "/")))


# --------------------------------------------------------------------------- commands


def split_commands(command: str) -> list[str]:
    """`cd app && npm ci; make` -> three parts. Splits on `&&`, `||`, `;` and new lines outside
    quotes; a pipe stays one part (it is one pipeline)."""
    parts, buf, quote, i = [], [], "", 0
    s = command or ""
    while i < len(s):
        ch = s[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        two = s[i:i + 2]
        if two in ("&&", "||"):
            parts.append("".join(buf))
            buf = []
            i += 2
            continue
        if ch in ";\n":
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def _words(part: str) -> list[str]:
    return re.findall(r"\"[^\"]*\"|'[^']*'|\S+", part)


_DELETE_RE = re.compile(
    r"(^|[\s;&|(])(rm|del|erase|rmdir|rd|remove-item|ri|shred|unlink)(\s|$)"
    r"|git\s+clean\b|git\s+reset\s+[^;&|]*--hard|--force\b|(^|\s)-rf?\b|(^|\s)-fr\b", re.I)
_PUBLISH_RE = re.compile(
    r"git\s+push\b|npm\s+publish\b|pnpm\s+publish\b|yarn\s+publish\b|twine\s+upload\b"
    r"|cargo\s+publish\b|(^|[\s;&|])scp\s|curl\b[^;&|]*(\s-T\s|--upload-file|\s-F\s|--form\b"
    r"|\s-X\s*(post|put|patch|delete)\b)|invoke-(webrequest|restmethod)\b[^;&|]*-method\s+(post|put|patch|delete)",
    re.I)
_GH_READ = frozenset(("view", "list", "status", "diff", "checks", "--help", "help", "search",
                      "browse", "auth"))
_NETWORK_RE = re.compile(
    r"(^|[\s;&|(])(curl|wget|ssh|scp|sftp|rsync|nc|ncat|telnet|ftp|invoke-webrequest|iwr"
    r"|invoke-restmethod|irm|git\s+(clone|fetch|pull|ls-remote)|gh)(\s|$)", re.I)


def _gh_writes(command: str) -> bool:
    for part in split_commands(command):
        words = [w.lower() for w in _words(part)]
        for i, w in enumerate(words):
            if w in ("gh", "gh.exe"):
                rest = words[i + 1:i + 3]
                if rest and not any(r in _GH_READ for r in rest):
                    if not (rest[0] == "api" and not any(x in part.lower() for x in
                                                         ("-x post", "-x put", "-x patch", "-x delete",
                                                          "--method post", "--method put", "-f ", "--field"))):
                        return True
    return False


def _command_leaves_folder(command: str, cwd: str) -> bool:
    """A `cd` out of the folder, or an absolute path outside it (the program's own path and
    `/dev/null` do not count)."""
    for part in split_commands(command):
        words = _words(part)
        if not words:
            continue
        if words[0].lower() in ("cd", "pushd", "set-location", "sl", "chdir"):
            if len(words) < 2 or not inside(words[1], cwd):
                return True
            continue
        for w in words[1:]:
            w = w.strip("'\"")
            w = re.sub(r"^[0-9]?[<>]+", "", w)         # `>/tmp/x`, `2>/dev/null`
            if "=" in w and not _is_abs(w):
                w = w.split("=", 1)[1]                 # `--out=/tmp/x`
            if not _is_abs(w) or w.startswith("-"):
                continue
            if _norm(w).startswith("/dev/") or _norm(w) in ("nul", "/dev/null"):
                continue
            if not inside(w, cwd):
                return True
    return False


def risk(tool: str, tool_input: Optional[dict], cwd: str = "") -> str:
    """The one risk word: the heaviest that applies (`RISKS`)."""
    t = (tool or "").lower()
    ti = tool_input or {}
    if t in QUESTION_TOOLS:
        return "question"
    if t in SHELL_TOOLS:
        cmd = str(ti.get("command") or "")
        if _command_leaves_folder(cmd, cwd):
            return "outside"
        if touches_settings(cmd):
            return "settings"
        if _DELETE_RE.search(cmd):
            return "delete"
        if _PUBLISH_RE.search(cmd) or _gh_writes(cmd):
            return "publish"
        if _NETWORK_RE.search(cmd):
            return "network"
        return "run"
    path = str(ti.get("file_path") or ti.get("notebook_path") or ti.get("path") or "")
    if t in EDIT_TOOLS or t in READ_TOOLS:
        if path and not inside(path, cwd):
            return "outside"
        if touches_settings(path):
            return "settings"
        return "edit" if t in EDIT_TOOLS else "read"
    if t in NETWORK_TOOLS or t.startswith("mcp__"):
        return "network"
    if path and not inside(path, cwd):
        return "outside"
    return "run"


# --------------------------------------------------------------------------- the summary line


def tool_label(tool: str) -> str:
    """`mcp__github__create_issue` -> `create_issue`; everything else as Claude Code names it."""
    if (tool or "").startswith("mcp__"):
        return tool.split("__")[-1] or tool
    return tool or "?"


def _first_value(ti: dict) -> str:
    for v in ti.values():
        if isinstance(v, str) and v.strip():
            return v
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return str(v)
    return json.dumps(ti, ensure_ascii=False) if ti else ""


def target(tool: str, tool_input: Optional[dict], cwd: str = "", ascii_only: bool = False) -> str:
    """What the request is about, word for word (never Claude's description of it)."""
    t = (tool or "").lower()
    ti = tool_input or {}
    if t in SHELL_TOOLS:
        cmd = str(ti.get("command") or "").strip()
        nl = " \\n " if ascii_only else " ⏎ "
        flat = nl.join(line.rstrip() for line in cmd.splitlines())
        parts = split_commands(cmd)
        if len(parts) > 1:
            return f"{len(parts)} commands: {flat}"
        return flat
    if t == "askuserquestion":
        qs = ti.get("questions") or []
        if qs and isinstance(qs[0], dict):
            return str(qs[0].get("question") or "")
        return ""
    if t == "exitplanmode":
        return "approve the plan"
    path = ti.get("file_path") or ti.get("notebook_path") or ti.get("path")
    if path and (t in EDIT_TOOLS or t in READ_TOOLS or not t.startswith("mcp__")):
        shown = shown_path(str(path), cwd)
        if t in ("glob", "grep") and ti.get("pattern"):
            return f"{ti.get('pattern')} in {shown}"
        return shown
    if t in ("glob", "grep"):
        return str(ti.get("pattern") or "")
    if t == "webfetch":
        url = str(ti.get("url") or "")
        return urlparse(url).netloc or url
    if t == "websearch":
        return str(ti.get("query") or "")
    return _first_value(ti)


@dataclass(frozen=True)
class Summary:
    risk: str
    tool: str
    target: str
    known: bool          # False = built from the screen or a bare Notification, not the hook

    @property
    def warning(self) -> bool:
        return self.risk in WARNING_RISKS

    def marker(self, ascii_only: bool = False) -> str:
        if self.warning:
            return "!!"
        return "!" if ascii_only else "▲"


def summarize(req: Request, screen: Optional["ScreenPrompt"] = None,
              ascii_only: bool = False) -> Summary:
    """The request in its three parts. The hook's exact `tool_input` wins; without it, the
    window's own screen; without that, only the tool name is known."""
    if req.known:
        return Summary(risk(req.tool, req.tool_input, req.cwd), tool_label(req.tool),
                       target(req.tool, req.tool_input, req.cwd, ascii_only), True)
    if screen is not None:
        tool = screen.tool or req.tool
        if screen.kind == "question":
            return Summary("question", tool_label(tool or "question"), screen.target, False)
        body_text = " ".join(screen.body)
        ti = {"command": body_text} if tool.lower() in SHELL_TOOLS else {"file_path": screen.target}
        word = risk(tool, ti, req.cwd)
        return Summary(word, tool_label(tool or "?"), screen.target, False)
    return Summary("question" if req.tool.lower() in QUESTION_TOOLS else
                   ("run" if not req.tool else risk(req.tool, None, req.cwd)),
                   tool_label(req.tool) if req.tool else "?",
                   "full request not known", False)


def clip(text: str, width: int, ascii_only: bool = False) -> tuple[str, int]:
    """`text` cut to `width` characters ending `… +N` (N = characters not shown); (text, 0) when
    it fits. N counts from the end of `text`, so nothing is ever silently dropped."""
    if width <= 0:
        return "", len(text)
    if len(text) <= width:
        return text, 0
    ell = "..." if ascii_only else "…"
    keep = width
    while keep > 0:
        hidden = len(text) - keep
        suffix = f"{ell} +{hidden}"
        if keep + len(suffix) <= width:
            return text[:keep] + suffix, hidden
        keep -= 1
    return text[:width], len(text) - width


def line(s: Summary, width: int = WIDTH, ascii_only: bool = False) -> tuple[str, int]:
    """`!! publish · Bash · git push origin main`, at most `width` characters. Returns the line
    and how many characters of it were cut (0 = the whole request is on the line)."""
    dot = " - " if ascii_only else " · "
    text = f"{s.marker(ascii_only)} {s.risk}{dot}{s.tool}{dot}{s.target}"
    if ascii_only:
        text = text.encode("ascii", "replace").decode("ascii")
    return clip(text, width, ascii_only)


def needs_full_view(s: Summary, cut: int) -> bool:
    """The first `a` opens the full view instead of allowing: the line was cut, or the request
    was not read word for word from Claude Code's own record."""
    return cut > 0 or not s.known


# --------------------------------------------------------------------------- the screen


_OPTION_RE = re.compile(r"^(?:[>❯›]\s*)?(\d+)\.\s+(.*)$")
_TITLE_TOOLS = (("bash command", "Bash"), ("powershell command", "PowerShell"),
                ("create file", "Write"), ("overwrite file", "Write"), ("edit file", "Edit"),
                ("read file", "Read"), ("fetch", "WebFetch"), ("web search", "WebSearch"),
                ("notebook", "NotebookEdit"))


@dataclass(frozen=True)
class ScreenPrompt:
    """A dialog read off a window's screen."""
    kind: str                 # "permission" (Yes/No) | "question" (a choice list)
    title: str                # "Bash command", "Create file", "" when none
    tool: str                 # the tool that title names, "" when unknown
    body: tuple = ()          # the request as drawn (command lines, path, description)
    question: str = ""        # "Do you want to proceed?"
    options: tuple = ()       # ((number, text), ...)
    selected: int = -1
    yes_key: str = ""         # the digit of the plain "Yes" option
    no_key: str = ""          # the digit of the "No" option
    text: str = ""            # the whole dialog, cleaned, for the full view
    raw: tuple = ()           # the dialog's lines as captured, indentation and bars kept
    question_row: int = -1    # the index in `raw` of the real question, -1 = not read from raw

    @property
    def target(self) -> str:
        if self.kind == "question":
            return self.question or (self.body[0] if self.body else "")
        return self.body[0] if self.body else self.title

    @property
    def flat(self) -> str:
        """The dialog's text with ALL white space removed -- wrapping-proof comparisons."""
        return re.sub(r"\s+", "", self.text)


def _screen_lines(screen: str) -> list[str]:
    return [_clean(l).lstrip("│").strip() if l.strip().startswith("│") else _clean(l)
            for l in dialog_region(screen)]


_BARRED_RE = re.compile(r"^\s*│")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def read_screen(screen: str) -> Optional[ScreenPrompt]:
    """The permission dialog or choice list at the bottom of this screen, or None."""
    region = dialog_region(screen)
    lines = [re.sub(r"^\s*│\s?", "", l).rstrip() for l in region]
    cleaned = [_clean(l) for l in lines]
    opts: list[tuple[str, str]] = []
    selected = -1
    first_opt = None
    for i, l in enumerate(cleaned):
        m = _OPTION_RE.match(l)
        if m:
            if first_opt is None:
                first_opt = i
            if l[:1] in ">❯›":
                selected = len(opts)
            opts.append((m.group(1), m.group(2).strip()))
    flat_all = " ".join(l.lower() for l in cleaned if l)
    if not opts:
        return None
    texts = [t.lower() for _n, t in opts]
    # The real question is the last "Do you want" row at the dialog's own margin, where its title
    # sits (` Do you want to proceed?`, bash_2.1.283.txt line 19), with the menu after it. A
    # question or option row drawn further in, or behind a bar, is command text the dialog shows.
    nonblank_rows = [i for i, l in enumerate(cleaned) if l]
    margin = _indent(region[nonblank_rows[0]]) if nonblank_rows else 0
    question_idx = next((i for i in range(len(cleaned) - 1, -1, -1)
                         if cleaned[i].lower().startswith("do you want")
                         and not _BARRED_RE.match(region[i]) and _indent(region[i]) <= margin
                         and any(_OPTION_RE.match(l) for l in cleaned[i + 1:])), None)
    if question_idx is not None:
        opts, selected = [], -1
        for l in cleaned[question_idx + 1:]:
            m = _OPTION_RE.match(l)
            if m:
                if l[:1] in ">❯›":
                    selected = len(opts)
                opts.append((m.group(1), m.group(2).strip()))
    yes_key = next((n for n, t in opts if t.strip().lower() == "yes"), "")
    no_key = next((n for n, t in opts if t.strip().lower() in ("no", "no, exit")
                   or t.lower().startswith("no,") or t.lower().startswith("no ")), "")
    text = "\n".join(cleaned).strip("\n")
    if question_idx is not None and yes_key and no_key:
        head = [l for l in cleaned[:question_idx]]
        nonblank = [i for i, l in enumerate(head) if l]
        title = head[nonblank[0]] if nonblank else ""
        tool = next((t for k, t in _TITLE_TOOLS if title.lower().startswith(k)), "")
        body = []
        started = False
        for l in head[(nonblank[0] + 1) if nonblank else 0:]:
            if l.lower().startswith("tip:"):
                continue
            if not l:
                if started:
                    break
                continue
            if not l.strip("╌─━═-_ "):
                continue            # the dashed frame a file dialog draws round its preview
            started = True
            body.append(l)
        return ScreenPrompt("permission", title, tool, tuple(body), cleaned[question_idx],
                            tuple(opts), selected, yes_key, no_key, text, tuple(region), question_idx)
    if ("enter to select" in flat_all or "type something" in " ".join(texts)
            or "chat about this" in " ".join(texts)):
        above = [l for l in cleaned[:first_opt] if l]
        q = next((l for l in reversed(above) if l.endswith("?")), above[-1] if above else "")
        return ScreenPrompt("question", "", "AskUserQuestion", tuple(above), q, tuple(opts),
                            selected, "", "", text)
    return None


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text or "").lower()


# How a row is drawn, from the raw capture (tests/fixtures/approvals/bash_long_2.1.283.txt):
# REASON = a bar at the dialog's margin, where its title sits: Claude Code's own reason for
#          asking (` │ Compound command contains cd ...`, line 32);
# BAR    = a bar further in: a command row (`   │ cd /tmp/...`, lines 27-29);
# PLAIN  = no bar: a short one-line command (bash_2.1.283.txt line 16) or the description
#          (bash line 17, bash_long line 30).
REASON, BAR, PLAIN = "reason", "bar", ""


def _needs_bar(command: str) -> bool:
    """Claude Code draws a command with a bar on every row when it has a line break or is wider
    than 80 columns (its gutter test, `text.includes("\\n") || width(text) > 80`, read from the
    installed Claude Code; the fixtures agree: 35 characters plain, 260 barred). Width is in
    terminal columns (`_cols`), not characters."""
    text = (command or "").replace("\r\n", "\n")
    return "\n" in text or _cols(text) > 80


def _cols(text: str) -> int:
    """How many terminal columns `text` takes: wide and full-width characters two, combining
    marks none, everything else one."""
    n = 0
    for ch in text or "":
        if unicodedata.combining(ch):
            continue
        n += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return n


def _region(prompt: ScreenPrompt) -> tuple[list[str], int, list[str], list[Optional[int]]]:
    """The rows between the dialog's title and its last "Do you want" line before the options,
    leading blank and `Tip:` rows and trailing blank rows dropped; the dialog's width as far
    as it can be told (its longest line); per row, how it is drawn (REASON, BAR, PLAIN; PLAIN
    for every row when the raw capture is not at hand); and per row the terminal column its
    text starts at (None without the raw capture). A leading `Tip:` row is dropped only when it
    is not drawn with the command's bar, starts no deeper than the title row and has a blank
    row right after it (a real tip sits at the title's column with a blank row below, command
    text deeper); any other is command, and so is one whose column is unknown (no raw capture). A `Tip:` row anywhere else is just a
    row."""
    if prompt.raw:
        lines = [_clean(re.sub(r"^\s*│\s?", "", l).rstrip()) for l in prompt.raw]
        title = next((i for i, l in enumerate(lines) if l.strip()), 0)
        margin = _indent(prompt.raw[title]) if prompt.raw else 0
        edge = [(REASON if _indent(l) <= margin else BAR) if _BARRED_RE.match(l) else PLAIN
                for l in prompt.raw]
        starts: list[Optional[int]] = [_cols(l[:len(l) - len(l.lstrip(" │"))]) for l in prompt.raw]
        # A command row keeps its own indent: the gutter is the bar and ONE space after it
        # (`   │ cd /tmp/...`, bash_long_2.1.283.txt line 27); what follows is the line as
        # written. A bar with no space after it cannot be measured: `_UNMEASURED` never matches.
        for i, l in enumerate(prompt.raw):
            if edge[i] == BAR:
                after = l[_BARRED_RE.match(l).end():].rstrip()
                if after and not after.startswith(" "):
                    lines[i] = _UNMEASURED
                else:
                    lines[i] = after[1:]
                    starts[i] = _cols(l[:len(l) - len(after) + 1]) if after else starts[i]
    else:
        lines = prompt.text.split("\n")
        edge = [PLAIN] * len(lines)
        starts = [None] * len(lines)
    if prompt.raw and 0 <= prompt.question_row < len(lines):
        q: Optional[int] = prompt.question_row       # the real question (`read_screen`)
    else:
        first_opt = next((i for i, l in enumerate(lines) if _OPTION_RE.match(l)), len(lines))
        q = next((i for i in range(first_opt - 1, -1, -1)
                  if lines[i].strip().lower().startswith("do you want")), None)
    t = next((i for i in range(q) if lines[i].strip()), None) if q is not None else None
    if t is None:
        return [], 0, [], []
    rows = [lines[i] if edge[i] == BAR else lines[i].strip() for i in range(t + 1, q)]
    flags = edge[t + 1:q]
    cols = starts[t + 1:q]
    title_col = starts[t]
    while rows and (not rows[0] or (flags[0] != BAR and rows[0].lower().startswith("tip:")
                                    and cols[0] is not None and title_col is not None
                                    and cols[0] <= title_col
                                    and len(rows) > 1 and not rows[1])):
        rows.pop(0)
        flags.pop(0)
        cols.pop(0)
    while rows and not rows[-1]:
        rows.pop()
        flags.pop()
        cols.pop()
    return rows, max(len(l) for l in lines), flags, cols


def _right_edge(prompt: ScreenPrompt) -> int:
    """The rightmost terminal column the dialog's capture draws in: the dialog is at least this
    wide. 0 without the raw capture."""
    return max((_cols(l.rstrip()) for l in prompt.raw), default=0)


def _undrawable(command: str) -> bool:
    """The command holds a character the dialog cannot draw as itself: a tab (drawn as a space,
    so `printf 'a<TAB>b'` would look like `printf 'a b'`) or any other control character. Such
    a request never matches; it is answered in the window."""
    return any(c != "\n" and unicodedata.category(c) == "Cc" for c in (command or "").replace("\r\n", "\n"))


_UNMEASURED = "\x00"   # a row whose indent cannot be told; no request text contains it


def _command_as_drawn(command: str, barred: bool) -> Optional[str]:
    """The command as its rows must read, lines joined by `\\n`; None when the screen cannot
    show it faithfully. A barred command keeps each line's own indent (compared past the
    gutter). A plain one-line command sits at the dialog's text indent, so its own indent
    cannot be told: one that has any is None. Trailing white space never shows: None too."""
    lines = (command or "").replace("\r\n", "\n").split("\n")
    if any(l != l.rstrip(" ") for l in lines):
        return None
    text = "\n".join(lines).strip("\n")
    if not barred and ("\n" in text or text != text.lstrip(" ")):
        return None
    return text


def _as_drawn(text: str) -> str:
    """The request's text as the dialog draws it before wrapping: tabs as spaces, each line
    without the white space at its ends (the screen cannot show it), lines joined by `\\n`."""
    lines = [l.strip() for l in (text or "").replace("\t", " ").splitlines()]
    return "\n".join(lines).strip("\n")


def _spells(rows: list[str], text: str, width: int) -> bool:
    """These dialog rows draw exactly `text` (from `_as_drawn`). Within a row every character,
    white space included, must agree. Between rows the text must have a line break, or white
    space where the dialog wrapped a line, which counts only when the next row's first word
    would not have fitted on the row before. A break inside a word never counts."""
    pos = 0
    for i, row in enumerate(rows):
        if i:
            if text.startswith("\n", pos):
                pos += 1
            else:
                m = re.match(r" +", text[pos:])
                words = row.split()
                if not m or len(rows[i - 1]) + 1 + len(words[0] if words else "") <= width:
                    return False
                pos += m.end()
        if not text.startswith(row, pos):
            return False
        pos += len(row)
    return pos == len(text)


def _command_shown(prompt: ScreenPrompt, command: str, description: str) -> bool:
    """The dialog draws exactly this command, whole, and nothing else as command text. Every
    row between the title and the question is accounted for: the command (blank lines in it
    included), the request's own description drawn whole above or below it, blank rows, and
    after those only Claude Code's own reason for asking (REASON rows). The command's rows are
    all BAR when Claude Code would draw its bar (`_needs_bar`), else all PLAIN; the
    description's rows are PLAIN. So a barred row never passes for the description, and a
    plain row after a short plain command cannot be more of it (a two-line command is barred).
    Any other row means no match."""
    if _undrawable(command):
        return False
    cmd_kind = BAR if _needs_bar(command) else PLAIN
    cmd, desc = _command_as_drawn(command, cmd_kind == BAR), _as_drawn(description)
    rows, width, kind, starts = _region(prompt)
    if not cmd or not rows:
        return False
    n = len(rows)
    right = _right_edge(prompt)

    def text(i: int, j: int, want: str, how: str) -> bool:   # rows i..j-1 draw `want`, all `how`
        return i < j and all(k == how for k in kind[i:j]) and _spells(rows[i:j], want, width)

    def skip_blank(i: int) -> int:
        while i < n and not rows[i]:
            i += 1
        return i

    def only_reason(i: int) -> bool:                  # the rest is blank or Claude Code's reason
        return all(not rows[x] or kind[x] == REASON for x in range(i, n))

    def apart(i: int, j: int) -> bool:
        """Row `j` starts a new part after row `i` ends one, and is not row `i` soft-wrapped:
        a blank row between them, a bar on one and not the other, or row `j`'s first word
        would have fitted after row `i` inside the width the dialog is known to have."""
        if j > i + 1 or kind[i] != kind[j]:
            return True
        word = rows[j].split()[0] if rows[j].split() else ""
        return starts[i] is not None and starts[i] + _cols(rows[i]) + 1 + _cols(word) <= right

    if desc:                                          # description above the command
        for k in range(1, n):
            if text(0, k, desc, PLAIN):
                s = skip_blank(k)
                if s < n and apart(k - 1, s) and any(text(s, e, cmd, cmd_kind) and only_reason(e)
                                                     for e in range(s + 1, n + 1)):
                    return True
    for e in range(1, n + 1):                         # the command, then its description
        if not text(0, e, cmd, cmd_kind):
            continue
        a = skip_blank(e)
        if not desc:
            if only_reason(a):
                return True
            continue
        if a < n and apart(e - 1, a) and any(text(a, k, desc, PLAIN) and only_reason(k)
                                             for k in range(a + 1, n + 1)):
            return True
    return False


def _homes() -> list[str]:
    import os
    out = [os.environ.get("USERPROFILE") or "", os.environ.get("HOME") or ""]
    try:
        out.append(os.path.expanduser("~"))
    except Exception:  # pragma: no cover - defensive
        pass
    return [h for h in out if h and h != "~"]


def _same_path(a: str, b: str) -> bool:
    import posixpath
    return posixpath.normpath(_norm(a)) == posixpath.normpath(_norm(b))


def _path_shown(prompt: ScreenPrompt, path: str, cwd: str) -> bool:
    """The dialog draws this file, as far as it draws the path. The drawn path is the first row
    under the title, joined with the rows a wide path wraps onto, up to the first blank row or
    the frame round the preview (never a preview line). A full path must be the request's path;
    a relative one (a bare name too) must resolve to it against the session's folder, or `~`;
    with no folder known, only a bare name is compared, by name."""
    p = (path or "").strip().strip("'\"").replace("\\", "/").rstrip("/")
    name = p.rsplit("/", 1)[-1]
    rows, _width, _edge, _starts = _region(prompt)
    shown: list[str] = []
    for r in rows:
        if not r or not r.strip("╌─━═-_ "):
            break
        shown.append(r)
    drawn = "".join(shown).strip().strip("'\"").replace("\\", "/")
    if not name or not drawn:
        return False
    if "/" not in drawn and not (cwd and _is_abs(p)):
        return drawn.lower() == name.lower()
    if drawn.startswith("~/"):
        return any(_same_path(h.replace("\\", "/").rstrip("/") + drawn[1:], p) for h in _homes())
    if _is_abs(drawn):
        return _same_path(drawn, p)
    if _is_abs(p):
        return bool(cwd) and _same_path(cwd.replace("\\", "/").rstrip("/") + "/" + drawn, p)
    return _same_path(drawn, p)


def matches(prompt: ScreenPrompt, req: Request, shown_text: str = "") -> bool:
    """Is the dialog on screen the request the deck showed? Fails closed: any doubt is no.

    - known Bash/PowerShell: the dialog draws the whole command (white space ignored, since
      wrapping moves it; case kept), or a prefix of it ending in a cut mark, with nothing but
      blank lines or the request's own description next to it;
    - known file tools: the path as far as the dialog draws it agrees with the request's path,
      and it is not a command dialog;
    - other known tools: the tool's short name or its target is in the dialog;
    - a request known only from the screen (`shown_text`): the dialog reads exactly the same."""
    if prompt.kind != "permission":
        return False
    flat = _squash(prompt.text)
    if not req.known:
        return bool(shown_text) and _squash(shown_text) == flat
    t = (req.tool or "").lower()
    ti = req.tool_input or {}
    if t in SHELL_TOOLS:
        if "command" not in prompt.title.lower():
            return False
        return _command_shown(prompt, str(ti.get("command") or ""), str(ti.get("description") or ""))
    path = str(ti.get("file_path") or ti.get("notebook_path") or ti.get("path") or "")
    if path:
        return "command" not in prompt.title.lower() and _path_shown(prompt, path, req.cwd)
    for needle in (tool_label(req.tool), target(req.tool, ti, req.cwd)):
        if needle and _squash(needle)[:60] in flat:
            return True
    return False


# --------------------------------------------------------------------------- answering

PROMPT_CHANGED = "the prompt changed -- j to answer it there"
ANSWER_THERE = "j to answer it there"
ANSWER_IN_DESKTOP = "answer it in the Desktop app"
ANSWERED_ELSEWHERE = "already answered in the window"


def answer(target_pane: str, req: Request, allow: bool,
           capture: Callable[[str], str], press: Callable[[str, str], bool],
           sleep: Callable[[float], None] = lambda s: None,
           shown_text: str = "", settle: float = 0.6) -> tuple[bool, str]:
    """Answer one prompt in one window with one key, only after a fresh read shows it is still
    the same prompt. Never presses anything but the plain "Yes" or the "No" option's digit."""
    screen = capture(target_pane)
    if not screen or not screen.strip():
        return False, "could not read that window -- j to look at it"
    prompt = read_screen(screen)
    if prompt is None:
        return False, ANSWERED_ELSEWHERE
    if prompt.kind == "question" or req.tool.lower() in QUESTION_TOOLS:
        return False, f"that is a question, not a yes/no -- {ANSWER_THERE}"
    if not matches(prompt, req, shown_text):
        return False, PROMPT_CHANGED
    key = prompt.yes_key if allow else prompt.no_key
    if not key:
        return False, PROMPT_CHANGED
    press(target_pane, key)
    sleep(settle)
    after = read_screen(capture(target_pane))
    if after is not None and after.kind == "permission" and after.text == prompt.text:
        return False, "pressed it, but the prompt is still on screen -- j to look"
    return True, "allowed once" if allow else "denied; Claude will ask what to do instead"


def busy(screen: str) -> bool:
    """Claude is working (its spinner line says so), as opposed to waiting at the prompt."""
    tail = "\n".join((screen or "").splitlines()[-25:]).lower()
    return "esc to interrupt" in tail


# --------------------------------------------------------------------------- the full view


def full_text(req: Request, screen: Optional[ScreenPrompt], project: str, where: str,
              waited: str) -> str:
    """Everything `v` shows, word for word. The hook's record when there is one; otherwise the
    dialog exactly as the window draws it, and a plain note that the hook's record is missing."""
    lines: list[str] = []
    tool = req.tool or (screen.tool if screen else "") or "a tool"
    lines.append(f"Claude wants to use {tool_label(tool)} in {req.cwd or project or '?'}")
    lines.append("")
    if req.known:
        ti = dict(req.tool_input or {})
        said = ti.pop("description", None)
        t = (req.tool or "").lower()
        if t in SHELL_TOOLS:
            lines.extend("    " + l for l in str(ti.pop("command", "")).splitlines() or [""])
        elif "file_path" in ti:
            lines.append("    " + str(ti.pop("file_path")))
        rest = {k: v for k, v in ti.items()}
        if rest:
            lines.append("")
            for k, v in rest.items():
                if isinstance(v, str):
                    body = v.splitlines() or [""]
                    lines.append(f"  {k}:")
                    lines.extend("    " + l for l in body)
                else:
                    lines.append(f"  {k}:")
                    lines.extend("    " + l for l in json.dumps(v, indent=2, ensure_ascii=False).splitlines())
        if said:
            lines.append("")
            lines.append(f"Claude says: {said}")
    else:
        lines.append("Pantheon's PermissionRequest hook is not registered, so the exact request")
        lines.append("is not known; this is the prompt as the window shows it:")
        lines.append("")
        if screen is not None:
            lines.extend("    " + l for l in screen.text.splitlines())
        else:
            lines.append("    " + (req.message or "Claude needs your permission"))
    lines.append("")
    lines.append(f"waiting {waited} · permission mode {req.mode or '?'} · {where}")
    return "\n".join(lines)

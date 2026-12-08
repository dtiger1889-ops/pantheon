"""Plain-English chips for tool calls: one sentence per call, named by its first meaningful step.

Wording rules ported from codevibez (MIT licence, https://github.com/leonhong18/codevibez,
`engine/src/rules/*.ts` and `engine/src/bash.ts`, engine 0.2.3). This is a Python restatement of
its rules, not a copy of its code. Where this port differs on purpose:
- one voice: file names stay in the sentence (`Reading notes.md`), shell steps use the plain
  sentences;
- the warning mark (`glyphs.UNICODE["attention"]`, R6) marks only a guaranteed loss, so a
  permission change (`chmod`) gets a plain sentence and no mark, and `git branch -d` (refuses an
  unmerged branch) is not flagged, only `-D`;
- a commit is "saving the work to git", never "a checkpoint" (a word many projects already use for a status file);
- `bash -c`, `ssh host '...'` and `powershell -Command` are read through to the command they run;
  tmux, PowerShell cmdlets, `claude` and `codex` have their own sentences.

`tool_sentence(name, input)` is the only entry point; `transcript.chip_summary` caps it to CHIP_CHARS.
"""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urlparse

from .. import glyphs

WARN = glyphs.UNICODE["attention"]


def for_mode(chip: str, mode: str = "unicode") -> str:
    """The chip as it is drawn in `mode`: the leading warning mark becomes the mode's own
    `attention` glyph (`!` in ASCII mode), the way every other glyph goes through `glyphs.table`."""
    if chip.startswith(WARN):
        return glyphs.table(mode)["attention"] + chip[len(WARN):]
    return chip

# ------------------------------------------------------------------------------- small helpers


def _base(path) -> str:
    """Last part of a path, for a sentence (`C:/x/proj/notes.md` -> `notes.md`).
    Empty when the name is only known at run time (`$f`, `` `cmd` ``)."""
    text = str(path or "").strip().strip("'\"").replace("\\", "/").rstrip("/")
    name = text.split("/")[-1] if text else ""
    return "" if re.search(r"[$`]", name) else name


def _named(verb: str, path, fallback: str) -> str:
    name = _base(path)
    return f"{verb} {name}" if name else fallback


def _host(url: str) -> str:
    url = (url or "").strip().strip("'\"")
    return urlparse(url).netloc or url


def _first_str(input_: dict) -> str:
    for value in (input_ or {}).values():
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return ""


def _searching(pattern: str, bar: str) -> str:
    """`Searching for 'a', 'b' or 'c'` -- a regex alternation read as a list of words."""
    parts = [p for p in _top_level_split(pattern, bar) if p] if pattern else []
    if not parts:
        return "Searching through the files"
    if len(parts) == 1:
        return f"Searching for '{parts[0]}'"
    quoted = [f"'{p}'" for p in parts]
    return f"Searching for {', '.join(quoted[:-1])} or {quoted[-1]}"


def _top_level_split(pattern: str, bar: str) -> list:
    """Split a regex on its alternation bar, but never inside a group or a `[...]` class."""
    opens, closes = ("\\(", "\\)") if bar == "\\|" else ("(", ")")
    parts, depth, start, i, in_class = [], 0, 0, 0, False
    while i < len(pattern):
        if bar == "|" and pattern[i] == "\\":
            i += 2
            continue
        if pattern[i] == "[" and not in_class:
            in_class = True
        elif pattern[i] == "]" and in_class:
            in_class = False
        elif not in_class and pattern.startswith(opens, i):
            depth += 1
        elif not in_class and pattern.startswith(closes, i):
            depth = max(0, depth - 1)
        elif not in_class and depth == 0 and pattern.startswith(bar, i):
            parts.append(pattern[start:i])
            start = i + len(bar)
            i = start
            continue
        i += 1
    parts.append(pattern[start:])
    return parts


def _steps(n: int) -> str:
    return f"(+{n} more step{'' if n == 1 else 's'})"


# ------------------------------------------------------------------------------- non-shell tools

_FIXED = {
    "TodoWrite": "Updating its to-do list",
    "ToolSearch": "Loading extra tools",
    "AskUserQuestion": "Asking you a question",
    "ExitPlanMode": "Showing you its plan",
    "EnterPlanMode": "Starting to plan",
    "SendMessage": "Sending a message",
    "SubagentHandback": "Handing its report back",
    "LS": "Listing files",
    "KillShell": "Stopping a background job",
    "TaskStop": "Stopping a background job",
    "BashOutput": "Checking on a background job",
    "TaskOutput": "Checking on a background job",
    "Monitor": "Watching for something to finish",
    "ScheduleWakeup": "Setting itself a reminder to check back",
    "ListMcpResourcesTool": "Looking at a connector's resources",
    "ReadMcpResourceTool": "Reading a connector's resource",
}


def tool_sentence(name: str, input_: Optional[dict]) -> str:
    """One plain sentence for a tool call (uncapped; the chip caps it)."""
    input_ = input_ if isinstance(input_, dict) else {}
    name = name or ""

    if name == "Bash":
        return shell_sentence(str(input_.get("command") or ""))
    if name == "PowerShell":  # its escape is the backtick, so a backslash is only a path separator
        return shell_sentence(str(input_.get("command") or "").replace("\\", "/"))
    if name == "Read":
        return f"Reading {_base(_file(input_)) or 'a file'}"
    if name in ("Edit", "MultiEdit", "NotebookEdit"):
        return f"Updating {_base(_file(input_)) or 'a file'}"
    if name == "Write":
        return f"Writing {_base(_file(input_)) or 'a file'}"
    if name == "Grep":
        where = _base(input_.get("path")) if input_.get("path") else ""
        said = _searching(str(input_.get("pattern") or ""), "|")
        return f"{said} in {where}" if where else said
    if name == "Glob":
        return f"Finding files matching {input_.get('pattern') or 'a pattern'}"
    if name in ("Agent", "Task"):
        job = " ".join(str(input_.get("description") or "").split())
        return f"Starting a helper: {job}" if job else "Starting a helper"
    if name == "Skill":
        skill = input_.get("skill")
        return f"Using the {skill} skill" if skill else "Using a skill"
    if name == "WebFetch":
        host = _host(str(input_.get("url") or ""))
        return f"Reading a web page on {host}" if host else "Reading a web page"
    if name == "WebSearch":
        query = input_.get("query")
        return f"Searching the web for '{query}'" if query else "Searching the web"
    if name in _FIXED:
        return _FIXED[name]
    if name.startswith("mcp__"):
        parts = name.split("__")
        if len(parts) >= 3:
            server = re.sub(r"^claude_ai_", "", parts[1]).replace("_", " ")
            tool = "__".join(parts[2:]).replace("_", " ")
            first = _first_str(input_)
            return f"Using {server}: {tool}" + (f" ({first})" if first else "")
    first = _first_str(input_)
    return f"Using {name or 'a tool'}" + (f" ({first})" if first else "")


def _file(input_: dict) -> str:
    for key in ("file_path", "notebook_path", "path"):
        value = input_.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


# ------------------------------------------------------------------------------- shell parsing

_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_SPLIT_OPS = {"&&", "||", ";", "|", "&", "|&", ";;"}
_PIPES = {"|", "|&"}
_OUT_OPS = {">", ">>", ">|", "&>", "&>>", ">&"}
_IN_OPS = {"<", "<<", "<<<", "<&", "<>"}
_NULL_SINK = re.compile(r"^(/dev/(null|zero|stdout|stderr|tty|fd/\d+)|\$null|nul)$", re.I)
_SCRATCH = re.compile(r"^(?:~?/?(?:private/)?|\./|\.)tmp/|^/(?:private/)?var/folders/|^/dev/shm/"
                      r"|^\$\{?(?!(?:HOME|PWD|OLDPWD)\b)[A-Za-z_][A-Za-z0-9_]*\}?(?:/|$)|^(?:\$\(|`)\s*mktemp\b")
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_FLOW = {"do", "then", "else", "elif", "if", "!", "{", "}", "(", ")", "until", "while",
         "switch", "foreach", "try", "catch", "finally", "elseif"}  # the last six: PowerShell


class _Seg:
    __slots__ = ("words", "piped", "outs", "inputs")

    def __init__(self, words, piped, outs, inputs):
        self.words, self.piped, self.outs, self.inputs = words, piped, outs, inputs


def _strip_heredocs(command: str) -> str:
    lines, out, i = command.splitlines(), [], 0
    while i < len(lines):
        line = lines[i]
        i += 1
        tags = [] if "<<<" in line else [m.group(2) for m in _HEREDOC.finditer(line)]
        if tags:
            line = _HEREDOC.sub(" ", line)
            for tag in tags:
                while i < len(lines) and lines[i].strip() != tag:
                    i += 1
                i += 1
        out.append(line)
    return "\n".join(out)


def _flatten(text: str) -> str:
    """Unquoted newlines become `;`, line continuations a space, `# comments` go."""
    buf, quote, i = [], None, 0
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'" and i + 1 < len(text):
            buf.append(" " if text[i + 1] == "\n" else text[i:i + 2])
            i += 2
            continue
        if quote:
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or text[i - 1] in " \t\n;&|("):
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        elif c == "\n":
            c = ";"
        buf.append(c)
        i += 1
    return "".join(buf)


_OPS = sorted((">>", "&>>", "&>", ">&", ">|", "<<<", "<<", "<&", "<>", "&&", "||", "|&", ";;",
               ">", "<", "|", "&", ";"), key=len, reverse=True)


def _closing(text: str, i: int) -> int:
    """Index just past the `)` that closes the `$(` whose `$` is at `i`."""
    depth, quote, j = 0, None, i + 1
    while j < len(text):
        c = text[j]
        if quote:
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return len(text)


def _tokens(text: str) -> list:
    """`(text, is_operator)` pairs. Quotes come off words and escapes are undone; an operator
    character inside quotes stays part of a word, and `2>` is one operator (the 2 is its stream)."""
    toks, buf, in_word, i, n = [], [], False, 0, len(text)

    def end_word():
        nonlocal buf, in_word
        if in_word:
            word = "".join(buf)
            toks.append((word, word in ("{", "}")))
        buf, in_word = [], False

    while i < n:
        c = text[i]
        if c in " \t\r\n":
            end_word()
            i += 1
        elif c == "\\" and i + 1 < n:
            buf.append(text[i + 1])
            in_word, i = True, i + 2
        elif c == "'":
            j = text.find("'", i + 1)
            j = n if j < 0 else j
            buf.append(text[i + 1:j])
            in_word, i = True, j + 1
        elif c == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n and text[i + 1] in '"\\$`':
                    buf.append(text[i + 1])
                    i += 2
                elif text.startswith("$(", i):
                    j = _closing(text, i)
                    buf.append(text[i:j])
                    i = j
                else:
                    buf.append(text[i])
                    i += 1
            in_word, i = True, i + 1
        elif text.startswith("$(", i):
            j = _closing(text, i)
            buf.append(text[i:j])
            in_word, i = True, j
        elif c in ";&|<>":
            op = next(o for o in _OPS if text.startswith(o, i))
            word = "".join(buf)
            if in_word and op[0] in "<>" and word.isdigit():
                buf, in_word = [], False
                toks.append((word + op, True))
            else:
                end_word()
                toks.append((op, True))
            i += len(op)
        else:
            buf.append(c)
            in_word, i = True, i + 1
    end_word()
    return toks


def _segments(command: str) -> list:
    """The command as steps, in order; each knows if it reads a pipe and where its output goes."""
    segs, cur, piped = [], [], False
    for tok, is_op in _tokens(_flatten(_strip_heredocs(command))):
        if is_op and (tok in _SPLIT_OPS or tok in ("{", "}")):
            if cur:
                segs.append(_segment(cur, piped))
            cur, piped = [], tok in _PIPES
            continue
        cur.append((tok, is_op))
    if cur:
        segs.append(_segment(cur, piped))
    return [s for s in segs if s.words or s.outs]


def _segment(raw: list, piped: bool) -> _Seg:
    words, outs, inputs, i = [], [], [], 0
    while i < len(raw):
        tok, is_op = raw[i]
        if not is_op:
            words.append(tok)
            i += 1
            continue
        target = raw[i + 1][0] if i + 1 < len(raw) and not raw[i + 1][1] else ""
        i += 2 if target else 1
        m = re.fullmatch(r"(\d*)(.+)", tok)
        stream, op = m.group(1), m.group(2)
        if op in _OUT_OPS:
            if op == ">&" and (target.isdigit() or target == "-"):
                continue  # `2>&1`: one stream joins another, nothing is written
            fd = stream or ("&" if op.startswith("&") else "1")
            outs.append((fd, target, op.endswith(">>")))
        elif op == "<" and target:
            inputs.append(target)
    return _Seg(words, piped, outs, inputs)


def _exe(word: str) -> str:
    """`/c/x/.venv/bin/python3.12.exe` -> `python`; `./run.sh` keeps its `./`."""
    w = word.strip("()")
    if ("/" in w or "\\" in w) and not w.startswith("./"):
        w = w.replace("\\", "/").rstrip("/").split("/")[-1]
    w = re.sub(r"\.(exe|cmd|bat)$", "", w, flags=re.I)
    if re.fullmatch(r"python\d*(\.\d+)?|py", w, flags=re.I):
        return "python"
    return w


def _norm(raw: list) -> list:
    """The words that say what a step runs: no env prefix, wrapper, shell keyword or path."""
    argv = list(raw)
    after_keyword = False
    while argv:
        w = argv[0]
        if after_keyword and w.startswith("("):  # PowerShell `if (...)`, `foreach ($f in $x)`
            close = next((i for i, a in enumerate(argv) if a.endswith(")")), len(argv) - 1)
            argv, after_keyword = argv[close + 1:], False
        elif w in _FLOW:
            argv.pop(0)
            after_keyword = True
        elif _ASSIGN.match(w) or (w.endswith(")") and "(" not in w and len(argv) > 1):
            argv.pop(0)  # a variable, or a `case` pattern such as `*x*)` before its command
            after_keyword = False
        elif argv[0] == "case":
            argv = argv[argv.index("in") + 1:] if "in" in argv else []
        else:
            break
    if argv and re.match(r"^\$[\w:{}]+$", argv[0]) and len(argv) > 1 and argv[1].startswith("="):
        return []  # PowerShell `$p = ...` sets a variable; it is not a step
    if argv and re.match(r"^\$[\w:{}]+=", argv[0]):
        return []
    while argv:
        first = _exe(argv[0])
        if first == "timeout":  # `timeout [-k 10s] [-s KILL] 1800 cmd ...`
            argv = argv[1:]
            while argv and argv[0].startswith("-"):
                argv = argv[2:] if argv[0] in ("-k", "-s", "--kill-after", "--signal") else argv[1:]
            argv = argv[1:]
        elif first in ("time", "nice", "sudo", "nohup", "exec", "winpty"):
            argv = argv[1:]
        elif first == "env" and len(argv) > 1 and not argv[1].startswith("-"):
            argv = argv[1:]
            while argv and _ASSIGN.match(argv[0]):
                argv.pop(0)
        else:
            break
    if not argv:
        return argv
    argv[0] = _exe(argv[0])
    if argv[0] == "git":
        while len(argv) > 2 and argv[1] in ("-C", "-c"):
            del argv[1:3]
    if argv[0] == "python" and argv[1:3] == ["-m", "pip"]:
        argv = ["pip"] + argv[3:]
    return argv


def _positional(argv: list, start: int = 1) -> list:
    return [a for a in argv[start:] if a and not a.startswith("-")]


def _nested(argv: list) -> Optional[str]:
    """The command a wrapper runs: `bash -c '...'`, `ssh host '...'`, `powershell -Command ...`."""
    exe = argv[0].lower() if argv else ""
    if exe in ("sh", "bash", "zsh", "dash", "ksh"):
        for i, a in enumerate(argv[1:], start=1):
            if re.fullmatch(r"-[a-z]*c[a-z]*", a) and i + 1 < len(argv):
                return argv[i + 1]
    if exe in ("powershell", "pwsh"):
        for i, a in enumerate(argv[1:], start=1):
            if a.lower() in ("-command", "-c") and i + 1 < len(argv):
                return " ".join(argv[i + 1:])
    if exe == "ssh":
        rest, i = argv[1:], 0
        while i < len(rest) and rest[i].startswith("-"):
            i += 2 if re.fullmatch(r"-[bcDEeFIiJLlmOopQRSWw]", rest[i]) else 1
        if len(rest) > i + 1:
            return " ".join(rest[i + 1:])
    return None


# ------------------------------------------------------------------------------- danger (guaranteed loss)

_SEVERITY = ["discard-worktree", "empty", "empty-read", "overwrite", "delete", "delete-untracked",
             "discard-changes", "overwrite-history", "drop-data"]
_DELETERS = {"rm", "unlink", "shred", "rimraf", "remove-item", "ri", "del", "erase"}
_DB_CLIENTS = {"psql", "mysql", "mariadb", "sqlite3", "duckdb", "clickhouse-client", "mongosh", "mongo"}
_DROP_SQL = re.compile(r"\b(?:drop\s+(table|database|schema|collection|view)|truncate(?:\s+table)?)"
                       r"\s+(?:if\s+exists\s+)?([A-Za-z0-9_.\"`$-]+)", re.I)


def _targets(names: list) -> str:
    shown = []
    for n in names:
        n = n.strip("'\"")
        shown.append("everything in this folder" if n in ("*", "./*", ".", "./") else _base(n) or n)
    return ", ".join(shown)


def _seg_hits(seg: _Seg, depth: int) -> list:
    hits = []
    argv = _norm(seg.words)
    if not argv and not seg.outs:
        return hits
    inner = _nested(argv) if argv else None
    if inner and depth < 6:
        hits += _hits(inner, depth + 1)
    exe = argv[0].lower() if argv else ""
    if exe in _DELETERS:
        targets = [a for a in argv[1:] if a and not a.startswith("-")]
        flags = [a for a in argv[1:] if a.startswith("-")]
        if exe in ("remove-item", "ri", "del", "erase"):
            recursive = any(f.lower().startswith("-rec") for f in flags)
        else:
            recursive = (exe == "rimraf" or any(re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*|--recursive", f) for f in flags)
                         or any(t.endswith("/") for t in targets))
        hits.append(("delete", _targets(targets) or "files", recursive))
    if "xargs" in [w.lower() for w in argv]:
        after = argv[[w.lower() for w in argv].index("xargs") + 1:]
        if any(_exe(a) == "rm" for a in after):
            hits.append(("delete", "the files it just listed", False))
    if exe == "find" and ("-delete" in argv or any(
            a in ("-exec", "-execdir") and any(_exe(b) == "rm" for b in argv[i + 1:]) for i, a in enumerate(argv))):
        root = argv[1] if len(argv) > 1 and not argv[1].startswith("-") else "."
        where = "in this folder" if root in (".", "./") else f"inside '{_base(root) or root}'"
        hits.append(("delete", f"matching files {where}", False))
    if exe == "truncate" and _empties(argv) and not _SCRATCH.search(argv[-1]):
        hits.append(("empty", _base(argv[-1]) or "a file", False))
    if exe == "dd":
        out = next((a[3:] for a in argv if a.startswith("of=")), None)
        if out is not None:
            hits.append(("overwrite", _base(out) or "a file or device", False))
    if exe == "dropdb":
        hits.append(("drop-data", (_positional(argv) or ["a database"])[-1], False))
    if exe == "redis-cli" and any(re.fullmatch(r"flush(all|db)", a, re.I) for a in argv):
        hits.append(("drop-data", "everything stored in Redis", False))
    if exe == "prisma" and (argv[1:3] == ["migrate", "reset"] or (argv[1:3] == ["db", "push"] and "--force-reset" in argv)):
        hits.append(("drop-data", "the project's database", False))
    if exe in _DB_CLIENTS:
        for a in argv[1:]:
            m = _DROP_SQL.search(a)
            if m:
                hits.append(("drop-data", f"{(m.group(1) or 'table').lower()} {m.group(2)}".strip(), False))
                break
    writes_nothing = not argv or argv in ([":"], ["true"], ["cat", "/dev/null"])
    if writes_nothing:
        for fd, target, append in seg.outs:
            if not append and not _SCRATCH.search(target) and not _NULL_SINK.match(target):
                hits.append(("empty", _base(target) or "a file", False))
    if exe == "git" and len(argv) > 1:
        sub, args = argv[1], argv[2:]
        pos = _positional(argv, 2)
        if sub == "push" and (any(a in ("--force", "--force-with-lease") or re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*", a) for a in args)
                              or any(a.startswith("+") for a in args)):
            hits.append(("overwrite-history", " ".join(pos) or "remote", False))
        if sub == "reset" and "--hard" in args:
            hits.append(("discard-changes", pos[0] if pos else "HEAD", False))
        if sub == "clean" and any(a == "--force" or re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*", a) for a in args):
            hits.append(("delete-untracked", "", False))
        if sub == "checkout" and not any(a in ("-b", "-B", "--track", "--orphan") for a in args):
            paths = args[args.index("--") + 1:] if "--" in args else [p for p in pos if p == "." or re.search(r"\.\w+$", p)]
            if paths:
                hits.append(("discard-worktree", _targets(paths), False))
        if sub == "restore":
            staged_only = any(a in ("--staged", "-S") for a in args) and not any(a in ("--worktree", "-W") for a in args)
            if not staged_only:
                hits.append(("discard-worktree", _targets(pos) or "the project", False))
        if sub == "branch" and "-D" in args:
            hits.append(("delete", f"branch {', '.join(pos)}".strip(), False))
        if sub == "stash" and pos[:1] and pos[0] in ("drop", "clear"):
            hits.append(("delete", "the edits set aside", False))
        if sub == "worktree" and pos[:1] == ["remove"] and any(a in ("--force", "-f") for a in args):
            hits.append(("delete", _targets(pos[1:2]) or "a working copy", True))
    return hits


def _empties(argv: list) -> bool:
    return any(a in ("-s0", "--size=0") or (a in ("-s", "--size") and i + 1 < len(argv) and argv[i + 1] == "0")
               for i, a in enumerate(argv))


def _hits(command: str, depth: int = 0) -> list:
    segs = _segments(command)
    hits = []
    for seg in segs:
        hits += _seg_hits(seg, depth)
    # `sort f > f`: the shell empties f before anything in the pipeline reads it.
    pipeline: list = []
    for seg in segs + [None]:
        if seg is None or (not seg.piped and pipeline):
            reads = set()
            for s in pipeline:
                reads.update(s.inputs)
                argv = _norm(s.words)
                if argv and argv[0] not in ("echo", "printf", "tee"):
                    reads.update(a for a in argv[1:] if not a.startswith("-"))
            for s in pipeline:
                for fd, target, append in s.outs:
                    if not append and target in reads and not _NULL_SINK.match(target):
                        hits.append(("empty-read", _base(target) or "a file", False))
            pipeline = []
        if seg is not None:
            pipeline.append(seg)
    return hits


def _danger_sentence(reason: str, target: str, recursive: bool) -> str:
    if reason == "delete" and target.startswith("$"):
        return "Deleting a folder and everything inside it" if recursive else "Deleting a file"
    if reason == "delete":
        phrase =target.startswith(("branch ", "the ", "matching ", "everything ")) or target == "files"
        named = target if phrase else f"'{target}'"
        return f"Deleting {named} and everything inside it" if recursive else f"Deleting {named}"
    if reason == "delete-untracked":
        return "Permanently deleting files git is not tracking"
    if reason == "overwrite-history":
        return "Replacing the online copy of this work; older versions there are lost"
    if reason == "empty":
        return f"Emptying '{target}'"
    if reason == "empty-read":
        return f"Emptying '{target}' before it is read, so what was in it is lost"
    if reason == "overwrite":
        return f"Writing over '{target}'; anything already in it is lost"
    if reason == "drop-data":
        return f"Permanently erasing stored data ({target})"
    if reason == "discard-worktree":
        return f"Throwing away unsaved edits in {target}"
    back = re.fullmatch(r"HEAD~(\d+)", target)
    if target in ("HEAD", "HEAD~0") or (back and int(back.group(1)) == 0):
        return "Throwing away every unsaved edit in the project"
    if back:
        n = int(back.group(1))
        saved = "the last saved commit" if n == 1 else f"the last {n} saved commits"
        return f"Throwing away {saved} and any unsaved edits"
    return f"Throwing away unsaved edits and moving the work to {target}"


def danger(command: str) -> Optional[str]:
    """The sentence for the worst guaranteed loss in a shell command, or None."""
    hits = _hits(command)
    if not hits:
        return None
    worst = max(hits, key=lambda h: _SEVERITY.index(h[0]))
    return _danger_sentence(*worst)


# ------------------------------------------------------------------------------- step sentences

_TEST_BINS = {"pytest", "vitest", "jest", "mocha", "playwright"}
_PKG = {"npm", "pnpm", "yarn", "bun"}
_NAV = {"cd", "pushd", "popd", "export", "set", "unset", "source", ".", "set-location", "sl",
        "push-location", "pop-location", "true", ":", "set-strictmode", "fi", "done", "esac",
        "case", "exit", "return", "break", "continue", "wait", "shopt", "trap"}
_NPM_TASKS = {"lint": "Checking the code for mistakes", "typecheck": "Checking the code for mistakes",
              "type-check": "Checking the code for mistakes", "format": "Tidying the code's layout",
              "dev": "Starting the app", "start": "Starting the app", "serve": "Starting the app",
              "preview": "Starting the app"}
_HELPERS = {"tsc": "Checking the code for mistakes", "eslint": "Checking the code for mistakes",
            "prettier": "Tidying the code's layout", "vite": "Starting the app", "ruff": "Checking the code for mistakes",
            "mypy": "Checking the code for mistakes", "black": "Tidying the code's layout"}
_VERSION_FLAGS = {"--version", "-v", "-V", "-version", "version"}

# (stem, tier): tier "read" | "action" | "filler" (never names a chain) | "generic" (unknown) | "skip"


def _test_runner(argv: list) -> Optional[str]:
    cmd, sub = argv[0], (argv[1] if len(argv) > 1 else "")
    third = argv[2] if len(argv) > 2 else ""
    if cmd in _TEST_BINS:
        return cmd
    if cmd == "npx" and sub in _TEST_BINS:
        return sub
    if cmd in ("cargo", "go", "deno", "swift") and sub == "test":
        return cmd
    if cmd == "node" and "--test" in argv:
        return "node"
    if cmd == "python" and sub == "-m" and third in ("pytest", "unittest"):
        return third
    if cmd in _PKG and (sub == "test" or (sub == "run" and re.match(r"^(test|e2e)([:-]|$)", third))):
        return cmd
    if cmd == "make" and sub in ("test", "check"):
        return "make"
    return None


def _git(argv: list) -> tuple:
    sub = argv[1] if len(argv) > 1 else ""
    pos = _positional(argv, 2)
    if sub in ("--version", "version"):
        return "Checking which version of git is installed", "read"
    if sub in ("status", "diff"):
        return "Checking what has changed", "read"
    if sub in ("log", "show", "shortlog", "reflog", "blame"):
        return "Looking back at saved work", "read"
    if sub in ("grep", "ls-files", "rev-parse", "remote", "describe", "config", "check-ignore", "ls-remote",
               "rev-list", "merge-base", "cat-file", "for-each-ref", "show-ref", "name-rev", "check-attr") or \
            (sub in ("tag", "branch") and not pos) or (sub == "stash" and pos[:1] == ["list"]) or \
            (sub == "worktree" and pos[:1] == ["list"]):
        return "Checking the state of the work", "read"
    if sub == "add":
        return "Getting changes ready to save", "filler"
    if sub == "commit":
        return "Saving the work to git", "action"
    if sub == "push" and ("--delete" in argv or "-d" in argv or any(p.startswith(":") for p in pos)):
        gone = [p.lstrip(":") for p in pos[1:]]
        return (f"Deleting the online branch {', '.join(gone)}" if gone else "Deleting an online branch"), "action"
    if sub == "push":
        return "Uploading the saved work", "action"
    if sub in ("pull", "fetch"):
        return "Bringing in the latest shared work", "action"
    if sub == "merge":
        return "Combining two lines of work", "action"
    if sub == "rebase":
        return "Replaying the work on top of another branch", "action"
    if sub == "cherry-pick":
        return "Copying a saved change from another branch", "action"
    if sub == "stash":
        if pos[:1] and pos[0] in ("pop", "apply"):
            return "Bringing back edits that were set aside", "action"
        return "Setting unsaved edits aside for later", "action"
    if sub == "worktree" and pos[:1] == ["add"]:
        return "Making a separate working copy", "action"
    if (sub == "checkout" and ("-b" in argv or "-B" in argv)) or (sub == "switch" and "-c" in argv):
        flag = "-b" if "-b" in argv else "-B" if "-B" in argv else "-c"
        idx = argv.index(flag)
        branch = argv[idx + 1] if idx + 1 < len(argv) else ""
        return (f"Starting a new branch, {branch}" if branch else "Starting a new branch"), "action"
    if sub == "branch" and any(a in ("-d", "--delete") for a in argv):
        return f"Deleting branch {', '.join(pos)}".strip(), "action"
    if sub == "branch" and not any(a.startswith("-") for a in argv[2:]):
        return f"Starting a new branch, {pos[0]}", "action"
    if sub == "restore" and any(a in ("--staged", "-S") for a in argv):
        return f"Taking {_targets(pos) or 'changes'} out of the next save", "action"
    if sub in ("checkout", "switch"):
        return f"Switching to {pos[0] if pos else 'another branch'}", "action"
    if sub == "clone":
        return "Copying a project down from online", "action"
    return "Working with git", "action"


def _tmux(argv: list) -> tuple:
    sub = argv[1] if len(argv) > 1 else ""
    if sub in ("capture-pane", "capturep"):
        return "Reading what a terminal window shows", "read"
    if sub in ("send-keys", "send", "paste-buffer"):
        return "Typing into a terminal window", "action"
    if sub in ("new-window", "neww", "new-session", "new", "split-window", "splitw"):
        return "Opening a terminal window", "action"
    if sub.startswith("kill-"):
        return "Closing a terminal window", "action"
    if sub.startswith(("list-", "ls", "display", "show-", "has-session")):
        return "Checking the terminal windows", "read"
    return "Working with tmux", "action"


def _stops_programs(low: str) -> bool:
    """`kill` and its by-name cousins, plus the Windows forms."""
    return low == "kill" or low.endswith("kill") or low.startswith("kill") or low == "stop-process"


def _classify(argv: list) -> tuple:
    if not argv:
        return "", "skip"
    cmd = argv[0]
    low = cmd.lower()
    sub = argv[1] if len(argv) > 1 else ""
    third = argv[2] if len(argv) > 2 else ""
    args = argv[1:]
    pos = _positional(argv)

    if low in _NAV or re.fullmatch(r"-?\d+(\.\d+)?|default", low):
        return "", "skip"  # also a PowerShell `switch` label (`0 { ... }`, `default { ... }`)
    if re.match(r"^\[[\w.]+\]::", cmd):
        return "Doing a quick calculation", "noise"  # PowerShell `[math]::Round(...)`
    inner = _nested(argv)
    if inner is not None:
        stem, _facts, tier = _pick(inner)
        return (stem, tier) if stem else ("Running a command", "action")
    if low == "ssh":
        host = pos[0] if pos else "another computer"
        return f"Connecting to {host}", "action"
    runner = _test_runner(argv)
    if runner:
        return f"Running the tests ({runner})", "action"
    if args and all(a in _VERSION_FLAGS for a in args):
        return f"Checking which version of {cmd} is installed", "read"

    # installs, removals, builds
    if (cmd in ("pip", "pip3", "poetry", "brew", "gem", "cargo", "apt", "apt-get", "winget", "choco", "scoop")
            and sub in ("install", "add")) or \
            (cmd == "uv" and sub in ("sync", "add", "pip")) or (cmd in _PKG and sub in ("install", "i", "add", "ci")) or \
            (cmd == "pacman" and re.fullmatch(r"-S[a-z]*", sub) and "s" not in sub[2:]):
        names = ", ".join(_positional(argv, 2))
        return (f"Installing {names}" if names else "Installing what the project needs"), "action"
    if cmd in _PKG and sub in ("remove", "uninstall", "rm") or (cmd in ("pip", "pip3") and sub == "uninstall"):
        names = ", ".join(_positional(argv, 2))
        return (f"Removing {names} from the project" if names else "Removing a package"), "action"
    if cmd == "tsc" or (cmd in ("cargo", "go", "swift") and sub == "build") or cmd == "xcodebuild" or \
            (cmd == "make" and sub in ("", "build", "all")) or (cmd in _PKG and (sub == "build" or (sub == "run" and third == "build"))) or \
            (cmd == "docker" and sub == "build"):
        return "Building the project", "action"

    # reading and looking around
    if low in ("grep", "rg", "select-string", "sls", "findstr"):
        term = pos[0] if pos else ""
        either = low == "rg" or any(a in ("-E", "--extended-regexp") or re.fullmatch(r"-[a-zA-Z]*E[a-zA-Z]*", a) for a in args)
        return _searching(term, "|" if either else "\\|"), "read"
    if low in ("ls", "dir", "get-childitem", "gci", "tree"):
        name = _base(pos[0]) if pos else ""
        if name and re.search(r"[^.]\.\w{1,6}$", name):
            return f"Looking at {name}", "read"
        return (f"Listing files in {name}" if name else "Listing files"), "read"
    if low in ("cat", "head", "tail", "less", "more", "bat", "get-content", "gc", "type"):
        files = [p for p in pos if not re.fullmatch(r"\d+", p)]
        first = files[0] if files else ""
        if low == "tail" and "-f" in args:
            name = _base(first)
            return (f"Watching {name} as it grows" if name else "Watching a log as it grows"), "read"
        return _named("Reading", first, "Looking at existing files"), "read"
    if low == "find":
        name = next((argv[i + 1] for i, a in enumerate(argv[:-1]) if a in ("-name", "-iname")), None)
        return (f"Looking for files named '{name}'" if name else "Looking for files"), "read"
    if low in ("echo", "printf", "write-output", "write-host"):
        return ("Checking the computer's settings" if any("$" in a for a in args) else "Showing a message"), "noise"
    if low == "pwd" or low == "get-location":
        return "Checking which folder it is working in", "read"
    if low == "wc":
        return _named("Counting what is in", pos[-1] if pos else "", "Counting what is in a file"), "read"
    if low == "sed" and any(a.startswith("-i") for a in args):
        return _named("Changing text inside", pos[-1] if len(pos) > 1 else "", "Changing text inside a file"), "action"
    if low in ("sed", "awk", "cut", "sort", "uniq", "tr", "xargs", "column", "nl", "base64", "iconv", "fold",
               "select-object", "where-object", "sort-object", "measure-object", "format-table", "format-list",
               "out-string", "convertfrom-json", "convertto-json", "foreach-object", "group-object"):
        return "Reading through a file's contents", "read"
    if low in ("jq", "yq"):
        return "Pulling details out of a data file", "read"
    if low in ("diff", "cmp", "compare-object"):
        return "Comparing two files", "read"
    if low in ("test", "[", "[[", "test-path"):
        return "Checking whether something is there", "read"
    if low in ("which", "type", "whereis", "realpath", "where", "get-command") or (low == "command" and sub == "-v"):
        return "Checking where something is on the computer", "read"
    if low in ("env", "printenv"):
        return "Checking the computer's settings", "read"
    if low in ("ps", "lsof", "pgrep", "top", "tasklist", "get-process", "get-ciminstance", "netstat"):
        return "Checking which programs are running", "read"
    if low in ("date", "uname", "whoami", "hostname", "id", "uptime", "nproc", "free", "get-date", "systeminfo"):
        return "Checking details about the computer", "read"
    if low in ("du", "df"):
        return "Checking how much space things take up", "read"
    if low in ("file", "stat", "get-item", "get-itemproperty"):
        return "Looking at a file's details", "read"
    if low in ("ping", "dig", "nslookup", "test-netconnection"):
        return "Checking the internet connection", "read"
    if low == "clear":
        return "Clearing the screen", "read"
    if low in ("psql", "sqlite3", "mysql", "redis-cli", "mongosh", "duckdb"):
        return "Looking at the database", "read"

    if low == "git":
        return _git(argv)
    if low == "tmux":
        return _tmux(argv)
    if low == "sleep" or low == "start-sleep":
        return "Waiting a moment", "filler"

    # file changes
    first = pos[0] if pos else ""
    if low in ("mkdir", "md"):
        return _named("Creating folder", first, "Creating a folder"), "action"
    if low == "rmdir":
        return _named("Removing the empty folder", first, "Removing an empty folder"), "action"
    if low in ("touch", "new-item", "ni"):
        return _named("Creating", first, "Creating a file"), "action"
    if low in ("cp", "copy-item", "copy"):
        return _named("Copying", first, "Copying files"), "action"
    if low in ("mv", "move-item", "move", "rename-item"):
        return _named("Moving", first, "Moving files"), "action"
    if low in ("chmod", "chown", "chgrp", "icacls"):
        targets = pos[1:] if len(pos) > 1 else pos
        return (f"Changing who can open or change '{_targets(targets)}'" if targets else "Changing who can open files"), "action"
    if low in ("set-content", "out-file", "add-content"):
        verb = "Adding to" if low == "add-content" else "Writing"
        return _named(verb, first, f"{verb} a file"), "action"
    if low in ("ln", "mklink"):
        return "Linking to a file or folder", "action"
    if low in ("curl", "wget", "invoke-webrequest", "iwr", "invoke-restmethod", "irm"):
        url = next((a for a in args if a.startswith("http")), "")
        return (f"Fetching from {_host(url)}" if url else "Fetching something from the internet"), "action"
    if _stops_programs(low):
        return "Stopping a running program", "action"
    if low in ("open", "xdg-open", "start", "explorer", "invoke-item"):
        return "Opening something on your computer", "action"
    if low in ("tar", "zip", "unzip", "gunzip", "7z", "compress-archive", "expand-archive"):
        unpack = low in ("unzip", "gunzip", "expand-archive") or (low == "tar" and any(re.match(r"^-?[a-z]*x", a) for a in args[:1])) \
            or (low == "7z" and sub == "x")
        return ("Unpacking an archive" if unpack else "Packing files into an archive"), "action"
    if low == "openssl":
        return "Making or checking a security key", "action"
    if low in ("docker", "podman"):
        if sub in ("ps", "logs", "images", "inspect"):
            return "Checking the app's containers", "read"
        if sub == "compose" and third in ("up", "start"):
            return "Starting the app's services", "action"
        if sub == "compose" and third in ("down", "stop"):
            return "Stopping the app's services", "action"
        return "Managing the app's containers", "action"
    if low == "kubectl":
        return ("Checking the app's servers", "read") if sub in ("get", "describe", "logs") else ("Changing the app's servers", "action")
    if low == "terraform":
        return ("Planning changes to the servers", "read") if sub == "plan" else ("Changing the servers", "action")
    if low == "gh":
        if sub == "api" or third in ("list", "view", "status", "diff", "checks"):
            return "Checking the project on GitHub", "read"
        return "Updating the project on GitHub", "action"
    if low == "claude" and sub in ("plugin", "plugins", "mcp"):
        if "list" in args:
            return "Checking Claude's add-ons", "read"
        return "Changing Claude's add-ons", "action"
    if low == "claude":
        return "Running Claude", "action"
    if low == "codex":
        return "Running Codex", "action"
    if cmd in _PKG:
        task = third if sub == "run" else sub
        if task in _NPM_TASKS:
            return _NPM_TASKS[task], "action"
        if sub == "outdated":
            return "Checking for newer versions of its building blocks", "read"
        if sub in ("ls", "list", "why"):
            return "Checking which building blocks are installed", "read"
        if sub == "run" and third:
            return f"Running the project's '{third}' task", "action"
    if cmd in ("npx", "pnpx", "bunx", "uvx") or (cmd in ("pnpm", "yarn", "bun") and sub in ("dlx", "exec", "x")):
        rest = argv[2:] if sub in ("dlx", "exec", "x") else argv[1:]
        tool = next((a for a in rest if not a.startswith("-")), "")
        tool = re.sub(r"(.)@[^/]*$", r"\1", tool)
        return _HELPERS.get(tool, f"Running a helper tool ({tool})"), "action"
    if cmd in _HELPERS:
        return _HELPERS[cmd], "action"
    if cmd in ("go", "cargo") and sub == "run":
        return "Starting the program", "action"
    if cmd == "python" and sub == "-m" and third == "venv":
        return "Setting up a separate Python workspace", "action"
    if cmd == "python" and sub == "-m" and third:
        return f"Running a Python tool ({third})", "action"
    if cmd in ("node", "deno", "bun", "ruby", "perl", "php", "python"):
        if sub in ("-e", "-c", "--eval", "-p", "-") or "-" in args:
            return "Running a quick snippet of code", "action"
        script = next((a for a in args if not a.startswith("-") and a != "run"), None)
        if script:
            return _script(script), "action"
    if low in ("sh", "bash", "zsh", "powershell", "pwsh") and sub and not sub.startswith("-"):
        return _script(sub), "action"
    if low in ("powershell", "pwsh") and "-file" in [a.lower() for a in args]:
        idx = [a.lower() for a in args].index("-file")
        return _script(args[idx + 1] if idx + 1 < len(args) else ""), "action"
    if cmd.startswith("./") or re.search(r"\.(sh|py|js|rb|ps1)$", cmd):
        return _script(cmd), "action"
    if low in ("for", "while", "until"):
        return "Repeating a step", "noise"
    return f"Running {_base(cmd) or 'a command'}", "generic"


def _script(path: str) -> str:
    name = _base(path)
    return f"Running a script ({name})" if name else "Running a script"


def _write_stem(target: str, kind: str) -> tuple:
    name = _base(target)
    verb = {"append": "Adding to", "empty": "Emptying", "write": "Writing"}[kind]
    return (f"{verb} {name}" if name else f"{verb} a file"), "action"


def _pick(command: str) -> tuple:
    """(stem, facts) for a shell command with no guaranteed loss in it."""
    lines, saved, producer_is_content = [], None, False
    for seg in _segments(command):
        argv = _norm(seg.words)
        first = argv[0].lower() if argv else ""
        out = next((o for o in seg.outs if o[0] in ("1", "&")), None)
        err = next((o for o in seg.outs if o[0] == "2"), None)
        writes_nothing = not argv or argv in ([":"], ["true"], ["cat", "/dev/null"])
        is_content = writes_nothing or first in ("cat", "echo", "printf")
        if not seg.piped:
            producer_is_content = is_content
        if first in ("tee", "tee-object"):
            target = next((a for a in argv[1:] if not a.startswith("-") and not _NULL_SINK.match(a)), None)
            if target is None:
                continue
            if not seg.piped or producer_is_content:
                if seg.piped and lines:
                    lines.pop()
                append = any(a == "--append" or re.fullmatch(r"-[a-z]*a[a-z]*", a) for a in argv[1:])
                lines.append(_write_stem(target, "append" if append else "write"))
            elif saved is None:
                saved = f"output saved to {_base(target) or 'a file'}"
            continue
        if first == "truncate" and _empties(argv):
            lines.append(_write_stem(argv[-1], "empty"))
            continue
        if out is not None and not _NULL_SINK.match(out[1]) and is_content:
            lines.append(_write_stem(out[1], "empty" if writes_nothing else "append" if out[2] else "write"))
            continue
        if out is not None and not _NULL_SINK.match(out[1]):
            saved = saved or f"output saved to {_base(out[1]) or 'a file'}"
        elif err is not None and not _NULL_SINK.match(err[1]):
            saved = saved or f"errors saved to {_base(err[1]) or 'a file'}"
        stem, tier = _classify(argv)
        if seg.piped and tier == "generic":
            tier = "read"  # an unknown tool fed by a pipe is filtering what came before
        lines.append((stem, tier))

    steps = [ln for ln in lines if ln[1] != "skip" and ln[0]]
    actions = [ln for ln in steps if ln[1] in ("action", "filler", "generic")]
    meaningful = [ln for ln in actions if ln[1] == "action"]
    reads = [ln for ln in steps if ln[1] == "read"]
    picked = (meaningful or actions or reads or steps or [("", "skip")])[0]
    extra = len(actions) - 1
    facts = _steps(extra) if extra > 0 else (f"({saved})" if saved else "")
    return picked[0], facts, ("action" if actions else picked[1])


def shell_sentence(command: str) -> str:
    """One sentence for a shell command: a guaranteed loss first (with the warning mark), else
    the first meaningful step, with `(+N more steps)` when the chain does more."""
    command = command or ""
    loss = danger(command)
    if loss:
        return f"{WARN} {loss}"
    stem, facts, _tier = _pick(command)
    if not stem:
        return "Running a command" if command.strip() else "Running an empty command"
    return f"{stem} {facts}".strip()

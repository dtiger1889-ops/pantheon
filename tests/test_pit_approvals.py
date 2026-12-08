""": answering permission prompts from the deck.

The dialog screens are real captures, and so is the hook record shape (the same run, the
worktree's `hooks/pantheon_event.ps1` registered through `claude --settings`). The deck's tmux
is faked: `tmuxctl.run` is replaced, so no key ever reaches a real window.

Numbered comments name the spec's acceptance checks each test covers.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pantheon import config as config_mod
from pantheon import tmuxctl
from pantheon.models import AgentStatus, TmuxWindow
from pantheon.session_view import approval as ap
from pantheon.supervisor import approvals as approvals_mod
from pantheon.supervisor.app import SupervisorApp

FIX = Path(__file__).parent / "fixtures" / "approvals"
BASH = (FIX / "bash_2.1.283.txt").read_text(encoding="utf-8")
BASH_LONG = (FIX / "bash_long_2.1.283.txt").read_text(encoding="utf-8")
WRITE = (FIX / "write_2.1.283.txt").read_text(encoding="utf-8")
ASK = (FIX / "ask_2.1.283.txt").read_text(encoding="utf-8")
TRUST = (Path(__file__).parent / "fixtures" / "dialogs" / "trust_folder_2.1.283.txt").read_text(encoding="utf-8")

CWD = "C:\\msys64\\tmp\\pw\\paprobe"
PROBE_CMD = "echo pantheon-probe-1 > probe1.txt"
LONG_CMD = ("cd /tmp/pw/paprobe && mkdir -p sub && echo alpha-bravo-charlie-delta-echo-foxtrot-golf-"
            "hotel-india-juliet-kilo-lima-mike-november > sub/long.txt && echo oscar-papa-quebec-"
            "romeo-sierra-tango-uniform-victor-whiskey-xray-yankee-zulu >> sub/long.txt")

# What Claude Code draws once a prompt is answered: the prompt box again, and either the spinner
# (it is running the command) or nothing (it stopped and asks what to do instead).
IDLE = ("● Done.\n" + "─" * 80 + "\n> \n" + "─" * 80 + "\n  5h 29% · wk 54% · Sonnet 5\n")
RUNNING = ("✻ Brewing… (esc to interrupt)\n" + "─" * 80 + "\n> \n" + "─" * 80 + "\n  5h 29%\n")
INTERRUPTED = ("  ⎿  Interrupted · What should Claude do instead?\n" + "─" * 80 + "\n> \n"
               + "─" * 80 + "\n  5h 29%\n")


def iso(seconds_ago: float = 0) -> str:
    t = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def request_event(sid, pane, tool, tool_input, cwd=CWD, ago=8):
    """The line `hooks/pantheon_event.ps1` wrote for a PermissionRequest in the live run."""
    return {"ts": iso(ago), "source": "claude", "event": "PermissionRequest", "session_id": sid,
            "cwd": cwd, "tool_name": tool, "notification_type": None, "message": None,
            "detail": None, "agent_id": None, "permission_mode": "default", "tmux_pane": pane,
            "tool_input": tool_input}


def notification_event(sid, pane, cwd=CWD, ago=2):
    return {"ts": iso(ago), "source": "claude", "event": "Notification", "session_id": sid,
            "cwd": cwd, "notification_type": "permission_prompt",
            "message": "Claude needs your permission", "tmux_pane": pane}


def start_event(sid, pane, cwd=CWD, ago=60):
    return {"ts": iso(ago), "source": "claude", "event": "SessionStart", "session_id": sid,
            "cwd": cwd, "tmux_pane": pane, "detail": "startup"}


class Panes:
    """A fake tmux: each pane shows a screen; digits and keys change it like Claude Code does."""

    def __init__(self, screens: dict[str, str], after: dict | None = None,
                 aliases: dict | None = None):
        self.screens = dict(screens)
        self.aliases = aliases or {}        # `pantheon:4` -> `%9`: one pane, two names
        self.after = after or {}            # (pane, key) -> the screen that key leads to
        self.keys: list[tuple[str, str]] = []

    def run(self, *args, tmux=None, check=False):
        out = ""
        if args and args[0] == "capture-pane":
            t = args[args.index("-t") + 1]
            out = self.screens.get(self.aliases.get(t, t), "")
        elif args and args[0] == "send-keys":
            target = args[args.index("-t") + 1]
            target = self.aliases.get(target, target)
            key = args[-1]
            self.keys.append((target, key))
            nxt = self.after.get((target, key))
            if nxt is not None:
                self.screens[target] = nxt
        return subprocess.CompletedProcess(args, 0, out, "")


def window(index, pane, path=CWD):
    return TmuxWindow(index, "paprobe", "C:\\Home\\x\\.local\\bin\\claude.exe", path, pane, "pantheon")


def make_app(tmp_path, events, windows, glyphs=None):
    cfg = config_mod.Config(state_dir=str(tmp_path))
    cfg.events_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.events_file.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    cfg = dataclasses.replace(cfg, projects_root="C:/Home/x/Documents/Projects")
    if glyphs:
        cfg = dataclasses.replace(cfg, appearance={"glyphs": glyphs})
    app = SupervisorApp(cfg=cfg, window_source=lambda: list(windows))
    return app


def _no_sleep(app):
    app.pane.approvals._sleep = lambda s: None


def _cells(app, i=0):
    from textual.widgets import DataTable
    table = app.query_one("#agents", DataTable)
    return [c.plain if hasattr(c, "plain") else str(c) for c in table.get_row_at(i)]


def _status(app):
    from textual.widgets import Static
    return str(app.query_one("#status", Static).content)


def _detail(app):
    from textual.widgets import Static
    return str(app.query_one("#detail", Static).content)


# --------------------------------------------------------------------------- the pure rules


def test_the_live_screens_read_as_what_they_are():
    b = ap.read_screen(BASH)
    assert b.kind == "permission" and b.title == "Bash command" and b.tool == "Bash"
    assert b.body[0] == PROBE_CMD and b.yes_key == "1" and b.no_key == "4"
    long = ap.read_screen(BASH_LONG)
    assert long.body[0].startswith("cd /tmp/pw/paprobe") and long.no_key == "4"
    w = ap.read_screen(WRITE)
    assert w.tool == "Write" and w.body[0] == "notes\\plan.md" and w.no_key == "3"
    assert "╌" not in "".join(w.body)
    assert ap.read_screen(ASK).kind == "question"
    assert ap.read_screen(IDLE) is None and ap.read_screen(TRUST) is None


def test_the_option_never_chosen_is_yes_and_dont_ask_again():
    for screen in (BASH, BASH_LONG, WRITE):
        p = ap.read_screen(screen)
        chosen = dict(p.options)[p.yes_key]
        assert chosen == "Yes"


def test_pending_follows_the_hook_then_the_notification_then_clears():
    from pantheon.models import Event
    evs = [Event.from_dict(start_event("s", "%0", ago=30)),
           Event.from_dict(request_event("s", "%0", "Bash", {"command": PROBE_CMD}, ago=10)),
           Event.from_dict(notification_event("s", "%0", ago=4))]
    req = ap.pending(evs)["s"]
    assert req.known and req.tool == "Bash" and req.message == "Claude needs your permission"
    evs.append(Event.from_dict({"ts": iso(1), "event": "PostToolUse", "session_id": "s",
                                "tool_name": "Read"}))
    assert "s" in ap.pending(evs)           # a different tool finishing does not clear it
    evs.append(Event.from_dict({"ts": iso(0), "event": "PostToolUse", "session_id": "s",
                                "tool_name": "Bash"}))
    assert "s" not in ap.pending(evs)


def test_one_helpers_finished_tool_never_clears_anothers_request():
    """Two helper agents in one session: B finishing a Bash call says nothing about A's Bash
    prompt. Only A's own event (or, for the main agent's prompt, the main agent's) closes it."""
    from pantheon.models import Event

    def tool_event(name, tool, agent, ago):
        return Event.from_dict({"ts": iso(ago), "source": "claude", "event": name, "session_id": "s",
                                "tool_name": tool, "agent_id": agent})

    a_asks = request_event("s", "%0", "Bash", {"command": PROBE_CMD}, ago=20)
    a_asks["agent_id"] = "agent-a"
    evs = [Event.from_dict(start_event("s", "%0", ago=30)), Event.from_dict(a_asks),
           Event.from_dict(notification_event("s", "%0", ago=18)),
           tool_event("PostToolUse", "Bash", "agent-b", 10),
           tool_event("PreToolUse", "Bash", "agent-b", 9),
           tool_event("PostToolUseFailure", "Bash", "agent-b", 8)]
    req = ap.pending(evs).get("s")
    assert req is not None and req.subagent and req.agent_id == "agent-a"
    evs.append(tool_event("PostToolUse", "Bash", None, 7))     # no agent id: not A's event
    assert "s" in ap.pending(evs)
    evs.append(tool_event("PostToolUse", "Bash", "agent-a", 6))
    assert "s" not in ap.pending(evs)

    # The main agent's prompt: a helper's event leaves it; the main agent's own closes it.
    main = [Event.from_dict(start_event("m", "%0", ago=30)),
            Event.from_dict(request_event("m", "%0", "Bash", {"command": PROBE_CMD}, ago=20))]
    main.append(Event.from_dict({"ts": iso(10), "event": "PostToolUse", "session_id": "m",
                                 "tool_name": "Bash", "agent_id": "agent-b"}))
    assert ap.pending(main)["m"].agent_id == ""
    main.append(Event.from_dict({"ts": iso(5), "event": "PostToolUse", "session_id": "m",
                                 "tool_name": "Bash"}))
    assert "m" not in ap.pending(main)


def test_a_prompt_known_only_from_a_notification_clears_on_any_agents_same_tool_event():
    """Notification events never carry an agent id (none in the real event logs), so whose
    prompt it is stays unknown, and the same-tool event that ends it clears it as before."""
    from pantheon.models import Event
    evs = [Event.from_dict(start_event("s", "%0", ago=30)),
           Event.from_dict({**notification_event("s", "%0", ago=20),
                            "message": "Claude needs your permission to use Bash"})]
    req = ap.pending(evs)["s"]
    assert req.tool == "Bash" and req.agent_id is None
    evs.append(Event.from_dict({"ts": iso(10), "event": "PostToolUse", "session_id": "s",
                                "tool_name": "Bash", "agent_id": "agent-a"}))
    assert "s" not in ap.pending(evs)


@pytest.mark.parametrize("tool,ti,word", [
    ("Bash", {"command": "git push origin main"}, "publish"),
    ("Bash", {"command": "rm -rf build"}, "delete"),
    ("Bash", {"command": "cat /etc/hosts"}, "outside"),
    ("Bash", {"command": "cd .. && ls"}, "outside"),
    ("Bash", {"command": "cat CLAUDE.md"}, "settings"),
    ("Bash", {"command": "curl -s https://example.com"}, "network"),
    ("Bash", {"command": "npm run build 2>/dev/null"}, "run"),
    ("Edit", {"file_path": CWD + "\\src\\a.py"}, "edit"),
    ("Write", {"file_path": CWD + "\\CHECKPOINT.md"}, "settings"),
    ("Read", {"file_path": "C:\\Home\\x\\.claude\\settings.json"}, "outside"),
    ("Read", {"file_path": CWD + "\\notes.md"}, "read"),
    ("WebFetch", {"url": "https://docs.python.org/3/"}, "network"),
    ("AskUserQuestion", {"questions": [{"question": "Tea or coffee?"}]}, "question"),
])
def test_the_risk_word_is_the_heaviest_that_applies(tool, ti, word):
    assert ap.risk(tool, ti, CWD) == word


def test_a_command_with_several_parts_says_so_up_front():
    s = ap.summarize(ap.Request("s", "Bash", {"command": "cd app && npm ci && npm run build"}, "C:/x"))
    assert s.target.startswith("3 commands: cd app && npm ci")


def test_11_every_line_fits_80_and_ascii_mode_is_pure_ascii():
    """Acceptance 11: 80 characters or fewer; `glyphs = "ascii"` shows `!!`/`!` and no
    non-ASCII byte; the risk word is always written out (colour is never the only signal)."""
    inputs = [("Bash", {"command": LONG_CMD}), ("Bash", {"command": "git push"}),
              ("Edit", {"file_path": CWD + "\\" + "deep\\" * 40 + "f.py"}),
              ("AskUserQuestion", {"questions": [{"question": "Q? " * 60}]}),
              ("mcp__github__create_issue", {"title": "é" * 200}),
              ("Bash", {"command": "echo ⏎ \n" * 30})]
    for tool, ti in inputs:
        s = ap.summarize(ap.Request("s", tool, ti, CWD))
        for ascii_only in (False, True):
            text, cut = ap.line(s, ascii_only=ascii_only)
            assert len(text) <= 80
            assert s.risk in text
            if ascii_only:
                text.encode("ascii")
                assert text.startswith(("!! ", "! "))
            if cut:
                assert text.endswith(f"+{cut}")


def test_a_cut_line_says_how_much_is_hidden_and_hides_nothing_else():
    text, cut = ap.clip("x" * 100, 80)
    assert len(text) == 80 and text.endswith(f"… +{cut}") and text.count("x") + cut == 100


# --------------------------------------------------------------------------- is it the same prompt?
# `matches` decides whether `a` may type "yes": it must never say yes to a command other than the
# one the deck showed. The real dialog draws a long command whole, wrapped over several lines
# (`bash_long_2.1.283.txt`), with Claude's description of it on the line below.

PROBE_DESC = "Write probe string to probe1.txt"
LONG_DESC = "Create sub directory and write two lines to sub/long.txt"
LONG_LAST = "oscar-papa-quebec-romeo-sierra-tango-uniform-victor-whiskey-xray-yankee-zulu >> sub/long.txt"


def _bash(cmd, desc=None):
    ti = {"command": cmd}
    if desc is not None:
        ti["description"] = desc
    return ap.Request("s", "Bash", ti, CWD)


def _drawn(cmd_lines, desc="", above=False, bar=False):
    """The BASH dialog with its command and description lines replaced."""
    pre = "   │ " if bar else "   "
    body = [pre + l if l else pre.rstrip() for l in cmd_lines]
    d = ["   " + desc] if desc else []
    old = "   " + PROBE_CMD + "\n   " + PROBE_DESC + "\n"
    assert old in BASH
    return ap.read_screen(BASH.replace(old, "\n".join((d + body) if above else (body + d)) + "\n"))


def test_match_a_long_command_drawn_whole_and_wrapped():
    assert ap.matches(ap.read_screen(BASH_LONG), _bash(LONG_CMD, LONG_DESC))
    assert ap.matches(ap.read_screen(BASH), _bash(PROBE_CMD, PROBE_DESC))
    assert ap.matches(_drawn([PROBE_CMD], PROBE_DESC, above=True), _bash(PROBE_CMD, PROBE_DESC))
    assert ap.matches(_drawn([PROBE_CMD]), _bash(PROBE_CMD))
    assert ap.matches(ap.read_screen(BASH.replace("Bash command", "PowerShell command")),
                      ap.Request("s", "PowerShell", {"command": PROBE_CMD, "description": PROBE_DESC}, CWD))


def test_no_match_for_a_command_that_only_looks_cut():
    """No capture shows Claude Code cutting a command with a mark, and a real command can end
    in one: `go test ./...` is not `go test ./cmd/server`."""
    assert not ap.matches(_drawn(["go test ./..."], "Run tests"), _bash("go test ./cmd/server", "Run tests"))
    assert not ap.matches(_drawn(["rm -rf build…"]), _bash("rm -rf build/tmp"))
    cut = BASH_LONG.replace("   │ " + LONG_LAST + "\n", "   │ oscar-papa-quebec…\n")
    assert cut != BASH_LONG
    assert not ap.matches(ap.read_screen(cut), _bash(LONG_CMD, LONG_DESC))
    assert ap.matches(_drawn(["echo wait..."], PROBE_DESC), _bash("echo wait...", PROBE_DESC))


HEREDOC = ["git commit -m \"$(cat <<'EOF'", "Fix the thing", "", "Body line here", "EOF", ")\""]


def test_a_barred_leading_tip_row_is_command_not_a_tip():
    """A `Tip:` row drawn with the command's bar is part of the command: a saved two-line
    request must not match a dialog that also runs the extra first line."""
    barred = _drawn(["Tip:; rm -rf build", "echo hi", "pwd"], bar=True)
    assert not ap.matches(barred, _bash("echo hi\npwd"))
    assert ap.matches(barred, _bash("Tip:; rm -rf build\necho hi\npwd"))


def _tip_at_title_column(tip=" Tip: use the thing"):
    """The BASH dialog drawn as Claude Code draws a real tip: at the title's column, with a
    blank row after it, the command below at the command indent."""
    old = "   " + PROBE_CMD + "\n"
    assert old in BASH
    return BASH.replace(old, tip + "\n\n" + old, 1)


def test_a_plain_leading_tip_row_at_the_title_column_is_still_skipped():
    assert ap.matches(ap.read_screen(_tip_at_title_column()), _bash(PROBE_CMD, PROBE_DESC))


def test_a_command_that_starts_with_tip_at_the_command_indent_is_command():
    """`Tip:; rm -rf build` drawn plain at the command indent is the command, not a tip: the
    request `echo hi` (no description) must not match its dialog."""
    attack = _drawn(["Tip:; rm -rf build"], "echo hi")
    assert not ap.matches(attack, _bash("echo hi"))
    assert ap.matches(attack, _bash("Tip:; rm -rf build", "echo hi"))


def test_a_tip_row_with_no_blank_row_after_it_is_command():
    """A real tip is followed by a blank row. A `Tip:` row at the title's column with the next
    row right under it is not dropped, so a request for the rows below cannot match."""
    old = "   " + PROBE_CMD + "\n"
    squeezed = BASH.replace(old, " Tip:; rm -rf build\n" + old, 1)
    assert squeezed != BASH
    assert not ap.matches(ap.read_screen(squeezed), _bash(PROBE_CMD, PROBE_DESC))


def test_without_the_raw_capture_a_leading_tip_row_is_kept():
    screen = ap.read_screen(_tip_at_title_column())
    flat = dataclasses.replace(screen, raw=(), question_row=-1)
    assert not ap.matches(flat, _bash(PROBE_CMD, PROBE_DESC))


def test_the_command_is_the_whole_drawn_region():
    # More command after a blank line, a `Tip:` line or a question line is still command.
    assert not ap.matches(_drawn([PROBE_CMD, "", "rm -rf ~"], PROBE_DESC), _bash(PROBE_CMD, PROBE_DESC))
    assert not ap.matches(_drawn([PROBE_CMD, "", "rm -rf ~"]), _bash(PROBE_CMD))
    assert not ap.matches(_drawn(["rm -rf ~", "", PROBE_CMD], PROBE_DESC), _bash(PROBE_CMD, PROBE_DESC))
    assert not ap.matches(_drawn([PROBE_CMD, "Tip: x; rm -rf ~"]), _bash(PROBE_CMD))
    assert not ap.matches(_drawn([PROBE_CMD, "Do you want to proceed?", "rm -rf ~"]), _bash(PROBE_CMD))
    assert not ap.matches(_drawn([PROBE_CMD, "", "rm -rf ~"], PROBE_DESC, above=True),
                          _bash(PROBE_CMD, PROBE_DESC))
    # A command with a blank line in it (a heredoc commit message) matches when drawn whole.
    whole = "\n".join(HEREDOC)
    assert ap.matches(_drawn(HEREDOC, "Commit the fix", bar=True), _bash(whole, "Commit the fix"))
    assert ap.matches(_drawn(HEREDOC, "Commit the fix", above=True, bar=True),
                      _bash(whole, "Commit the fix"))
    # Claude Code always draws a command with a line break with its bar; drawn without, no match.
    assert not ap.matches(_drawn(HEREDOC, "Commit the fix"), _bash(whole, "Commit the fix"))


def test_white_space_may_differ_only_where_a_line_wraps():
    assert not ap.matches(_drawn(["rm -rf ~/ build"], "Clean"), _bash("rm -rf ~/build", "Clean"))
    assert not ap.matches(_drawn(["rm -rf / tmp/x"]), _bash("rm -rf /tmp/x"))
    assert not ap.matches(_drawn(["echo a", "b"]), _bash("echo ab"))       # no wrap inside a word
    assert not ap.matches(_drawn(["echo a", "b"]), _bash("echo a b"))      # `b` would have fit
    assert ap.matches(ap.read_screen(BASH_LONG), _bash(LONG_CMD, LONG_DESC))


def test_the_description_must_be_drawn_whole():
    assert not ap.matches(_drawn([PROBE_CMD, "W..."]), _bash(PROBE_CMD, PROBE_DESC))
    assert not ap.matches(_drawn([PROBE_CMD, "Write probe ..."]), _bash(PROBE_CMD, PROBE_DESC))
    assert not ap.matches(ap.read_screen(BASH), _bash(PROBE_CMD, "Writing probe string to probe1.txt"))


def test_nothing_may_follow_the_description_below_the_command():
    """Every row between the title and the question is accounted for: after the description
    drawn below the command, only blank rows."""
    assert not ap.matches(_drawn(["echo hi", "pwd", "", "rm -rf build"]), _bash("echo hi", "pwd"))
    assert ap.matches(_drawn(["echo hi", "pwd", ""]), _bash("echo hi", "pwd"))
    # Claude Code's own reason, drawn with a bar at the dialog's left edge, is accounted for;
    # the same row drawn where command text goes is not.
    assert ap.matches(ap.read_screen(BASH_LONG), _bash(LONG_CMD, LONG_DESC))
    moved = BASH_LONG.replace(" │ Compound command", "   │ Compound command")
    assert moved != BASH_LONG
    assert not ap.matches(ap.read_screen(moved), _bash(LONG_CMD, LONG_DESC))
    # A description that is itself the next command line cannot pass for the description
    # while the dialog draws its own description after it.
    assert not ap.matches(_drawn(["echo hi", "rm -rf ~"], "Say hi"), _bash("echo hi", "rm -rf ~"))


def test_command_text_cannot_fake_the_question_and_its_options():
    """The real question sits at the dialog's own margin, where its title is (` Do you want`,
    bash fixture line 19); a question or option row drawn where command text goes is command."""
    fake = ["echo hi", "Do you want to proceed?", "1. Yes", "4. No", "rm -rf build"]
    for bar in (False, True):
        p = _drawn(fake, bar=bar)
        assert p is not None and p.question == "Do you want to proceed?"
        assert not ap.matches(p, _bash("echo hi")), bar
        assert not ap.matches(_drawn(fake, PROBE_DESC, bar=bar), _bash("echo hi", PROBE_DESC)), bar
    # The menu is the real one: the embedded `4. No` is never the key for No.
    p = _drawn(["echo hi", "Do you want to proceed?", "1. Yes", "9. No", "rm -rf build"])
    assert p.no_key == "4" and p.yes_key == "1"


SHORT_CMD = "echo aaaaaaaaaaaaaaaaaaaaaaaaaa;"
LONGER_CMD = SHORT_CMD + " rm -rf ~"
# A dialog too narrow for LONGER_CMD (one line, under 80 columns, so drawn without a bar): it
# soft-wraps onto a second plain row, the way a description row is drawn.
NARROW = ("─" * 36 + "\n Bash command\n\n   " + SHORT_CMD + "\n   rm -rf ~\n\n"
          " Do you want to proceed?\n > 1. Yes\n   2. No\n\n Esc to cancel\n")


def test_a_soft_wrapped_row_never_passes_for_the_description():
    p = ap.read_screen(NARROW)
    assert p is not None and p.yes_key == "1" and p.no_key == "2"
    assert ap.matches(p, _bash(LONGER_CMD))                   # it is that command, wrapped
    assert not ap.matches(p, _bash(SHORT_CMD, "rm -rf ~"))    # so not this one, described
    # Description above: a full first row then a short one may be one command, wrapped.
    above = NARROW.replace("\n   rm -rf ~\n", "\n   ls\n")
    assert ap.matches(ap.read_screen(above), _bash(SHORT_CMD + " ls"))
    assert not ap.matches(ap.read_screen(above), _bash("ls", SHORT_CMD))
    # ... while a short first row whose next word would have fitted is a separate row.
    sep = NARROW.replace("   " + SHORT_CMD + "\n   rm -rf ~\n", "   Say hi\n   " + SHORT_CMD + "\n")
    assert ap.matches(ap.read_screen(sep), _bash(SHORT_CMD, "Say hi"))
    # In the real, wide dialog the description row could not be a wrap: it still matches.
    assert ap.matches(ap.read_screen(BASH), _bash(PROBE_CMD, PROBE_DESC))


def test_a_command_with_a_tab_or_control_character_never_matches():
    """The dialog draws a tab as a space, so `printf 'a<TAB>b'` and `printf 'a b'` look alike."""
    assert ap.matches(_drawn(["printf 'a b' > out.txt"]), _bash("printf 'a b' > out.txt"))
    assert not ap.matches(_drawn(["printf 'a b' > out.txt"]), _bash("printf 'a\tb' > out.txt"))
    assert not ap.matches(_drawn(["printf 'ab' > out.txt"]), _bash("printf 'a\x1bb' > out.txt"))
    assert not ap.matches(_drawn(["printf 'ab' > out.txt"]), _bash("printf 'a\rb' > out.txt"))


def test_a_command_lines_own_indent_must_agree():
    """Leading white space can change what a line is: in a heredoc ` EOF` is text, `EOF` ends
    it. Past the dialog's fixed gutter (`   │ `), a command line's indent must agree exactly."""
    asked = ["cat <<'EOF' > notes.txt", " EOF", "rm -rf build", "EOF"]
    shown = ["cat <<'EOF' > notes.txt", "EOF", "rm -rf build", "EOF"]
    assert ap.matches(_drawn(asked, bar=True), _bash("\n".join(asked)))
    assert not ap.matches(_drawn(shown, bar=True), _bash("\n".join(asked)))
    assert not ap.matches(_drawn(asked, bar=True), _bash("\n".join(shown)))
    # Trailing white space cannot be seen at all, so a line that has some never matches.
    assert not ap.matches(_drawn(shown, bar=True), _bash("\n".join(shown[:3] + ["EOF "])))
    # A one-line command is drawn without a bar, so its own indent cannot be told: no match.
    assert not ap.matches(_drawn([PROBE_CMD], PROBE_DESC), _bash("  " + PROBE_CMD, PROBE_DESC))
    # A barred row whose bar is not followed by the gutter's one space cannot be measured.
    odd = _drawn(asked, bar=True)
    raw = tuple(l.replace("│  EOF", "│EOF") for l in odd.raw)
    assert raw != odd.raw
    assert not ap.matches(dataclasses.replace(odd, raw=raw), _bash("\n".join(shown)))


def test_the_bar_rule_counts_terminal_columns():
    wide = "echo " + "界" * 40                        # 45 characters, 85 columns
    assert ap.matches(_drawn([wide], bar=True), _bash(wide))
    assert not ap.matches(_drawn([wide]), _bash(wide))


def test_a_command_row_never_passes_for_the_description():
    """Claude Code draws a command that has a line break or is wider than 80 columns with a bar
    on every row, a shorter one-line command and the description without (bash fixture lines
    16-17, bash_long lines 27-30). So barred rows are command rows."""
    assert not ap.matches(_drawn(["echo hi", "rm -rf ~"], bar=True), _bash("echo hi", "rm -rf ~"))
    assert not ap.matches(_drawn(["rm -rf ~", "echo hi"], bar=True), _bash("echo hi", "rm -rf ~"))
    # A short one-line command drawn with a bar, or a long one drawn without, is not as drawn.
    assert not ap.matches(_drawn([PROBE_CMD], PROBE_DESC, bar=True), _bash(PROBE_CMD, PROBE_DESC))
    plain_long = BASH_LONG.replace("   │ ", "   ")
    assert plain_long != BASH_LONG
    assert not ap.matches(ap.read_screen(plain_long), _bash(LONG_CMD, LONG_DESC))
    # The real fixtures still match their own requests.
    assert ap.matches(ap.read_screen(BASH), _bash(PROBE_CMD, PROBE_DESC))
    assert ap.matches(ap.read_screen(BASH_LONG), _bash(LONG_CMD, LONG_DESC))


def test_no_match_when_only_the_first_120_characters_agree():
    other = LONG_CMD.replace(">> sub/long.txt", ">> ~/.bashrc")
    assert len(ap._squash(LONG_CMD)) > 120
    assert ap._squash(LONG_CMD)[:120] == ap._squash(other)[:120]
    screen = BASH_LONG.replace(LONG_LAST, LONG_LAST.replace(">> sub/long.txt", ">> ~/.bashrc"))
    assert screen != BASH_LONG
    assert not ap.matches(ap.read_screen(screen), _bash(LONG_CMD, LONG_DESC))


def test_no_match_when_the_dialog_shows_more_command_than_was_asked():
    more = BASH.replace("   " + PROBE_CMD + "\n", "   " + PROBE_CMD + "\n   rm -rf ~\n")
    assert more != BASH
    assert not ap.matches(ap.read_screen(more), _bash(PROBE_CMD, PROBE_DESC))
    longer = BASH.replace("   " + PROBE_CMD + "\n", "   " + PROBE_CMD + "; rm -rf ~\n")
    assert not ap.matches(ap.read_screen(longer), _bash(PROBE_CMD, PROBE_DESC))


def test_no_match_when_the_dialog_shows_less_command_and_no_cut_mark():
    """A shorter command with nothing to say it was cut is a different command (`rm -rf build`
    is not `rm -rf build/tmp`)."""
    screen = BASH.replace(PROBE_CMD, "rm -rf build")
    assert not ap.matches(ap.read_screen(screen), _bash("rm -rf build/tmp", PROBE_DESC))
    short = BASH_LONG.replace("   │ " + LONG_LAST + "\n", "")
    assert not ap.matches(ap.read_screen(short), _bash(LONG_CMD, LONG_DESC))


def test_no_match_when_only_the_case_differs():
    screen = BASH.replace(PROBE_CMD, "rm -R build")
    assert not ap.matches(ap.read_screen(screen), _bash("rm -r build", PROBE_DESC))
    assert ap.matches(ap.read_screen(screen), _bash("rm -R build", PROBE_DESC))


def test_file_dialog_must_agree_with_the_folder_it_draws():
    w = ap.read_screen(WRITE)                    # draws `notes\plan.md`, relative to the folder
    assert ap.matches(w, ap.Request("s", "Write", {"file_path": CWD + "\\notes\\plan.md"}, CWD))
    assert not ap.matches(w, ap.Request("s", "Write", {"file_path": CWD + "\\other\\plan.md"}, CWD))
    assert not ap.matches(w, ap.Request("s", "Write", {"file_path": "C:\\elsewhere\\notes\\plan.md"}, CWD))
    assert not ap.matches(w, ap.Request("s", "Write", {"file_path": CWD + "\\x\\notes\\plan.md"}, CWD))
    # A full path drawn must be the request's own path.
    full = ap.read_screen(WRITE.replace(" notes\\plan.md\n", " C:\\msys64\\tmp\\pw\\paprobe\\notes\\plan.md\n"))
    assert ap.matches(full, ap.Request("s", "Write", {"file_path": CWD + "\\notes\\plan.md"}, CWD))
    assert not ap.matches(full, ap.Request("s", "Write", {"file_path": "C:\\other\\notes\\plan.md"}, CWD))
    # Only a base name drawn: the base name is all there is to compare.
    bare = ap.read_screen(WRITE.replace(" notes\\plan.md\n", " plan.md\n"))
    assert ap.matches(bare, ap.Request("s", "Write", {"file_path": CWD + "\\plan.md"}, CWD))
    assert not ap.matches(bare, ap.Request("s", "Write", {"file_path": CWD + "\\plan2.md"}, CWD))


def test_file_dialog_path_is_the_drawn_path_never_a_preview_line():
    def drawn(path, preview="1 hello from the probe"):
        return ap.read_screen(WRITE.replace(" notes\\plan.md\n", " " + path + "\n")
                              .replace("  1 hello from the probe", "  " + preview))
    want = ap.Request("s", "Write", {"file_path": CWD + "\\notes\\plan.md"}, CWD)
    assert not ap.matches(drawn("other.md", "plan.md"), want)
    assert not ap.matches(drawn("other.md", "notes/plan.md"), want)
    # A bare name drawn is relative to the session's folder like any other relative path.
    assert not ap.matches(drawn("plan.md"), want)
    # A path too wide for the dialog wraps; it is read whole up to the preview frame.
    assert ap.matches(drawn("notes\\pl\n an.md"), want)


def test_file_dialog_home_shortening(monkeypatch):
    monkeypatch.setenv("USERPROFILE", "C:\\Users\\someone")
    w = ap.read_screen(WRITE.replace(" notes\\plan.md\n", " ~\\notes\\plan.md\n"))
    assert ap.matches(w, ap.Request("s", "Write", {"file_path": "C:\\Users\\someone\\notes\\plan.md"}, CWD))
    assert not ap.matches(w, ap.Request("s", "Write", {"file_path": "C:\\Users\\other\\notes\\plan.md"}, CWD))


# --------------------------------------------------------------------------- the deck


def _one_bash_app(tmp_path, monkeypatch, cmd=PROBE_CMD, screen=BASH, after=None, width=200,
                  glyphs=None, ti=None):
    panes = Panes({"%0": screen}, after or {})
    monkeypatch.setattr(tmuxctl, "run", panes.run)
    events = [start_event("sess-a", "%0"),
              request_event("sess-a", "%0", "Bash", ti or {"command": cmd, "description": "Write probe string to probe1.txt"}),
              notification_event("sess-a", "%0")]
    app = make_app(tmp_path, events, [window(3, "%0")], glyphs=glyphs)
    return app, panes


def test_1_a_bash_prompt_shows_its_exact_command_and_v_shows_all_of_it(tmp_path, monkeypatch):
    app, panes = _one_bash_app(tmp_path, monkeypatch)
    seen = {}

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            await pilot.pause()
            seen["cells"] = _cells(app)
            seen["detail"] = _detail(app)
            await pilot.press("v")
            await pilot.pause()
            seen["view"] = str(app.screen.query_one("#request-text").content)
            await pilot.press("escape")
            await pilot.pause()

    asyncio.run(drive())
    # The desk's two-line row has room for the whole command at 200 columns; a longer one is
    # still cut only at the end with `… +N`.
    assert any("run · Bash · echo" in c and (PROBE_CMD in c or "… +" in c) for c in seen["cells"])
    assert "▲ run · Bash · " + PROBE_CMD in seen["detail"]
    assert "a allow once · d deny · v see all of it · j go to the window" in seen["detail"]
    assert "    " + PROBE_CMD in seen["view"]
    assert "Claude says: Write probe string to probe1.txt" in seen["view"]
    assert seen["view"].index(PROBE_CMD) < seen["view"].index("Claude says:")
    assert panes.keys == []                       # looking never types anything


def test_2_a_types_the_plain_yes_once_and_the_row_goes_back_to_working(tmp_path, monkeypatch):
    app, panes = _one_bash_app(tmp_path, monkeypatch, after={("%0", "1"): RUNNING})
    seen = {}

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            _no_sleep(app)
            await pilot.pause()
            await pilot.press("a")
            await pilot.pause()
            seen["status"] = _status(app)
            seen["row"] = app.pane.rows[0].status

    asyncio.run(drive())
    assert panes.keys == [("%0", "1")]            # one key, the plain "1. Yes"
    assert "allowed once" in seen["status"]
    assert seen["row"] is AgentStatus.WORKING


def test_3_d_types_the_no_option_and_nothing_runs(tmp_path, monkeypatch):
    app, panes = _one_bash_app(tmp_path, monkeypatch, after={("%0", "4"): INTERRUPTED})
    seen = {}

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            _no_sleep(app)
            await pilot.pause()
            await pilot.press("d")
            await pilot.pause()
            seen["row"] = app.pane.rows[0].status

    asyncio.run(drive())
    assert panes.keys == [("%0", "4")]            # "4. No" -- never "1"
    assert seen["row"] is AgentStatus.WAITING_INPUT


def test_4_a_cut_line_opens_the_full_view_first_and_the_second_a_allows(tmp_path, monkeypatch):
    # The request carries the description the dialog draws below the command.
    app, panes = _one_bash_app(tmp_path, monkeypatch, cmd=LONG_CMD, screen=BASH_LONG,
                               after={("%0", "1"): RUNNING},
                               ti={"command": LONG_CMD, "description": LONG_DESC})
    seen = {}

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            _no_sleep(app)
            await pilot.pause()
            seen["detail"] = _detail(app)
            await pilot.press("a")
            await pilot.pause()
            seen["keys_after_first"] = list(panes.keys)
            seen["view"] = str(app.screen.query_one("#request-text").content)
            await pilot.press("a")
            await pilot.pause()

    asyncio.run(drive())
    assert "… +" in seen["detail"] and "a see all of it first" in seen["detail"]
    assert seen["keys_after_first"] == []         # the first `a` approved nothing
    assert LONG_CMD.split(" && ")[1] in seen["view"]
    assert panes.keys == [("%0", "1")]


def test_4b_a_request_known_only_from_the_screen_is_never_one_press(tmp_path, monkeypatch):
    """Until the PermissionRequest hook entry is registered only the Notification arrives: the
    row says the full request is not known, and `a` shows the dialog as the window draws it."""
    panes = Panes({"%0": BASH}, {("%0", "1"): RUNNING})
    monkeypatch.setattr(tmuxctl, "run", panes.run)
    app = make_app(tmp_path, [start_event("s", "%0"), notification_event("s", "%0")], [window(3, "%0")])
    seen = {}

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            _no_sleep(app)
            await pilot.pause()
            seen["detail"] = _detail(app)
            await pilot.press("a")
            await pilot.pause()
            seen["first"] = list(panes.keys)
            seen["view"] = str(app.screen.query_one("#request-text").content)
            await pilot.press("a")
            await pilot.pause()

    asyncio.run(drive())
    assert "▲ run · Bash · " + PROBE_CMD in seen["detail"]
    assert "full request not known" in seen["detail"]
    assert seen["first"] == []
    assert "hook is not registered" in seen["view"] and PROBE_CMD in seen["view"]
    assert panes.keys == [("%0", "1")]


def test_5_a_never_trusted_folder_shows_trust_and_a_gets_past_it(tmp_path, monkeypatch):
    trusted = TRUST.replace(" > No, exit", "   No, exit").replace("   Yes, I trust this folder",
                                                                    " > Yes, I trust this folder")
    panes = Panes({"%9": TRUST}, {("%9", "Down"): trusted, ("%9", "Enter"): IDLE},
                  aliases={"pantheon:4": "%9"})
    monkeypatch.setattr(tmuxctl, "run", panes.run)
    w = TmuxWindow(4, "trustprobe_a1", "claude.exe", "C:/msys64/tmp/trustprobe_a1", "%9", "pantheon")
    app = make_app(tmp_path, [], [w])
    seen = {}

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            _no_sleep(app)
            await pilot.pause()
            seen["detail"] = _detail(app)
            await pilot.press("a")
            await pilot.pause()

    asyncio.run(drive())
    assert "▲ trust · folder · trustprobe_a1" in seen["detail"]
    assert "a trust it · d exit" in seen["detail"]
    assert [k for _t, k in panes.keys] == ["Down", "Enter"]   # onto "Yes", never a bare Enter


def test_6_answered_in_the_window_clears_and_a_later_a_sends_nothing(tmp_path, monkeypatch):
    app, panes = _one_bash_app(tmp_path, monkeypatch)
    seen = {}

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            _no_sleep(app)
            await pilot.pause()
            panes.screens["%0"] = RUNNING          # The user pressed 1 in the window itself
            await pilot.press("a")                 # before the deck's next read
            await pilot.pause()
            seen["status"] = _status(app)
            app.pane.refresh_rows()
            await pilot.pause()
            seen["shown"] = dict(app.pane.approvals.shown)
            seen["row"] = app.pane.rows[0].status
            await pilot.press("a")
            await pilot.pause()
            seen["status2"] = _status(app)

    asyncio.run(drive())
    assert panes.keys == []
    assert ap.ANSWERED_ELSEWHERE in seen["status"]
    assert seen["shown"] == {} and seen["row"] is AgentStatus.WORKING
    assert approvals_mod.NOTHING_WAITING in seen["status2"]


def test_6b_a_different_prompt_on_screen_sends_nothing(tmp_path, monkeypatch):
    app, panes = _one_bash_app(tmp_path, monkeypatch)
    seen = {}

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            _no_sleep(app)
            await pilot.pause()
            panes.screens["%0"] = BASH.replace(PROBE_CMD, "git push --force origin main")
            await pilot.press("a")
            await pilot.pause()
            seen["status"] = _status(app)

    asyncio.run(drive())
    assert panes.keys == [] and ap.PROMPT_CHANGED in seen["status"]


def test_7_two_waiting_sessions_a_changes_only_the_selected_window(tmp_path, monkeypatch):
    panes = Panes({"%0": BASH, "%5": BASH}, {("%0", "1"): RUNNING, ("%5", "1"): RUNNING})
    monkeypatch.setattr(tmuxctl, "run", panes.run)
    other = "C:\\msys64\\tmp\\pw\\other"
    ti = {"command": PROBE_CMD, "description": PROBE_DESC}   # what the BASH dialog draws
    events = [start_event("a", "%0"), request_event("a", "%0", "Bash", ti, ago=20),
              start_event("b", "%5", cwd=other),
              request_event("b", "%5", "Bash", ti, cwd=other, ago=5)]
    app = make_app(tmp_path, events, [window(3, "%0"), window(5, "%5", path=other)])

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            _no_sleep(app)
            await pilot.pause()
            first = app.pane.rows[0]
            await pilot.press("a")
            await pilot.pause()
            return first

    first = asyncio.run(drive())
    target = "%5" if first.session_id == "b" else "%0"
    assert panes.keys == [(target, "1")]


def test_8_a_question_shows_question_and_a_d_type_nothing(tmp_path, monkeypatch):
    panes = Panes({"%0": ASK})
    monkeypatch.setattr(tmuxctl, "run", panes.run)
    ti = {"questions": [{"question": "Tea or coffee?", "header": "Beverage", "multiSelect": False,
                         "options": [{"label": "Tea", "description": "Tea"}]}]}
    app = make_app(tmp_path, [start_event("s", "%0"), request_event("s", "%0", "AskUserQuestion", ti)],
                   [window(3, "%0")])
    seen = {}

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            await pilot.pause()
            seen["detail"] = _detail(app)
            await pilot.press("a")
            await pilot.pause()
            seen["a"] = _status(app)
            await pilot.press("d")
            await pilot.pause()
            seen["d"] = _status(app)

    asyncio.run(drive())
    assert "▲ question · AskUserQuestion · Tea or coffee?" in seen["detail"]
    assert panes.keys == []
    assert ap.ANSWER_THERE in seen["a"] and ap.ANSWER_THERE in seen["d"]


def test_9_a_desktop_app_prompt_is_read_only(tmp_path, monkeypatch):
    panes = Panes({})
    monkeypatch.setattr(tmuxctl, "run", panes.run)
    app = make_app(tmp_path, [start_event("s", None, ago=30),
                              request_event("s", None, "Bash", {"command": "git push origin main"})], [])
    seen = {}

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            await pilot.pause()
            seen["detail"] = _detail(app)
            await pilot.press("a")
            await pilot.pause()
            seen["status"] = _status(app)

    asyncio.run(drive())
    assert "!! publish · Bash · git push origin main" in seen["detail"]
    assert panes.keys == [] and ap.ANSWER_IN_DESKTOP in seen["status"]


POWERSHELL = shutil.which("powershell.exe") or "/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"


@pytest.mark.skipif(not Path(POWERSHELL).exists(), reason="Windows PowerShell not found")
def test_10_the_hook_records_the_request_and_decides_nothing(tmp_path):
    """Acceptance 10's mechanism: the hook prints nothing and exits 0, so Claude Code keeps its own
    dialog on screen whether or not the deck is running. Runs a COPY of the hook, so the line lands
    in this test's folder, never in the real `state/agents/events.jsonl`."""
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    src = Path(__file__).resolve().parent.parent / "hooks" / "pantheon_event.ps1"
    shutil.copy(src, hooks / "pantheon_event.ps1")
    payload = {"hook_event_name": "PermissionRequest", "session_id": "s1", "cwd": CWD,
               "tool_name": "Bash", "permission_mode": "default",
               "tool_input": {"command": "git push origin main > out.txt", "description": "Push"}}
    script = subprocess.run(["cygpath", "-w", str(hooks / "pantheon_event.ps1")],
                            capture_output=True, text=True).stdout.strip() or str(hooks / "pantheon_event.ps1")
    cp = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script],
                        input=json.dumps(payload), capture_output=True, text=True, timeout=60)
    assert cp.returncode == 0 and cp.stdout.strip() == ""
    line = json.loads((tmp_path / "state" / "agents" / "events.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line["event"] == "PermissionRequest" and line["tool_input"] == payload["tool_input"]


def test_11_ascii_mode_on_the_deck_has_no_non_ascii_in_the_request(tmp_path, monkeypatch):
    app, _panes = _one_bash_app(tmp_path, monkeypatch, ti={"command": "git push origin main"},
                                glyphs="ascii")
    seen = {}

    async def drive():
        async with app.run_test(size=(200, 50)) as pilot:
            await pilot.pause()
            seen["line"] = app.pane.approvals.shown["sess-a"].line(80, True)[0]
            seen["detail"] = _detail(app)

    asyncio.run(drive())
    assert seen["line"] == "!! publish - Bash - git push origin main"
    assert seen["line"] in seen["detail"]


def test_12_at_80_columns_the_request_is_in_the_footer_and_the_buttons(tmp_path, monkeypatch):
    app, _panes = _one_bash_app(tmp_path, monkeypatch, ti={"command": "git push origin main"})
    seen = {}

    async def drive():
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            from pantheon.widgets.toolbar import RowToolbar
            from textual.widgets import Button
            seen["status"] = _status(app)
            seen["buttons"] = [str(b.label) for b in app.query_one(RowToolbar).query(Button)]

    asyncio.run(drive())
    assert "!! publish · Bash · git push origin main" in seen["status"]
    assert any(b.startswith("Allow once") for b in seen["buttons"])
    assert any(b.startswith("Deny") for b in seen["buttons"])

"""Keeps a mouse report that arrives in pieces from being typed into a Pantheon text box.

Every Pantheon window asks the terminal for mouse motion, so moving the pointer sends a stream of
reports like `ESC [ < 35 ; 40 ; 12 M`. Textual's input parser gives a started sequence 100 ms
(`ESCDELAY`) to finish; when the rest arrives later (a busy PC, the MSYS2 pty handing input over
in pieces), it gives up and types what it has, so the focused text box fills with `[<35;40;12M`
or its tail (reproduced on a throwaway tmux server, 2026-12-19).

`GuardedXTermParser` sits in front of Textual's parser and passes it only whole reports:
  - a possible report head at the end of a read (`ESC`, `ESC [`, `ESC [ < 35 ; 4`) is held back
    until the rest arrives;
  - `ESC` or `ESC [` alone goes on after Textual's own escape delay (it may be the Escape key),
    and Textual is told to read it as Escape at once, so Escape is no slower than before;
    a report tail arriving within `ORPHAN_SECONDS` after that is dropped;
  - a held `ESC [ <` head whose rest never comes is dropped after `HOLD_MOUSE_SECONDS`: typed
    text never starts that way.
Bracketed pastes pass untouched. `install()` swaps it into Textual's POSIX drivers; each app's
`main()` calls it before `run()`.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from textual import constants
from textual._time import get_time
from textual._xterm_parser import XTermParser

# A possible SGR mouse-report head at the very end of the text read so far.
PARTIAL = re.compile(r"\x1b(\[(<[\d;]*)?)?\Z")
# A whole report, and a report still arriving: used to tell whether text that comes after a
# head already gone (a lone Escape sent on, or a head dropped after its hold) is that head's rest.
FULL = re.compile(r"\x1b\[<\d+;\d+;\d+[Mm]")
FULL_PARTIAL = re.compile(r"\x1b(\[(<(\d+(;(\d+(;\d*)?)?)?)?)?)?")
# A report whose ESC (or ESC and `[`) was lost: never typed by a person, at any delay.
BARE = re.compile(r"(?<!\x1b)\[<\d+;\d+;\d+[Mm]|(?<![\x1b\[])<\d+;\d+;\d+[Mm]")
PASTE_START, PASTE_END = "\x1b[200~", "\x1b[201~"
HOLD_MOUSE_SECONDS = 1.0
ORPHAN_SECONDS = 1.0


def _marker_prefix_at_end(buf: str, marker: str) -> int:
    """Where a proper prefix of `marker` begins at the end of `buf`, or -1."""
    for n in range(len(marker) - 1, 0, -1):
        if buf.endswith(marker[:n]):
            return len(buf) - n
    return -1


class InputGuard:
    """Text read from the terminal in, text for Textual's parser out (no timing of its own:
    the caller passes `now` and calls `expire` when `deadline()` has passed)."""

    def __init__(self, key_seconds: Optional[float] = None):
        self.key_seconds = constants.ESCAPE_DELAY if key_seconds is None else key_seconds
        self.held = ""
        self.held_since = 0.0
        self.in_paste = False
        self.orphan_until = 0.0
        self.orphan_head = ""  # the part of a report already gone, while its rest may follow

    @staticmethod
    def is_report_fragment(held: str) -> bool:
        """A hold that is part of a mouse report, never typed text: an `ESC [ <` head, or a
        rest holding `<` or `;`. A rest of digits alone may be typed digits, so it goes on."""
        if held.startswith("\x1b"):
            return held.startswith("\x1b[<")
        return "<" in held or ";" in held

    def _open_orphan(self, head: str, now: float) -> None:
        self.orphan_head, self.orphan_until = head, now + ORPHAN_SECONDS

    def _close_orphan(self) -> None:
        self.orphan_head, self.orphan_until = "", 0.0

    def deadline(self) -> Optional[float]:
        if not self.held:
            return None
        if not self.held.startswith("\x1b"):
            return self.orphan_until
        wait = HOLD_MOUSE_SECONDS if self.held.startswith("\x1b[<") else self.key_seconds
        return self.held_since + wait

    def expire(self, now: float) -> tuple[str, bool]:
        """The hold ran out. Returns (text to pass on, whether it is a lone Escape that Textual
        should read as the Escape key now)."""
        held, self.held = self.held, ""
        if not held.startswith("\x1b"):
            # The rest of a gone head stopped arriving. A report fragment is dropped and its own
            # rest still watched for; anything else (digits, a bare `[`) was typed and goes on.
            if self.is_report_fragment(held):
                self._open_orphan(self.orphan_head + held, now)
                return "", False
            self._close_orphan()
            return held, False
        if held.startswith("\x1b[<"):
            # Dropped; its rest may still come, and must not be typed either.
            self._open_orphan(held, now)
            return "", False
        if held in ("\x1b", "\x1b["):
            # `ESC [` with nothing after it for the escape delay is a report's head far more
            # often than Escape then `[`; only the Escape goes on.
            self._open_orphan(held, now)
            return "\x1b", True
        return held, False  # a paste marker that never finished: Textual decides

    def feed(self, data: str, now: float) -> str:
        old = self.held
        buf = old + data
        self.held = ""
        if now < self.orphan_until and not self.in_paste:
            head = self.orphan_head
            joined = head + buf
            m = FULL.match(joined)
            if m and m.end() > len(head):
                buf, old = buf[m.end() - len(head):], ""
            elif buf and FULL_PARTIAL.fullmatch(joined):
                # Still arriving: hold it, and each piece renews the window.
                self.held = buf
                self.held_since = now
                self.orphan_until = now + ORPHAN_SECONDS
                return ""
        self._close_orphan()
        out: list[str] = []
        i = 0
        held_at = -1
        while True:
            if self.in_paste:
                j = buf.find(PASTE_END, i)
                if j < 0:
                    k = _marker_prefix_at_end(buf[i:], PASTE_END)
                    cut = k if k >= 0 else len(buf) - i
                    out.append(buf[i:i + cut])
                    self.held, held_at = buf[i + cut:], i + cut
                    break
                out.append(buf[i:j + len(PASTE_END)])
                self.in_paste = False
                i = j + len(PASTE_END)
                continue
            j = buf.find(PASTE_START, i)
            if j >= 0:
                out.append(BARE.sub("", buf[i:j]) + PASTE_START)
                self.in_paste = True
                i = j + len(PASTE_START)
                continue
            rest = buf[i:]
            cuts = [len(rest)]
            tail = PARTIAL.search(rest)
            if tail:
                cuts.append(tail.start())
            k = _marker_prefix_at_end(rest, PASTE_START)
            if k >= 0:
                cuts.append(k)
            cut = min(cuts)
            out.append(BARE.sub("", rest[:cut]))
            self.held, held_at = rest[cut:], i + cut
            break
        # Each read that adds to a hold restarts its clock, as Textual's own per-character
        # escape timeout does, so a key sequence split across reads is never cut short.
        if self.held:
            self.held_since = now
        return "".join(out)


class GuardedXTermParser(XTermParser):
    """Textual's parser, fed only through an `InputGuard`. Textual's input thread calls
    `feed` for each read and `tick` at least every 0.1 s, reading before ticking, so a report's
    rest that is already waiting is joined before any hold can run out."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._guard = InputGuard()

    def feed(self, data: str) -> Iterable:
        if not data:  # end of input: pass on what is held (never a report fragment), then the end
            held, self._guard.held = self._guard.held, ""
            if held and not self._guard.is_report_fragment(held):
                yield from super().feed(held)
            yield from super().feed(data)
            return
        text = self._guard.feed(data, get_time())
        if text:
            yield from super().feed(text)

    def tick(self) -> Iterable:
        deadline = self._guard.deadline()
        if deadline is not None and get_time() >= deadline:
            text, lone_escape = self._guard.expire(get_time())
            if text:
                yield from super().feed(text)
                if lone_escape:
                    self._timeout_time = get_time()  # Textual already waited its escape delay here
        yield from super().tick()


def install() -> None:
    """Put the guarded parser into Textual's POSIX terminal drivers (MSYS2 uses them)."""
    from textual.drivers import linux_driver, linux_inline_driver
    linux_driver.XTermParser = GuardedXTermParser
    linux_inline_driver.XTermParser = GuardedXTermParser

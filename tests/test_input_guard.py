"""A mouse report that reaches a Textual app in pieces must never be typed into a text box."""
import pytest
from textual import events
from textual import _parser as textual_parser
from textual._xterm_parser import XTermParser

from pantheon import input_guard
from pantheon.input_guard import GuardedXTermParser

MOTION = "\x1b[<35;40;12M"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(textual_parser, "get_time", c)
    monkeypatch.setattr(input_guard, "get_time", c)
    return c


def run(parser, clock, pieces, gap):
    """Feed each piece `gap` seconds apart, ticking in between as Textual's input thread does
    (every 0.1 s at most), then tick well past every hold."""
    out = []
    for n, piece in enumerate(pieces):
        if n:
            step = 0.0
            while step < gap:
                clock.t += min(0.1, gap - step)
                step += 0.1
                out += list(parser.tick())
        out += list(parser.feed(piece))
        out += list(parser.tick())
    for _ in range(30):
        clock.t += 0.1
        out += list(parser.tick())
    return out


def typed(evs):
    return "".join(e.character or "" for e in evs if isinstance(e, events.Key) and e.key != "escape")


def test_textual_alone_types_a_report_split_by_a_slow_gap(clock):
    """The mechanism: Textual gives up on a sequence after its 100 ms escape delay."""
    evs = run(XTermParser(), clock, ["\x1b[<35;40", ";12M"], gap=0.3)
    assert typed(evs) != ""


@pytest.mark.parametrize("split", range(1, len(MOTION)))
@pytest.mark.parametrize("gap", [0.02, 0.15, 0.4, 0.9])
def test_a_split_report_is_never_typed(clock, split, gap):
    evs = run(GuardedXTermParser(), clock, [MOTION[:split], MOTION[split:]], gap)
    assert typed(evs) == ""
    if split > 2 or gap < 0.1:
        assert any(isinstance(e, events.MouseMove) for e in evs)


def test_a_stream_of_motion_in_odd_pieces_types_nothing(clock):
    stream = MOTION * 6
    pieces = [stream[i:i + 5] for i in range(0, len(stream), 5)]
    evs = run(GuardedXTermParser(), clock, pieces, gap=0.25)
    assert typed(evs) == ""


def test_typed_text_and_whole_reports_pass(clock):
    evs = run(GuardedXTermParser(), clock, ["ab" + MOTION + "c"], gap=0)
    assert typed(evs) == "abc"
    assert sum(isinstance(e, events.MouseMove) for e in evs) == 1


def test_escape_key_still_arrives_and_no_later_than_textual_alone(clock):
    p = GuardedXTermParser()
    list(p.feed("\x1b"))
    got = []
    elapsed = 0.0
    while not any(isinstance(e, events.Key) and e.key == "escape" for e in got):
        clock.t += 0.1
        elapsed += 0.1
        got += list(p.tick())
        assert elapsed < 0.35
    assert typed(got) == ""


def test_a_report_head_that_never_finishes_is_dropped(clock):
    evs = run(GuardedXTermParser(), clock, ["\x1b[<35;4"], gap=0)
    assert typed(evs) == ""


def test_text_typed_after_an_escape_is_kept(clock):
    evs = run(GuardedXTermParser(), clock, ["\x1b", "hello"], gap=0.3)
    assert typed(evs) == "hello"


def test_a_paste_that_looks_like_a_report_is_pasted_whole(clock):
    text = "see " + MOTION[1:] + " and [<1;2"
    evs = run(GuardedXTermParser(), clock, ["\x1b[200~" + text[:7], text[7:] + "\x1b[201~"], gap=0.05)
    pastes = [e.text for e in evs if isinstance(e, events.Paste)]
    assert pastes == [text]


def test_a_report_in_three_slow_pieces_is_never_typed(clock):
    # Audit finding 1: ESC, then `[`, then the rest, each past the escape delay.
    evs = run(GuardedXTermParser(), clock, ["\x1b", "[", "<35;40;12M"], gap=0.2)
    assert typed(evs) == ""


def test_the_rest_of_a_head_dropped_after_a_long_stall_is_not_typed(clock):
    # Audit finding 2: the head waits past its hold, then the rest arrives.
    evs = run(GuardedXTermParser(), clock, ["\x1b[<35;4", "0;12M"], gap=1.2)
    assert typed(evs) == ""
    # Re-read finding 1: the rest itself arrives in pieces, past the head's hold and each other.
    evs = run(GuardedXTermParser(), clock, ["\x1b[<35;4", "0;", "12M"], gap=1.1)
    assert typed(evs) == ""
    evs = run(GuardedXTermParser(), clock, ["\x1b", "[", "<35;40;", "12M"], gap=0.4)
    assert typed(evs) == ""


def test_a_dropped_heads_rest_is_dropped_however_late_and_split(clock):
    # Audit (Astra) findings 1-3: no time limit once the rest has begun.
    for pieces, gap in ((["\x1b[<35;4", "0;12M"], 3.0), (["\x1b[<35;4", "0", ";12M"], 1.2),
                        (["\x1b", "[", "<35;40;", "12M"], 2.0)):
        evs = run(GuardedXTermParser(), clock, pieces, gap)
        assert typed(evs) == "", pieces


def test_paste_end_split_with_a_long_gap_ends_the_paste(clock):
    # Audit (Astra) finding 5.
    p = GuardedXTermParser()
    evs = run(p, clock, ["\x1b[200~x\x1b[20", "1~"], gap=0.3)
    assert [e.text for e in evs if isinstance(e, events.Paste)] == ["x"]
    assert not p._guard.in_paste


def test_keys_typed_after_an_abandoned_head_are_kept(clock):
    # Re-read finding 2: only a real continuation of the dropped head is dropped.
    assert typed(run(GuardedXTermParser(), clock, ["\x1b[<35;4", "M"], gap=1.2)) == "M"
    # Digits could still be the report's rest, so they show once the next key rules that out.
    assert typed(run(GuardedXTermParser(), clock, ["\x1b[<35;4", "123", "x"], gap=1.2)) == "123x"
    assert typed(run(GuardedXTermParser(), clock, ["\x1b[<35;4", "123", ";", "x"], gap=1.2)) == "123;x"
    assert typed(run(GuardedXTermParser(), clock, ["\x1b[<35;4", "0;12M"], gap=12.0)) == ""
    p = GuardedXTermParser()
    evs = list(p.feed("\x1b[<35;4"))
    clock.t += 1.2
    evs += list(p.tick()) + list(p.feed("123")) + list(p.feed(""))
    assert typed(evs) == "123"


def test_an_arrow_key_split_across_reads_is_still_an_arrow(clock):
    # Audit finding 3: each read restarts the hold, as Textual's per-character timeout does.
    evs = run(GuardedXTermParser(), clock, ["\x1b", "[", "A"], gap=0.07)
    assert [e.key for e in evs if isinstance(e, events.Key)] == ["up"]


def test_end_of_input_never_types_a_held_report_head(clock):
    # Audit finding 4.
    p = GuardedXTermParser()
    evs = list(p.feed("\x1b[<35;4")) + list(p.feed(""))
    assert typed(evs) == ""


def test_every_textual_entry_point_installs_the_guard():
    # Audit finding 5: a Textual app started from a main() without the guard keeps the leak.
    import pathlib
    import re
    root = pathlib.Path(input_guard.__file__).parent
    missing = []
    for path in root.rglob("*.py"):
        src = path.read_text(encoding="utf-8")
        runs_app = re.search(r"^class \w+\(App\b", src, re.M) and re.search(r"\)\.run\(\)|app\.run\(\)", src)
        if not (runs_app and "def main" in src):
            continue
        # Re-read finding 3: the install must be live code that runs before the app does.
        body = src[src.index("def main"):]
        live = [ln.split("#")[0] for ln in body.splitlines()]
        code = "\n".join(live)
        # Astra finding 9: at main()'s own indentation, so no `if` can skip it.
        # Re-read finding 10: the whole statement, nothing else on its line.
        hit = re.search(r"\n    input_guard\.install\(\)[ \t]*\n", code)
        at = hit.start() if hit else -1
        run_at = re.search(r"\)\.run\(\)|app\.run\(\)", code)
        if at < 0 or not run_at or at > run_at.start():
            missing.append(str(path.relative_to(root)))
    assert missing == []


def test_install_swaps_the_posix_drivers(monkeypatch):
    from textual.drivers import linux_driver, linux_inline_driver
    monkeypatch.setattr(linux_driver, "XTermParser", XTermParser)
    monkeypatch.setattr(linux_inline_driver, "XTermParser", XTermParser)
    input_guard.install()
    assert linux_driver.XTermParser is GuardedXTermParser
    assert linux_inline_driver.XTermParser is GuardedXTermParser

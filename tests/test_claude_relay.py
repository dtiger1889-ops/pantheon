"""bin/claude-relay drops plain mouse motion from Claude Code's input and passes everything else."""
import importlib.machinery
import importlib.util
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests import kill_guard

_PATH = Path(__file__).resolve().parent.parent / "bin" / "claude-relay"
_loader = importlib.machinery.SourceFileLoader("claude_relay", str(_PATH))
_spec = importlib.util.spec_from_loader("claude_relay", _loader)
relay = importlib.util.module_from_spec(_spec)
_loader.exec_module(relay)

MOTION = b"\x1b[<35;10;5M"


def feed_all(*chunks, gap=0.0):
    """Feed chunks `gap` seconds apart, flushing any hold that ran out in between, the way the
    relay's loop does. Returns everything sent to Claude."""
    f, now, out = relay.InputFilter(), 100.0, b""
    for chunk in chunks:
        d = f.deadline()
        if d is not None and now >= d:
            out += f.flush(d)  # the relay's loop wakes at the deadline itself
        out += f.feed(chunk, now)
        now += gap
    return out, f


def test_plain_motion_is_dropped():
    out, f = feed_all(MOTION * 3)
    assert out == b"" and f.held == b""


@pytest.mark.parametrize("code", [39, 43, 51, 59])  # motion with shift / meta / ctrl held
def test_motion_with_modifiers_is_dropped(code):
    assert feed_all(b"\x1b[<%d;4;4M" % code)[0] == b""


@pytest.mark.parametrize("report", [
    b"\x1b[<0;12;5M", b"\x1b[<0;12;5m",   # left press, release
    b"\x1b[<2;12;5M",                      # right press
    b"\x1b[<32;14;5M", b"\x1b[<34;14;5M",  # drag with left / right held
    b"\x1b[<64;13;5M", b"\x1b[<65;13;5M",  # wheel up / down
    b"\x1b[<67;13;5M",                     # wheel event whose low bits read 3: still a wheel
])
def test_clicks_drags_and_wheel_pass(report):
    assert feed_all(report)[0] == report


def test_keys_and_text_pass_around_dropped_motion():
    data = b"hi" + MOTION + b"\x1b[A" + MOTION + b"there\r"
    assert feed_all(data)[0] == b"hi\x1b[Athere\r"


@pytest.mark.parametrize("cut", range(1, len(MOTION)))
def test_motion_split_anywhere_close_together_is_dropped(cut):
    out, f = feed_all(MOTION[:cut], MOTION[cut:], gap=0.001)
    assert out == b"" and f.held == b""


def test_motion_split_after_escape_with_a_long_gap_still_types_nothing():
    # The Escape goes through alone (it may be the Escape key); the report tail must not.
    out, _ = feed_all(MOTION[:1], MOTION[1:], gap=0.1)
    assert out == b"\x1b"


def test_escape_bracket_never_reaches_claude_as_escape():
    # Audit (Astra) finding 6: `ESC [` waits like a report head, and is dropped, never sent.
    assert feed_all(MOTION[:2], MOTION[2:], gap=0.1)[0] == b""
    out, f = feed_all(b"\x1b[", b"<35;1;1M", gap=1.5)
    assert out == b"" and f.held == b""


@pytest.mark.parametrize("cut", range(3, len(MOTION)))
def test_motion_split_after_the_mouse_prefix_waits_out_a_long_gap(cut):
    out, _ = feed_all(MOTION[:cut], MOTION[cut:], gap=0.5)
    assert out == b""


def test_a_held_mouse_prefix_is_dropped_when_nothing_follows():
    # A held prefix is never kept forever, and a report head is never typed into the prompt.
    f = relay.InputFilter()
    assert f.feed(b"\x1b[<35;10;5", 100.0) == b""
    assert f.deadline() == 100.0 + relay.HOLD_MOUSE_SECONDS
    assert f.flush(101.5) == b""
    assert f.held == b""
    assert f.feed(b"hi", 101.6) == b"hi"


def test_an_orphan_report_tail_that_never_finishes_is_dropped():
    f = relay.InputFilter()
    assert f.feed(b"\x1b", 100.0) == b""
    assert f.flush(100.1) == b"\x1b"
    assert f.feed(b"[<35;1", 100.2) == b""
    assert f.deadline() is None  # waits for its next byte, however long
    assert f.feed(b"x", 130.0) == b"x"  # a key ends it: the broken rest is dropped, the key kept


def test_a_dropped_heads_rest_is_dropped_however_late_and_split():
    # Audit (Astra) findings 1-3: no time limit once the rest has begun.
    f = relay.InputFilter()
    assert f.feed(b"\x1b[<35;4", 0.0) == b""
    assert f.flush(1.0) == b""
    assert f.feed(b"0", 1.2) == b""
    assert f.deadline() is None
    assert f.feed(b";12M", 30.0) == b""
    assert f.feed(b"\x1b[<35;4", 40.0) == b""
    assert f.flush(41.0) == b""
    assert f.feed(b"0;12M", 43.0) == b""  # first piece 2 s after the drop
    assert f.feed(b"ok", 44.0) == b"ok"


def test_a_dropped_head_is_forgotten_by_the_first_key_that_cannot_continue_it():
    f = relay.InputFilter()
    assert f.feed(b"\x1b[<35;40;12", 0.0) == b""
    assert f.flush(1.0) == b""
    assert f.feed(b"x", 500.0) == b"x"  # any delay: the next input decides
    assert f.feed(b"M", 501.0) == b"M"


def test_a_dropped_heads_rest_after_any_stall_is_dropped():
    # Astra re-read finding 2: a rest arriving after a very long stall.
    f = relay.InputFilter()
    assert f.feed(b"\x1b[<35;4", 0.0) == b""
    assert f.flush(1.0) == b""
    assert f.feed(b"0;12M", 12.0) == b""


def test_paste_markers_split_with_a_long_gap_keep_the_paste_whole():
    # Audit (Astra) finding 5 and re-read finding 5 (opener split after ESC [ 2).
    out, f = feed_all(b"\x1b[200~x\x1b[20", b"1~", gap=0.3)
    assert out == b"\x1b[200~x\x1b[201~" and not f.in_paste
    for cut in (3, 4, 5):
        out, f = feed_all(b"\x1b[200~"[:cut], b"\x1b[200~"[cut:] + b"<1;2;3M\x1b[201~", gap=1.5)
        assert out == b"\x1b[200~<1;2;3M\x1b[201~", cut


def test_output_carry_is_never_sent_half_when_idle():
    # Astra re-read findings 1 and 3: a cut `ESC[?10` waits for `03h`, however long.
    o = relay.OutputFilter()
    assert o.feed(b"x\x1b[?10") == b"x"
    assert o.carry == b"\x1b[?10"
    assert o.feed(b"03h") == b"\x1b[?1002h"
    long = b"\x1b[?1000;1002;1005;1015;1004;1006;1003"
    assert o.feed(long) == b""
    assert o.feed(b"h") == b"\x1b[?1000;1002;1005;1015;1004;1006;1002h"


def test_output_any_motion_request_becomes_button_motion():
    o = relay.OutputFilter()
    assert o.feed(b"hi\x1b[?1003h\x1b[?1006h") == b"hi\x1b[?1002h\x1b[?1006h"
    assert o.feed(b"\x1b[?1000;1003;1006h") == b"\x1b[?1000;1002;1006h"
    assert o.feed(b"\x1b[?01003h") == b"\x1b[?1002h"
    assert o.feed(b"x\x1b[?10") == b"x"
    assert o.feed(b"03h y") == b"\x1b[?1002h y"
    assert o.feed(b"\x1b[?1003l") == b"\x1b[?1002l"
    assert o.feed(b"end\x1b") == b"end"
    assert o.flush() == b"\x1b"


def test_a_report_tail_is_dropped_however_late_it_comes():
    # A bare report tail is never typed by a person, so no delay turns it into text.
    out, _ = feed_all(b"\x1b", b"[<35;10;5M", gap=3.0)
    assert out == b"\x1b"
    out, _ = feed_all(b"\x1b", b"[<0;10;5Mhi", gap=3.0)
    assert out == b"\x1bhi"


def test_text_after_an_orphan_window_is_not_dropped():
    out, _ = feed_all(b"\x1b", b"[hello", gap=1.5)
    assert out == b"\x1b[hello"


def test_a_report_in_pieces_past_every_window_never_reaches_claude():
    for pieces, gap in (((b"\x1b", b"[", b"<35;40;12M"), 0.2),
                        ((b"\x1b[<35;4", b"0;", b"12M"), 1.1),
                        ((b"\x1b", b"[", b"<35;40;", b"12M"), 0.4),
                        ((b"\x1b[<35;4", b"0;12M"), 1.2)):
        out, f = feed_all(*pieces, gap=gap)
        assert out in (b"", b"\x1b"), (pieces, gap, out)
        assert f.held == b"", (pieces, f.held)  # nothing kept back to leak later


def test_keys_after_an_abandoned_head_are_kept():
    assert feed_all(b"\x1b[<35;4", b"M", gap=1.2)[0] == b"M"
    # Astra re-read findings 6 and 9: digits and `;` show with the key that rules a report out.
    assert feed_all(b"\x1b[<35;4", b"123", b"x", gap=1.2)[0] == b"123x"
    assert feed_all(b"\x1b[<35;4", b"123", b";", b"x", gap=1.2)[0] == b"123;x"


def test_split_click_is_rejoined_whole():
    click = b"\x1b[<0;12;5M"
    assert feed_all(b"x" + click[:5], click[5:], gap=0.001)[0] == b"x" + click


def test_bare_escape_deadline_is_fixed_from_when_it_arrived():
    # The deadline does not move while other input or output arrives.
    f = relay.InputFilter()
    assert f.feed(b"\x1b", 100.0) == b""
    assert f.deadline() == 100.0 + relay.HOLD_KEY_SECONDS
    assert f.feed(b"", 100.02) == b""
    assert f.deadline() == 100.0 + relay.HOLD_KEY_SECONDS


def test_other_escape_sequences_are_not_held():
    for seq in (b"\x1b[A", b"\x1b[1;5C", b"\x1bOP", b"\x1b[I", b"\x1b<"):
        assert feed_all(seq)[0] == seq


def test_pasted_text_is_left_alone_even_if_it_looks_like_motion():
    # A paste passes through untouched, even when it contains mouse-motion bytes.
    paste = b"\x1b[200~log: " + MOTION + b" end\x1b[201~"
    assert feed_all(paste)[0] == paste
    out, f = feed_all(b"\x1b[200~a" + MOTION[:4], MOTION[4:] + b"\x1b[201~" + MOTION, gap=0.001)
    assert out == b"\x1b[200~a" + MOTION + b"\x1b[201~" and not f.in_paste


@pytest.mark.parametrize("cut", range(1, len(b"\x1b[200~")))
def test_paste_start_split_across_reads_still_protects_the_paste(cut):
    # A paste-start marker cut in two reads still protects the paste.
    start = b"\x1b[200~"
    out, f = feed_all(start[:cut], start[cut:] + MOTION + b"\x1b[201~", gap=0.001)
    assert out == start + MOTION + b"\x1b[201~" and not f.in_paste


@pytest.mark.parametrize("cut", range(1, len(b"\x1b[201~")))
def test_paste_end_split_across_reads_ends_the_paste(cut):
    # A paste-end marker cut in two reads still ends the paste: motion after it is dropped again.
    end = b"\x1b[201~"
    out, f = feed_all(b"\x1b[200~x" + end[:cut], end[cut:] + MOTION, gap=0.001)
    assert out == b"\x1b[200~x" + end and not f.in_paste


def test_orphan_tail_split_over_two_more_reads_is_dropped():
    # A mouse report whose tail arrives over several more reads is still dropped.
    out, f = feed_all(b"\x1b", b"[<35;", b"10;5M", gap=0.1)
    assert out == b"\x1b" and f.held == b""


def test_a_new_mouse_prefix_gets_its_own_hold_clock():
    # Each new mouse prefix starts its own hold timer.
    f = relay.InputFilter()
    assert f.feed(b"\x1b[<35;", 100.0) == b""
    assert f.feed(b"10;5M\x1b[<", 100.9) == b""
    assert f.deadline() == 100.9 + relay.HOLD_MOUSE_SECONDS


def test_exit_code_follows_the_shell_convention():
    assert relay.exit_code(0) == 0
    assert relay.exit_code(3 << 8) == 3
    assert relay.exit_code(signal.SIGTERM) == 128 + signal.SIGTERM


@pytest.mark.skipif(os.name != "posix", reason="needs a pty")
def test_relay_ends_its_child_and_restores_the_tty_on_sigterm(tmp_path):
    # No child is left running and the terminal goes back to cooked mode.
    import pty as _pty
    import termios
    pid_file = tmp_path / "child.pid"
    script = f"echo $$ > {pid_file}; exec sleep 30"
    pid, fd = _pty.fork()
    if pid == 0:
        os.execv(sys.executable, [sys.executable, str(_PATH), "/usr/bin/bash", "-c", script])
    for _ in range(400):
        if pid_file.exists() and pid_file.read_text().strip():
            break
        time.sleep(0.05)
    child = int(pid_file.read_text())
    kill_guard.claim(child)          # while its parent, the relay, is still ours to prove it by
    os.kill(pid, signal.SIGTERM)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 128 + signal.SIGTERM
    assert termios.tcgetattr(fd)[3] & termios.ICANON
    for _ in range(60):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        kill_guard.end_if_ours(child)
        pytest.fail("relay left its child running")
    os.close(fd)


@pytest.mark.skipif(os.name != "posix", reason="needs a pty")
def test_a_second_signal_during_cleanup_still_ends_a_child_that_ignores_hangup(tmp_path):
    # The child ignores SIGHUP, so cleanup must reach SIGKILL even
    # with a second TERM arriving while it waits.
    import pty as _pty
    pid_file = tmp_path / "child.pid"
    script = f"trap '' HUP; echo $$ > {pid_file}; while :; do sleep 1; done"
    pid, fd = _pty.fork()
    if pid == 0:
        os.execv(sys.executable, [sys.executable, str(_PATH), "/usr/bin/bash", "-c", script])
    # Whatever fails below (setup, a stuck cleanup, a wrong exit status, a surviving child),
    # the finally kills and reaps the relay and its child and closes the pty: a failure
    # reports, it never hangs the run or leaves an endless shell behind.
    child = None
    reaped = child_gone = False
    try:
        for _ in range(400):
            if pid_file.exists() and pid_file.read_text().strip():
                break
            time.sleep(0.05)
        child = int(pid_file.read_text())
        kill_guard.claim(child)
        os.kill(pid, signal.SIGTERM)
        time.sleep(0.5)
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        # Poll under a deadline: a relay stuck in cleanup must fail the test, not hang it.
        deadline = time.monotonic() + 15
        while True:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                reaped = True
                break
            if time.monotonic() > deadline:
                pytest.fail("relay did not finish cleanup after a second signal")
            time.sleep(0.05)
        assert os.waitstatus_to_exitcode(status) == 128 + signal.SIGTERM
        for _ in range(60):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                child_gone = True
                break
            time.sleep(0.05)
        else:
            pytest.fail("relay left its child running")
    finally:
        if child is None:   # setup failed before the pid was read: try the file once more
            try:
                child = int(pid_file.read_text())
            except (OSError, ValueError):
                pass
        for p, gone in ((pid, reaped), (child, child_gone)):
            if p is not None and not gone:
                kill_guard.end_if_ours(p)   # gone or not ours: left alone, the real failure shows
        if not reaped:
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
        os.close(fd)


@pytest.mark.skipif(os.name != "posix", reason="needs a pty")
def test_bad_log_path_does_not_break_the_relay(tmp_path):
    # A log path that cannot be opened must not stop the relay.
    import pty as _pty
    env = dict(os.environ, CLAUDE_RELAY_LOG=str(tmp_path / "missing" / "log.txt"))
    pid, fd = _pty.fork()
    if pid == 0:
        os.execve(sys.executable, [sys.executable, str(_PATH), "/usr/bin/bash", "-c", "exit 7"], env)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 7
    os.close(fd)


@pytest.mark.skipif(os.name != "posix", reason="needs a pty")
def test_a_report_tail_waiting_after_a_stall_is_not_typed(tmp_path):
    # 2026-12-16: while Claude streamed, the relay blocked writing its output; when it woke, it
    # flushed a held report head before reading the tail already waiting, so `;47M` was typed.
    import pty as _pty
    import threading
    log = tmp_path / "relay.log"
    env = dict(os.environ, CLAUDE_RELAY_LOG=str(log))
    r, w = os.pipe()  # the relay's stdout; left unread so its writes block
    # The flood is fully drained before teardown: under MSYS2 a writer still blocked on the
    # relay's pty when it closes is left stuck, so only an idle `sleep` is there to end.
    go = tmp_path / "go"
    flood = (f"while [ ! -e {go} ]; do sleep 0.02; done; "
             "head -c 2000000 /dev/zero; exec sleep 30")
    pid, fd = _pty.fork()
    if pid == 0:
        os.dup2(w, 1)
        os.execve(sys.executable, [sys.executable, str(_PATH), "/usr/bin/bash", "-c", flood], env)
    os.close(w)
    import select as _select

    got = [0]

    def drain():
        for chunk in iter(lambda: os.read(r, 1 << 20), b""):
            got[0] += len(chunk)

    reader = threading.Thread(target=drain, daemon=True)

    def drain_the_flood(seconds):
        if not reader.is_alive():
            reader.start()
        end = time.monotonic() + seconds
        while go.exists() and got[0] < 2000000 and time.monotonic() < end:
            time.sleep(0.1)

    def wait_for(check, what):
        end = time.monotonic() + 30       # a busy PC takes seconds to start the relay
        while not check():
            if time.monotonic() > end:
                pytest.fail(f"timed out waiting for {what}")
            time.sleep(0.01)

    try:
        import termios
        wait_for(lambda: not termios.tcgetattr(fd)[3] & termios.ICANON, "the relay's raw mode")
        os.write(fd, MOTION[:8])          # head: read and held
        held_at = time.monotonic()
        wait_for(lambda: b"held b'\\x1b[<35;10'" in log.read_bytes(), "the head to be held")
        go.touch()                        # start the flood; the unread pipe fills and blocks
        wait_for(lambda: _select.select([r], [], [], 0)[0], "the flood")
        time.sleep(0.1)
        if time.monotonic() - held_at > 0.8:
            pytest.skip("too slow to stage the stall inside the 1 s hold")
        os.write(fd, MOTION[8:])          # tail arrives during the stall, inside the hold
        time.sleep(1.8)                   # the stall outlasts the hold
        drain_the_flood(15)
        time.sleep(0.3)
    finally:
        # Also after a skip or a failure above: a relay whose flood is still blocked never exits.
        drain_the_flood(60)
        done = 0
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not done:
                os.kill(pid, sig)         # not reaped yet, so the number is still the relay's
            end = time.monotonic() + 20
            while not done and time.monotonic() < end:
                done, _ = os.waitpid(pid, os.WNOHANG)
                time.sleep(0.05)
        os.close(fd)
        assert done, f"the relay ({pid}) is still running after SIGKILL"
    text = log.read_bytes()
    assert b"timeout-flush" not in text
    assert b"-> send b'' held b''" in text


def test_without_a_tty_the_relay_just_runs_the_command():
    cp = subprocess.run([sys.executable, str(_PATH), "/usr/bin/bash", "-c", "echo ok; exit 4"],
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert (cp.stdout.strip(), cp.returncode) == ("ok", 4)


@pytest.mark.skipif(os.name != "posix", reason="needs a pty")
def test_relay_exits_when_child_leaves_a_grandchild_holding_the_pty(tmp_path):
    import pty as _pty
    import shlex

    pid_file = tmp_path / "grandchild.pid"
    # An ignored HUP survives exec, so closing the child's terminal will not end sleep.
    script = f"trap '' HUP; sleep 30 & echo $! > {shlex.quote(str(pid_file))}; exit 3"
    pid, fd = _pty.fork()
    if pid == 0:
        os.execv(sys.executable, [sys.executable, str(_PATH), "/usr/bin/bash", "-c", script])
    reaped = False
    try:
        deadline = time.monotonic() + 20         # a busy PC takes seconds to start the relay
        while time.monotonic() < deadline:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                reaped = True
                break
            time.sleep(0.02)
        assert reaped, "relay stayed alive after its child exited with code 3"
        assert os.waitstatus_to_exitcode(status) == 3
        # The relay must leave the grandchild alone.
        os.kill(int(pid_file.read_text()), 0)
    finally:
        # The grandchild has no parent left to prove whose it is, so nothing ends it here: it is a
        # `sleep 30` and leaves by itself.
        if not reaped:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        os.close(fd)


@pytest.mark.skipif(os.name != "posix", reason="needs a pty")
def test_relay_writes_the_childs_last_output_before_exiting(tmp_path):
    import pty as _pty

    output_file = tmp_path / "output.txt"
    expected = b"x" * 200000 + b"last line\n"
    script = "import sys; sys.stdout.buffer.write(b'x' * 200000 + b'last line\\n'); sys.exit(7)"
    pid, fd = _pty.fork()
    if pid == 0:
        with output_file.open("wb") as output:
            os.dup2(output.fileno(), 1)
        os.execv(sys.executable, [sys.executable, str(_PATH), sys.executable, "-c", script])
    reaped = False
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                reaped = True
                break
            time.sleep(0.02)
        assert reaped, "relay did not exit after its final output"
        assert os.waitstatus_to_exitcode(status) == 7
        assert output_file.read_bytes().replace(b"\r\n", b"\n") == expected
    finally:
        if not reaped:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        os.close(fd)

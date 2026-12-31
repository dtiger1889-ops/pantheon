"""Test-wide guard: no test may reach a real tmux server.

Why: the deck's panes fall back to the real `tmux` when no window source is injected,
and the queue pane asks tmux on every redraw. Run from a Claude Desktop session (Windows session 1)
against the user's live server (started over SSH, Windows session 0), each such call spawned a tmux
client that hung forever instead of failing; the 5-second cap in `tmuxctl.run` killed nothing (the
hung client outlives the kill), the clients piled up (five in an hour), and the live server wedged
-- the deck restart's `kill-session` hung behind them. So every test gets a tmux that answers
"not available" instantly. A test that genuinely wants the real thing marks itself
`@pytest.mark.real_tmux`, and tests/kill_guard.py refuses to start tmux for any other."""
from __future__ import annotations

import os
import signal
import subprocess

import pytest

from tests import kill_guard

kill_guard.install()

# pantheon/config.py works out the user's home folder once, as it is imported, and every default that
# names a real folder (`Config.claude_home`, `codex_home`) hangs off it: so not the real one.
NO_HOME = "C:/no-such-home-under-test"
_real_profile = os.environ.get("USERPROFILE")
os.environ["USERPROFILE"] = NO_HOME
try:
    from pantheon import config as _config  # noqa: E402,F401
finally:
    if _real_profile is None:
        del os.environ["USERPROFILE"]
    else:
        os.environ["USERPROFILE"] = _real_profile

from pantheon import tmuxctl  # noqa: E402


def _no_tmux(*args, tmux=None, check=False):
    argv = [tmuxctl.tmux_path(tmux), *args]
    if check:
        raise subprocess.CalledProcessError(1, argv, "", "tmux is disabled under the test suite")
    return subprocess.CompletedProcess(argv, 1, "", "tmux is disabled under the test suite")


def pytest_configure(config):
    config.addinivalue_line("markers", "real_tmux: let this test talk to a real tmux server")


@pytest.hookimpl(optionalhook=True)       # pytest-xdist's hook, asked by `-n auto`
def pytest_xdist_auto_num_workers(config):
    """Half the cores, 8 at most, for a whole run; none for named tests, where starting the workers
    costs more than it saves. An explicit `-n <count>` wins over both."""
    if any(not os.path.isdir(arg.split("::")[0]) for arg in config.args):
        return 0
    return max(1, min(8, (os.cpu_count() or 2) // 2))


@pytest.hookimpl(optionalhook=True)       # pytest-xdist's hook, in the run that started the workers
def pytest_testnodedown(node, error):
    """Say how a worker died. pytest-xdist only says the connection was lost, which is the same for
    a crash, a kill and a pipe closed under a worker that is still running."""
    if not error:
        return
    worker = node.gateway._io.popen
    try:
        code = worker.wait(timeout=10)
    except subprocess.TimeoutExpired:
        how = "it is still running: only its connection was lost"
    else:
        name = signal.Signals(-code).name if code < 0 else ""
        how = f"ended by signal {-code} ({name})" if code < 0 else f"exit code {code}"
    print(f"\n[{node.gateway.id}] worker pid {worker.pid}: {how}", flush=True)


@pytest.fixture(scope="session", autouse=True)
def _own_folder(tmp_path_factory):
    kill_guard.own_folder(tmp_path_factory.getbasetemp())


@pytest.fixture(autouse=True)
def _nothing_foreign_is_ended(request, monkeypatch):
    """A refused kill fails its test even when the code under test swallowed the error. Only a
    test marked `real_tmux` may start tmux or the launcher; in any other, the Python programs it
    starts load the guard too."""
    real = request.node.get_closest_marker("real_tmux") is not None
    monkeypatch.setattr(kill_guard, "real_tmux_allowed", real)
    if not real:
        guarded = kill_guard.child_env(os.environ)
        for name in (kill_guard.ENV, "PYTHONPATH"):
            monkeypatch.setenv(name, guarded[name])
    refused = kill_guard.refused
    before = len(refused)
    yield
    assert refused[before:] == []


@pytest.fixture(scope="session")
def _empty_home(tmp_path_factory):
    return tmp_path_factory.mktemp("empty-home")


@pytest.fixture(autouse=True)
def _home_is_never_real(monkeypatch, _empty_home):
    """The deck's session list falls back to `Path.home()/.claude` and `.codex`. With the real home,
    every deck test read the user's own conversations: private, and most of the test's run time."""
    real = os.path.expanduser("~/.gitconfig")
    if "GIT_CONFIG_GLOBAL" not in os.environ and os.path.exists(real):
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", real)     # tests that make commits need its name
    monkeypatch.setenv("HOME", str(_empty_home))
    # The checkout's own pantheon.toml names the real folders too; these beat it.
    monkeypatch.setenv("PANTHEON_CLAUDE_HOME", str(_empty_home / "no-claude"))
    monkeypatch.setenv("PANTHEON_CODEX_HOME", str(_empty_home / "no-codex"))
    yield


@pytest.fixture(autouse=True)
def _tmux_is_never_real(request, monkeypatch):
    if request.node.get_closest_marker("real_tmux"):
        yield
        return
    monkeypatch.setattr(tmuxctl, "run", _no_tmux)
    tmuxctl._WINDOWS_CACHE.clear()
    # A test that drives the real wrapper must not append to the project's state/tmux-commands.log;
    # tests of the log point this at their own file.
    monkeypatch.setattr(tmuxctl, "_command_log_path", None)
    # Nor may a deck under test start the real tmux feed helper (pantheon/tmuxfeed.py).
    from pantheon import tmuxfeed
    monkeypatch.setattr(tmuxfeed, "ensure_running", lambda *a, **k: None)
    yield
    tmuxctl._WINDOWS_CACHE.clear()


@pytest.fixture(autouse=True)
def _brief_delivery_check_is_off(monkeypatch):
    """A Claude launch checks that its briefing arrived by reading the new session's transcript
    under `Config.claude_home` (the real `~/.claude` by default) and the pane. No test may read the
    user's transcripts, and fake panes never show Claude working, so the check is off; the delivery
    tests in tests/test_providers.py turn it back on with their own `claude_home`."""
    from pantheon.providers import claude as claude_mod
    monkeypatch.setattr(claude_mod, "VERIFY_DELIVERY", False)
    yield


@pytest.fixture(autouse=True)
def _dispatch_memory_is_never_real(monkeypatch, _empty_home):
    """The Assistant auto-finds Claude Desktop's Dispatch memory under %APPDATA%; tests must not
    see the user's real notes (a test that wants memory passes `[assistant] memory` explicitly)."""
    from pantheon import assistant
    monkeypatch.setattr(assistant, "DISPATCH_SESSION_ROOTS", [_empty_home / "no-dispatch-here"])
    yield


@pytest.fixture(autouse=True)
def _stage_joins_in_tests(monkeypatch):
    """`stage.JOIN_PANES` is off on the live deck since 2026-09-27 (a join wedged tmux); the
    tests keep covering the join path against the fake tmux, so they turn it back on."""
    from pantheon import stage
    monkeypatch.setattr(stage, "JOIN_PANES", True)
    yield


@pytest.fixture(autouse=True)
def _model_usage_is_never_real(request, monkeypatch):
    """The model picker ranks by when each model was last used, read from the live
    `~/.claude/projects` transcripts by default (`Config.claude_home`). A test must never see
    The user's real history, or the order on screen would change from one day to the next: every
    test starts with no usage at all, and a test that wants some patches `load_usage` itself."""
    from pantheon import model_picker

    monkeypatch.setattr(model_picker, "load_usage", lambda cfg: {"claude": {}, "codex": {}})
    model_picker._MEMO.clear()
    monkeypatch.setattr(model_picker, "_FOUND", {"claude": (), "codex": ()})   # nor its new models
    yield


@pytest.fixture(autouse=True)
def _account_usage_is_never_real(monkeypatch, _empty_home):
    """The usage collector may read the account's usage from Anthropic with Claude Code's login
. No test may touch the network or
    the real login on this PC: the default login path points at a folder that does not exist, and
    the default HTTP layer fails the test. Tests of the reader inject a fake login file and a fake
    HTTP function of their own."""
    from pantheon.hud import account

    missing = _empty_home / "absent" / "login.json"
    monkeypatch.setattr(account, "default_credentials_path", lambda cfg: missing)

    def _no_network(*args, **kwargs):
        raise AssertionError("a test tried to reach the real usage endpoint")

    monkeypatch.setattr(account, "http_get", _no_network)
    yield

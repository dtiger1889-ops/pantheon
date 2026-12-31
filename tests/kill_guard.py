"""No test may end a process it cannot prove is its own.

Python reports every signal and every program start to its audit hooks, whichever function was used
(`os.kill`, `Popen.kill`, `subprocess`, `os.exec*`, `os.posix_spawn`, `os.system`), and a hook that
raises stops it. tests/conftest.py installs one here; it cannot be taken out again.

A signal is sent only when all of these hold, read from /proc at that moment:

  * the process started after this test run did, so nothing that was already open can be hit;
  * it descends from this run, or it was claimed while that was provable (a descendant, a process
    under a tmux server that answered on a socket in this run's own folder, or one that carries a
    test's own temp folder as its TMUX_TMPDIR). A claimed process is
    held open for the rest of the run, so Windows cannot give its number to another program.

Anything else raises `ForeignKill`, sends nothing, and fails the test. Programs are an allowlist: a
few system programs, files of this checkout and files in this run's own temp folder. `taskkill` runs
only for one claimed process, never for its tree. tmux and the launcher start only in a test marked
`real_tmux`, and only on a socket in this run's own folder.

Python programs a test starts load the same guard (tests/guard_site). A shell cannot, so its command,
its script, the scripts those name by full path and the variables a test hands it may not contain
anything that ends processes. A script found only through a variable is not followed. What a
real throwaway deck runs inside its own tmux server is not watched: that is why those tests are
marked, and why their server has to be on its own socket.
"""
from __future__ import annotations

import errno
import importlib.util
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple, Optional

PROC = Path("/proc")
ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "tests" / "guard_site"
ENV = "PANTHEON_TEST_GUARD"        # "<pid>:<own folder>" of the run, for the Python programs it starts
_send = os.kill


def _load_winproc():
    """pantheon/winproc.py by its path: a program under test may have a `pantheon` of its own."""
    spec = importlib.util.spec_from_file_location("_guard_winproc", ROOT / "pantheon" / "winproc.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_winproc = _load_winproc()
_hold = _winproc.hold
_created = _winproc.created


class Claim(NamedTuple):
    winpid: int
    held: object                   # kept open on purpose: see the module text


refused: list[str] = []            # every refusal, so one swallowed by an `except` still fails the test
_claimed: dict[int, Claim] = {}
_run_started: dict[tuple, Optional[int]] = {}
_own_folder: Optional[Path] = None
_root_pid = os.getpid()            # the test process; in a program it started, still the test process
_installed_in: Optional[int] = None
real_tmux_allowed = False          # conftest.py turns it on only inside a test marked real_tmux


class ForeignKill(AssertionError):
    """A test tried to end something it cannot prove is its own. Nothing was sent."""


def _refuse(what: str):
    refused.append(what)
    raise ForeignKill(f"refused, nothing was ended: {what}")


# ------------------------------------------------------------------ what /proc says


def _number(pid: int, name: str) -> Optional[int]:
    try:
        return int((PROC / str(pid) / name).read_text(encoding="utf-8", errors="replace").strip())
    except (OSError, ValueError):
        return None


def _started(pid: int) -> Optional[int]:
    """Field 22 of /proc/<pid>/stat: the start time in clock ticks since boot."""
    try:
        text = (PROC / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        return int(text.rsplit(")", 1)[-1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _is_newer_than_this_run(pid: int) -> bool:
    key = (PROC, _root_pid)
    if _run_started.get(key) is None:                  # it never changes, and `stat` is slow to read
        _run_started[key] = _started(_root_pid)
    mine, theirs = _run_started[key], _started(pid)
    return mine is not None and theirs is not None and theirs >= mine


def _is_under(pid: int, top: int) -> bool:
    seen = set()
    while pid and pid > 1 and pid not in seen:
        seen.add(pid)
        pid = _number(pid, "ppid") or 0
        if pid == top:
            return True
    return False


def is_ours(pid: int) -> bool:
    if pid <= 1 or pid == _root_pid:
        return False
    winpid = _number(pid, "winpid")
    if not winpid:
        return False
    claimed = _claimed.get(pid)
    if claimed is not None and claimed.winpid == winpid:
        return True               # proven when it was claimed, and held since: the number is still its
    return _is_newer_than_this_run(pid) and _is_under(pid, _root_pid)


# ------------------------------------------------------------------ what tests call


def _remember(pid: int, proven) -> bool:
    """Hold the process open, then look again: only what is still true while it is held counts."""
    winpid = _number(pid, "winpid")
    held = _hold(winpid) if winpid else None
    if held is None:
        return False
    if _number(pid, "winpid") != winpid or not _is_newer_than_this_run(pid) or not proven():
        held.close()
        return False
    old = _claimed.get(pid)
    if old is not None:
        old.held.close()
    _claimed[pid] = Claim(winpid, held)
    return True


def claim(pid: int) -> bool:
    """Remember a descendant of this run, so it can still be ended after its parent has gone."""
    return _remember(pid, lambda: is_ours(pid))


def claim_own_server(tmux: str, socket: str, env=None) -> Optional[int]:
    """Remember the tmux server that answers on `socket`, which has to be in this run's own folder:
    no other server can be listening there. Returns its pid, None when no server answers."""
    if not _in_own_folder(socket):
        _refuse(f"claim the tmux server on {socket} (not in this run's folder)")
    def ask() -> int:
        cp = subprocess.run([tmux, "-S", socket, "display-message", "-p", "#{pid}"], env=env,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
        text = (cp.stdout or "").strip()
        return int(text) if cp.returncode == 0 and text.isdigit() else 0
    pid = ask()
    # Asked again while the process is held: the same answer now is about the process held.
    return pid if pid and _remember(pid, lambda: _exename(pid) == "tmux" and ask() == pid) else None


def claim_under_server(server_pid: Optional[int], proc: dict) -> bool:
    """Remember a process under a claimed tmux server, which is outside this run's own process tree.
    Only while its parents lead to that server, so before the server is ended."""
    server, pid = _claimed.get(server_pid or 0), proc["msys_pid"]
    if server is None or _number(pid, "winpid") != proc["winpid"]:
        return False
    return _remember(pid, lambda: _number(server_pid, "winpid") == server.winpid
                     and _is_under(pid, server_pid))


def claim_started_in(folder: str) -> list[int]:
    """Remember every process that carries TMUX_TMPDIR=<folder>, one test's own temp folder: only
    what that test's deck started has it, so this holds even when a process has lost its parent."""
    if not _in_own_folder(folder):
        _refuse(f"claim what was started in {folder} (not in this run's folder)")
    mark = f"TMUX_TMPDIR={folder}"

    def carries(pid: int) -> bool:
        try:
            text = (PROC / str(pid) / "environ").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        return mark in text.split("\0")
    # Under MSYS2 a process is interrupted to hand over its environment, so only the possible ones
    # are asked: never one that was open before this run, a test worker or what a worker started.
    # The parents are read once: /proc is slow here, and this runs after every real-deck test.
    parents = {int(entry.name): _number(int(entry.name), "ppid") or 0
               for entry in PROC.iterdir() if entry.name.isdigit()}
    tests = {_root_pid, parents.get(_root_pid, 0)} - {0, 1}

    def is_the_runners(pid: int) -> bool:
        seen = set()
        while pid > 1 and pid not in seen:
            if pid in tests:
                return True
            seen.add(pid)
            pid = parents.get(pid, 0)
        return False
    # Windows' own start time only picks whom to ask: it is there at once, where one /proc/<pid>/stat
    # takes some 35 ms. `_remember` still decides by `stat`, for the few that carry the mark.
    since = _created(_number(_root_pid, "winpid"))

    def may_be_newer(pid: int) -> bool:
        at = _created(_number(pid, "winpid"))
        return since is None or at is None or at >= since
    asked = [pid for pid in parents if not is_the_runners(pid) and may_be_newer(pid)]
    return [pid for pid in asked if carries(pid) and _remember(pid, lambda: carries(pid))]


def end_if_ours(pid: Optional[int]) -> bool:
    """SIGKILL `pid` when it is provably this run's; otherwise leave it alone. For cleanup code."""
    if pid is None or not claim(pid):                  # held open until the signal is sent
        return False
    try:
        _send(pid, signal.SIGKILL)
    except OSError:
        return False
    return True


# ------------------------------------------------------------------ the checks


def check_kill(pid: int, sig: int) -> None:
    """Raise `ForeignKill` unless `pid` is this run's. Signal 0 only asks whether it exists."""
    if sig == 0:
        return
    if pid <= 0:
        _refuse(f"os.kill({pid}, {sig}): a process group, not one process")
    exists = _number(pid, "winpid") is not None
    if exists and not is_ours(pid):
        exists = _number(pid, "winpid") is not None    # or did it exit while it was being looked at?
        if exists:
            _refuse(f"os.kill({pid}, {sig})")
    # Held open from here on, so the number stays this process's until the signal is sent. One that
    # cannot be held is gone. Only a child this process has not reaped yet keeps its number anyway;
    # for any other the call must not go out at all, as somebody else may get the number first.
    if not (exists and claim(pid)) and _number(pid, "ppid") != os.getpid():
        raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))


def _name(program: str) -> str:
    return program.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")


def _exename(pid: int) -> str:
    try:
        return _name((PROC / str(pid) / "exename").read_text(encoding="utf-8", errors="replace").strip())
    except OSError:
        return ""


_SHELLS = {"bash", "sh", "dash"}
_POWERSHELLS = {"powershell", "pwsh"}
_PROGRAMS = _SHELLS | _POWERSHELLS | {
    "git", "cygpath", "sleep", "true",
    "uname", "file"}                                   # Python's own `platform` module asks these two
_SYSTEM = ("/usr/", "/bin/", "/mingw64/", "/ucrt64/", "/c/windows/", "c:/windows/",
           "/c/program files/", "c:/program files/")
# Shell code that ends things (any "...kill" word except `kill -0`, which only asks, and names like
# "skill"), or that stops the deck through its launcher.
_ENDS_THINGS = re.compile(r"(?<!s)kill(?!\s+-0\b)|Stop-Process|TerminateProcess"
                          r"|pantheon\S*\s+--(?:stop|restart)", re.IGNORECASE)
# A test's temp folder is named after the test, and a checkout after its branch: not code.
_OWN_PATHS = re.compile(r"[^\s\"';]*pytest-of-[^\s\"';]*|" + re.escape(str(ROOT)))


def _ends_things(text: str) -> bool:
    return _ENDS_THINGS.search(_OWN_PATHS.sub("", text)) is not None


def _in_own_folder(path) -> bool:
    if _own_folder is None or not str(path).startswith("/"):
        return False
    try:
        return Path(path).resolve().is_relative_to(_own_folder)
    except OSError:
        return False


def _is_own_file(path: str) -> bool:
    """A file of this checkout, or one a test of this run wrote into its temp folder."""
    if not path.startswith("/"):
        return False
    try:
        return Path(path).resolve().is_relative_to(ROOT) or _in_own_folder(path)
    except OSError:
        return False


def _is_verified_taskkill(args: list[str]) -> bool:
    """`taskkill //F //PID <n>` and nothing else, for a claimed process that still holds <n>."""
    if len(args) != 3 or [a.lstrip("/").upper() for a in args[:2]] != ["F", "PID"]:
        return False
    return any(str(c.winpid) == args[2] and is_ours(pid) and _number(pid, "winpid") == c.winpid
               for pid, c in list(_claimed.items()))


def _locate(program: str, cwd, env) -> Optional[str]:
    """The file the system would start: a relative path counts from the child's own folder, a bare
    name is looked up on the child's own PATH."""
    slashed = program.replace("\\", "/")
    if re.match(r"^[a-zA-Z]:/", slashed) or slashed.startswith("/"):
        return slashed
    if "/" in slashed:
        return os.path.normpath(os.path.join(os.path.abspath(os.fsdecode(cwd or ".")), slashed))
    return shutil.which(slashed, path=env.get("PATH", os.defpath))


def _script_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _is_shell_script(path: str) -> bool:
    first = _script_text(path).split("\n", 1)[0]
    words = first[2:].split() if first.startswith("#!") else []
    return any(_name(w) in _SHELLS for w in words[:2])        # `#!/bin/sh`, `#!/usr/bin/env bash`


def _scripts_named_in(texts: list[str]) -> list[str]:
    """The text of every shell script of ours that `texts` name by full path, and of those they
    name in turn."""
    found, seen, todo = [], set(), list(texts)
    while todo:
        for path in re.findall(r"/[^\s\"'`;|&()<>$]+", todo.pop()):
            if path not in seen and _is_own_file(path) and os.path.isfile(path) and _is_shell_script(path):
                found.append(_script_text(path))
                todo.append(found[-1])
            seen.add(path)
    return found


def _private_tmpdir(env) -> bool:
    """Whether tmux, given no `-S`, would use a socket in this run's folder. The folder has to be
    there: tmux falls back to /tmp, where the user's server is, when TMUX_TMPDIR does not exist."""
    folder = env.get("TMUX_TMPDIR") or ""
    return (not env.get("TMUX") and _in_own_folder(folder) and os.path.isdir(folder)
            and _in_own_folder(f"{folder}/tmux-{os.geteuid()}/default"))


def _check_shell(args: list[str], env, line: str) -> None:
    """`args` = what follows the shell's own name."""
    files = [a for a in args if a.startswith("/") and os.path.isfile(a)]
    texts = [a for a in args if a not in files]
    for path in files:
        if not _is_own_file(path) and not path.startswith(_SYSTEM) and path != sys.executable:
            _refuse(f"{line} (runs a file that is not this run's: {path})")
        if _is_shell_script(path):
            texts.append(_script_text(path))
    texts += [v for k, v in env.items() if os.environ.get(k) != v]
    if not real_tmux_allowed:              # a marked test's scripts do run the launcher
        texts += _scripts_named_in(texts)
    if any(_ends_things(t) for t in texts):
        _refuse(line)


def _check_tmux(args: list[str], env, line: str) -> None:
    if args == ["-V"]:
        return
    if not real_tmux_allowed:
        _refuse(f"{line} (this test is not marked real_tmux)")
    if args[:1] == ["-S"] and len(args) > 1:
        private = _in_own_folder(args[1])
    else:                          # a socket by name, or the default one: both live in TMUX_TMPDIR
        private = _private_tmpdir(env)
    if not private:
        _refuse(f"{line} (its socket is not in this run's folder)")


def check_program(program, argv=None, cwd=None, env=None) -> None:
    """Raise `ForeignKill` when starting `program` could end something that is not this run's."""
    def text(value) -> str:
        return os.fsdecode(value) if isinstance(value, (bytes, os.PathLike)) else str(value)

    if isinstance(argv, (str, bytes, os.PathLike)):
        argv = [argv]
    args = [text(a) for a in (argv if argv is not None else [program])][1:]
    program = text(program)
    env = os.environ if env is None else {text(k): text(v) for k, v in dict(env).items()}
    line = " ".join([program, *args])[:300]
    name = _name(program)
    if name == "taskkill":
        if not _is_verified_taskkill(args):
            _refuse(line)
        return
    path = _locate(program, cwd, env)
    if path is None:
        return                                         # no such program: the start itself fails
    if name == "tmux" and not _in_own_folder(path):
        return _check_tmux(args, env, line)
    if name == "pantheon":
        if not real_tmux_allowed:
            _refuse(f"{line} (this test is not marked real_tmux)")
        if not _private_tmpdir(env) or env.get("PANTHEON_SESSION") in (None, "", "pantheon"):
            _refuse(f"{line} (would reach the live deck)")
        return
    if path == sys.executable:
        # Python reads PYTHONPATH, and so loads the guard, unless told not to.
        guarded = env.get(ENV) and not any(re.match(r"^-[a-zA-Z]*[IES]", a) for a in args[:3])
        if not guarded and not real_tmux_allowed:
            code = [*args, *(_script_text(a) for a in args if _is_own_file(a) and os.path.isfile(a))]
            if any(_ends_things(c) for c in code):
                _refuse(f"{line} (Python without the guard)")
        return
    if name in _PROGRAMS and path.lower().startswith(_SYSTEM):
        if name in _SHELLS | _POWERSHELLS:
            _check_shell(args, env, line)
        return
    if not _is_own_file(path):
        if os.path.exists(path):
            _refuse(f"{line} (not on the list of programs a test may start)")
        return
    if _is_shell_script(path):
        _check_shell([path, *args], env, line)


# ------------------------------------------------------------------ the hook


def _on_group(pgid, sig):
    _refuse(f"os.killpg({pgid}, {sig})")


def _on_symbol(_library, name):
    if name == "TerminateProcess":
        _refuse("TerminateProcess")


def _on_system(command):
    _refuse(f"os.system({command!r})")


def _on_exec(path, args, env):
    try:
        check_program(path, args, None, env)
    except ForeignKill as exc:
        if os.getpid() != _installed_in:       # a forked copy of the test process must not go on
            os.write(2, f"{exc}\n".encode())
            os._exit(97)
        raise


_EVENTS = {
    "os.kill": check_kill,
    "os.killpg": _on_group,
    "os.system": _on_system,
    "os.exec": _on_exec,
    "os.posix_spawn": lambda path, argv, env: check_program(path, argv, None, env),
    "subprocess.Popen": check_program,
    "ctypes.dlsym": _on_symbol,
}


def _hook(event, args):
    check = _EVENTS.get(event)
    if check is not None:
        check(*args)


def child_env(env) -> dict:
    """`env` with what makes a Python program load this guard as it starts."""
    out = dict(env)
    out[ENV] = f"{_root_pid}:{_own_folder or ''}"
    paths = [p for p in out.get("PYTHONPATH", "").split(":") if p and p != str(SITE)]
    out["PYTHONPATH"] = ":".join([str(SITE), *paths])
    return out


_real_popen_init = subprocess.Popen.__init__


def _popen_init(self, args, *rest, **kwargs):
    """A test that builds its child's environment from nothing still hands it the guard."""
    env = kwargs.get("env")
    if env is not None and not real_tmux_allowed and all(isinstance(k, str) for k in env):
        kwargs["env"] = child_env(env)
    return _real_popen_init(self, args, *rest, **kwargs)


def install() -> None:
    global _installed_in
    if _installed_in is None:
        _installed_in = os.getpid()
        subprocess.Popen.__init__ = _popen_init
        sys.addaudithook(_hook)


def own_folder(path) -> None:
    """The temp folder that belongs to this run alone."""
    global _own_folder
    _own_folder = Path(path).resolve() if path else None


def install_in_child(value: str) -> None:
    """In a Python program a test started (tests/guard_site/sitecustomize.py)."""
    global _root_pid
    pid, _, folder = value.partition(":")
    _root_pid = int(pid)
    own_folder(folder)
    install()

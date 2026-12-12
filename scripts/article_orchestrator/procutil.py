"""Run a command in its own process group with a hard timeout (stdlib only, Python 3.9).

Limits, stated: the whole process group is killed (SIGTERM, then SIGKILL after KILL_GRACE_S), even when the
leader already exited and a grandchild still holds the pipes. A descendant that calls setsid() leaves the group
and is not killed. Worst-case overshoot past `timeout` is KILL_GRACE_S + PIPE_GRACE_S.
"""
import os
import signal
import subprocess
import time

try:
    from . import tools
except ImportError:  # pragma: no cover
    import tools

KILL_GRACE_S = 1.0
PIPE_GRACE_S = 1.0


class ProcTimeout(Exception):
    def __init__(self, message, stdout="", stderr="", seconds=None):
        Exception.__init__(self, message)
        self.stdout = stdout
        self.stderr = stderr
        self.seconds = seconds


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, OSError):
        return False


def kill_group(pgid, proc=None, grace_s=KILL_GRACE_S):
    """SIGTERM then SIGKILL to the group pgid (== leader pid with start_new_session), leader alive or not."""
    for sig, wait in ((signal.SIGTERM, grace_s), (signal.SIGKILL, KILL_GRACE_S)):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, OSError):
            break
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if proc is not None:
                proc.poll()  # reap the leader so it does not look alive as a zombie
            if not group_alive(pgid) or _only_zombies(proc, pgid):
                return
            time.sleep(0.02)


def _only_zombies(proc, pgid):
    return proc is not None and proc.poll() is not None and not group_alive(pgid)


def run_group(argv, timeout, input_text=None, env=None, cwd=None):
    """Return (returncode, stdout, stderr). Raise ProcTimeout after killing the whole group."""
    if timeout is None or timeout <= 0:
        raise ProcTimeout("no time left before start", seconds=0.0)
    t0 = time.monotonic()
    env = tools.child_env(env)  # PATH = configured tool dirs + the given PATH + the fallback dirs (tools.py)
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=cwd,
        universal_newlines=True,
        start_new_session=True,
    )
    pgid = proc.pid  # start_new_session makes the child a group leader: pgid == pid, valid after it exits
    try:
        out, err = proc.communicate(input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(pgid, proc)
        try:
            out, err = proc.communicate(timeout=PIPE_GRACE_S)
        except Exception:
            out, err = "", ""
            for f in (proc.stdout, proc.stderr):
                try:
                    f.close()
                except Exception:
                    pass
        raise ProcTimeout("timeout after %ss" % timeout, out or "", err or "", time.monotonic() - t0)
    if group_alive(pgid):  # leader finished normally but left background children in the group
        kill_group(pgid, proc, grace_s=0.2)
    return proc.returncode, out, err

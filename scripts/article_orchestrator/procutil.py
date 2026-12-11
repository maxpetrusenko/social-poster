"""Run a command in its own process group with a hard timeout (stdlib only, Python 3.9)."""
import os
import signal
import subprocess
import time


class ProcTimeout(Exception):
    def __init__(self, message, stdout="", stderr="", seconds=None):
        Exception.__init__(self, message)
        self.stdout = stdout
        self.stderr = stderr
        self.seconds = seconds


def kill_group(proc, grace_s=1.0):
    """SIGTERM then SIGKILL to the whole process group, so grandchildren die with the child."""
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, OSError):
        pgid = None
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            if pgid is not None:
                os.killpg(pgid, sig)
            else:
                proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            return
        deadline = time.monotonic() + (grace_s if sig == signal.SIGTERM else 5.0)
        while time.monotonic() < deadline:
            if proc.poll() is not None and not _group_alive(pgid):
                return
            time.sleep(0.02)


def _group_alive(pgid):
    if pgid is None:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def run_group(argv, timeout, input_text=None, env=None, cwd=None):
    """Return (returncode, stdout, stderr). Raise ProcTimeout after killing the whole group."""
    if timeout is None or timeout <= 0:
        raise ProcTimeout("no time left before start", seconds=0.0)
    t0 = time.monotonic()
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
    try:
        out, err = proc.communicate(input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except Exception:
            out, err = "", ""
        raise ProcTimeout("timeout after %ss" % timeout, out or "", err or "", time.monotonic() - t0)
    # a finished leader can leave background children in the group; clean them up
    if _group_alive(proc.pid):
        kill_group(proc, grace_s=0.2)
    return proc.returncode, out, err

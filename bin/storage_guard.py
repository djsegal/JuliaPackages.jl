"""Stop a catalog worker before it consumes Sandia's disk reserve."""
from contextlib import suppress
import os
import shutil
import signal
import subprocess
import time


FLOOR = 50_000_000_000
STOP_AT = FLOOR + 2_000_000_000


def run_guarded(command, path, timeout, log=None, julia_count=None, cwd=None, env=None, reserve_bytes=0, quota_check=None):
    stop_at = STOP_AT + reserve_bytes
    if shutil.disk_usage(path).free < stop_at:
        return "disk_floor"
    started = time.monotonic()
    process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT if log else None,
                               start_new_session=True, cwd=cwd, env=env)

    def exit_status():
        return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)

    def signal_group(signum):
        with suppress(ProcessLookupError):
            try:
                os.killpg(process.pid, signum)
            except PermissionError:
                if exit_status() is None:
                    os.kill(process.pid, signum)

    failure = None
    next_quota_check = started
    try:
        while (status := exit_status()) is None:
            if shutil.disk_usage(path).free < stop_at:
                failure = "disk_floor"
            elif julia_count is not None and julia_count() > 2:
                failure = "julia_limit"
            elif time.monotonic() - started > timeout:
                failure = "timeout"
            if failure:
                return failure
            if quota_check and time.monotonic() >= next_quota_check:
                if quota_check():
                    return "job_quota"
                next_quota_check = time.monotonic() + 2
            time.sleep(0.5)
        if quota_check and quota_check():
            return "job_quota"
        return "verified" if status.si_code == os.CLD_EXITED and status.si_status == 0 else "worker_exit"
    finally:
        # Keep the original PID reserved until its process group is cleaned up.
        signal_group(signal.SIGTERM)
        deadline = time.monotonic() + 5
        while exit_status() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        signal_group(signal.SIGKILL)
        process.wait()

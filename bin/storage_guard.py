"""Stop a catalog worker before it consumes Sandia's disk reserve."""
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
    failure = None
    next_quota_check = started
    try:
        while process.poll() is None:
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
        return "verified" if process.returncode == 0 else "worker_exit"
    finally:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=5)
            except ProcessLookupError:
                process.wait()
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()

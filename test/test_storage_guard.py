import os
from pathlib import Path
import select
import signal
import sys
from unittest import TestCase
from unittest.mock import patch

from storage_guard import run_guarded


class StorageGuardTest(TestCase):
    def test_completed_worker_stays_unreaped_during_group_cleanup(self):
        def signal_completed_worker(pid, _signal):
            status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            self.assertEqual(status.si_status, 0)
            raise PermissionError

        with (patch("storage_guard.STOP_AT", 0),
              patch("storage_guard.os.killpg", side_effect=signal_completed_worker)):
            self.assertEqual(run_guarded(["/usr/bin/true"], Path.cwd(), 20), "verified")

    def test_terminates_a_child_that_outlives_the_job(self):
        worker = """
import subprocess
import sys

child = subprocess.Popen([sys.executable, "-c", '''
import signal
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("ready", flush=True)
time.sleep(30)
'''], stdout=subprocess.PIPE)
assert child.stdout.readline() == b"ready\\n"
print(child.pid, flush=True)
"""
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb", buffering=0) as output, os.fdopen(write_fd, "wb") as log:
            with patch("storage_guard.STOP_AT", 0):
                result = run_guarded([sys.executable, "-c", worker], Path.cwd(), 20, log=log)
            log.close()
            self.assertEqual(result, "verified")
            child_pid = int(output.readline())
            if not select.select([output], [], [], 2)[0]:
                os.kill(child_pid, signal.SIGKILL)
                self.fail("Guarded job left a child process holding its output open")
            self.assertEqual(output.read(), b"")

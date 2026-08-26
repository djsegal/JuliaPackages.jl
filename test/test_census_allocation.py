from pathlib import Path
import subprocess
from unittest import TestCase, main
from unittest.mock import patch

from build_census import allocated_bytes


class CensusAllocationTest(TestCase):
    command = ["du", "-sk", "/capsule/depot", "/capsule/work"]
    success = subprocess.CompletedProcess(command, 0, "12\t/capsule/depot\n24\t/capsule/work\n", "")

    def run_measurement(self):
        return allocated_bytes(Path("/capsule/depot"), Path("/capsule/work"))

    def test_interrupted_measurement_discards_partial_output(self):
        interrupted = subprocess.CalledProcessError(1, self.command, output="1\t/capsule/depot\n",
                                                    stderr="du: /capsule/work: Interrupted system call\n")
        with patch("build_census.subprocess.run", side_effect=[interrupted, self.success]) as run:
            self.assertEqual(self.run_measurement(), 36 * 1024)
        self.assertEqual([call.args[0] for call in run.call_args_list], [self.command, self.command])
        self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "C")

    def test_persistent_interruption_fails_closed(self):
        interrupted = subprocess.CalledProcessError(1, self.command,
                                                    stderr="du: /capsule/work: Interrupted system call\n")
        with patch("build_census.subprocess.run", side_effect=interrupted) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                self.run_measurement()
        self.assertEqual(run.call_count, 3)

    def test_other_errors_remain_failures(self):
        mixed = subprocess.CalledProcessError(1, self.command, stderr=(
            "du: /capsule/work: Interrupted system call\n"
            "du: /capsule/depot: Permission denied\n"))
        with patch("build_census.subprocess.run", side_effect=mixed) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                self.run_measurement()
        self.assertEqual(run.call_count, 1)

    def test_removed_child_retries_but_missing_root_fails(self):
        child = subprocess.CalledProcessError(1, self.command, output="1\t/capsule/depot\n",
                                              stderr="du: /capsule/work/pack.tmp: No such file or directory\n")
        with patch("build_census.subprocess.run", side_effect=[child, self.success]) as run:
            self.assertEqual(self.run_measurement(), 36 * 1024)
        self.assertEqual(run.call_count, 2)

        root = subprocess.CalledProcessError(1, self.command, stderr="du: /capsule/work: No such file or directory\n")
        with patch("build_census.subprocess.run", side_effect=root) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                self.run_measurement()
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    main()

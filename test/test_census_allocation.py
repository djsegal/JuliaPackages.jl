from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

from build_census import AllocationError, allocated_bytes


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
            with self.assertRaises(AllocationError):
                self.run_measurement()
        self.assertEqual(run.call_count, 3)

    def test_other_errors_remain_failures(self):
        mixed = subprocess.CalledProcessError(1, self.command, stderr=(
            "du: /capsule/work: Interrupted system call\n"
            "du: /capsule/depot: Permission denied\n"))
        with patch("build_census.subprocess.run", side_effect=mixed) as run:
            with self.assertRaises(AllocationError):
                self.run_measurement()
        self.assertEqual(run.call_count, 1)

    def test_vanished_child_retries_the_measurement(self):
        for stderr in ("du: /capsule/work/pack.tmp: No such file or directory\n",
                       "du: cannot access '/capsule/work/depot/logs/jl_DWPg4S': No such file or directory\n",
                       "du: cannot read directory '/capsule/work/depot/logs/jl_TCORK5': No such file or directory\n"):
            child = subprocess.CalledProcessError(1, self.command, output="1\t/capsule/depot\n24\t/capsule/work\n",
                                                  stderr=stderr)
            with patch("build_census.subprocess.run", side_effect=[child, self.success]) as run:
                self.assertEqual(self.run_measurement(), 36 * 1024)
            self.assertEqual(run.call_count, 2)

    def test_removed_child_is_zero_but_missing_root_fails(self):
        child = subprocess.CalledProcessError(1, self.command, output=self.success.stdout,
                                              stderr="du: /capsule/work/pack.tmp: No such file or directory\n")
        with patch("build_census.subprocess.run", side_effect=child) as run:
            self.assertEqual(self.run_measurement(), 36 * 1024)
        self.assertEqual(run.call_count, 3)

        gnu_root = subprocess.CalledProcessError(
            1, self.command, stderr="du: cannot access '/capsule/work': No such file or directory\n")
        with patch("build_census.subprocess.run", side_effect=gnu_root) as run:
            with self.assertRaises(AllocationError):
                self.run_measurement()
        self.assertEqual(run.call_count, 1)

        root = subprocess.CalledProcessError(1, self.command, stderr="du: /capsule/work: No such file or directory\n")
        with patch("build_census.subprocess.run", side_effect=root) as run:
            with self.assertRaises(AllocationError):
                self.run_measurement()
        self.assertEqual(run.call_count, 1)

    def test_sibling_disappears_during_measurement(self):
        real_run = subprocess.run
        with TemporaryDirectory() as parent, TemporaryDirectory(dir=parent) as sibling:
            own = Path(parent) / "shard-own"
            own.mkdir()
            (own / "payload").write_bytes(b"sample")
            expected = allocated_bytes(own)

            def measure(command, **options):
                self.assertEqual(command, ["du", "-sk", str(own)])
                Path(sibling).rmdir()
                return real_run(command, **options)

            with patch("build_census.subprocess.run", side_effect=measure):
                self.assertEqual(allocated_bytes(own), expected)


if __name__ == "__main__":
    main()

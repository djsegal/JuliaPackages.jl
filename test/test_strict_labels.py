import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import integrate_labels as integration


class StrictLabelTest(unittest.TestCase):
    def test_missing_reader_home_stops_before_selecting_an_account_or_preparing_work(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (patch.dict(integration.os.environ, {}, clear=True),
                  patch.object(integration.subprocess, "check_output", side_effect=AssertionError("account picker")),
                  patch.object(integration, "verified_prompt"),
                  patch.object(integration, "release_packets", side_effect=AssertionError("packet preparation")),
                  patch.object(integration, "judge", side_effect=AssertionError("model call"))):
                with self.assertRaisesRegex(RuntimeError, "READER_CODEX_HOME"):
                    integration.label_gaps(root / "catalog", {"missing": {}}, {}, root, root / "run", root / "out")
                self.assertNotIn("READER_CODEX_HOME", integration.os.environ)
                self.assertEqual([], list(root.iterdir()))

    def test_strict_judgment_preserves_rank_for_catalog_filter(self):
        uuid = "00000000-0000-4000-8000-000000000001"
        packet = {
            "uuid": uuid, "name": "Example", "attempts": {"readme": "retrieved"},
            "evidence": [{"source": "README.md#L1", "revision": "blob", "text": "Two capabilities."}],
        }
        taxonomy = '[subjects]\nEngineering = ["Simulation", "Mechanics"]\n'
        rubric = "\n## Evidence required for each pair\n"
        pairs = [
            ["Engineering", "Simulation", 1, "Runs computational models.", "medium"],
            ["Engineering", "Mechanics", 1, "Computes structural responses.", "low"],
        ]
        grade = json.dumps([{"uuid": uuid, "pairs": pairs}])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            integration.astra, "astra", return_value=grade,
        ) as reader:
            records = integration.judge([packet], taxonomy, Path(directory), rubric=rubric)

        self.assertIn(taxonomy + rubric, reader.call_args.args[0])
        self.assertEqual(["Simulation", "Mechanics"], [row["subcategory"] for row in records[0]["labels"]])
        self.assertEqual(
            {"Simulation"}, {row["subcategory"] for row in
                             integration.filtered(records[0]["labels"], "high-or-strongest")},
        )

    def test_strict_refresh_discards_stale_gap_cache_without_new_gaps(self):
        uuid = "00000000-0000-4000-8000-000000000001"
        row = {"uuid": uuid, "name": "Example", "labels": []}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            catalog, legacy, cache = (root / f"{name}.jsonl" for name in ("catalog", "legacy", "cache"))
            for path in (catalog, legacy, cache):
                integration.write_jsonl(path, [row])
            coverage = root / "coverage.json"
            coverage.write_text('{"deployment_gate": {"deployed": true}}')
            for filename in ("judgment-rubric.md", "selection.json"):
                (root / filename).write_bytes(integration.STRICT_COVERAGE.with_name(filename).read_bytes())
            command = ["integrate_labels.py", str(catalog), "--label-gaps", "--legacy", str(legacy),
                       "--run-dir", str(root), "--refresh-labels", str(cache)]
            with patch.object(integration, "STRICT_COVERAGE", coverage), patch.object(sys, "argv", command):
                integration.main()
            self.assertEqual({}, integration.index(cache))


if __name__ == "__main__":
    unittest.main()

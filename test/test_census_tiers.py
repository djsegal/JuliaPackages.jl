from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import census_tiers as tiers


GENERAL = "23338594-aafe-5451-b93e-139f81909106"
WINDOW = {"start": "2026-11-13", "end": "2026-12-12"}


class TierTests(TestCase):
    def test_tier_boundaries_and_new_window_requeues_zero_use(self):
        self.assertEqual([tiers.tier(n) for n in (0, 1, 99, 100, 1000)], [3, 2, 2, 1, 1])
        row = dict(name="Fixture", uuid="fixture", registry_uuid=GENERAL, version="1", tree="tree")
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = tiers.synthetic_results(root, [row], WINDOW)
            tiers.append_outcomes(root, list(tiers.new_outcomes([row], WINDOW, {}, state, {}, [])))
            files = list(tiers.ledger_dir(root).glob("*.json"))
            self.assertEqual(len(files), 1)
            current = tiers.synthetic_results(root, [row], WINDOW)
            self.assertEqual(current[tiers.coordinate(row)][None]["status"], tiers.NO_USE)
            self.assertFalse(list(tiers.new_outcomes([row], WINDOW, {}, current, {}, [])))
            later = {"start": "2026-11-14", "end": "2026-12-13"}
            self.assertEqual(tiers.synthetic_results(root, [row], later), {})
            self.assertFalse(list(tiers.new_outcomes([row], later, {"fixture": 1}, {}, {}, [])))
            self.assertEqual(list(tiers.ledger_dir(root).glob("*.json")), files)

    def test_jll_requires_exact_verified_dependent_manifest(self):
        wrapper = dict(name="Fixture_jll", uuid="jll", version="1", tree="tree", registry_uuid=GENERAL)
        dependent = dict(name="Package", uuid="package")
        key = tiers.coordinate(wrapper)
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest = root / "run/Manifest.toml"
            manifest.parent.mkdir()
            manifest.write_text('[[deps.Fixture_jll]]\nuuid = "jll"\nversion = "1"\ngit-tree-sha1 = "tree"\n')
            checksum = sha256(manifest.read_bytes()).hexdigest()
            result = dict(status="verified", request=dependent, job="run",
                          phases={"install": {"manifest_after": checksum}})
            receipt = dict(registry_archive={"uuid": GENERAL}, results=[result])
            path = root / "receipt.json"
            path.write_text(json.dumps(receipt))
            states = {}
            rows = list(tiers.dependent_matches(root, path, receipt, {key: wrapper}, states))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], tiers.EXERCISED)
            self.assertEqual(rows[0]["dependent"], dependent)
            self.assertEqual(rows[0]["dependent_receipt"], "receipt.json")
            self.assertEqual(rows[0]["dependent_receipt_sha256"], sha256(path.read_bytes()).hexdigest())
            self.assertFalse(list(tiers.dependent_matches(root, path, receipt, {key: wrapper}, states)))
            self.assertFalse(list(tiers.dependent_matches(root, path, receipt, {}, {})))
            result["request"] = wrapper
            self.assertFalse(list(tiers.dependent_matches(root, path, receipt, {key: wrapper}, {})))
            result["request"] = dependent
            result["status"] = "install_failure"
            self.assertFalse(list(tiers.dependent_matches(root, path, receipt, {key: wrapper}, {})))
            result["status"] = "verified"
            manifest.write_text("[deps]")
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                list(tiers.dependent_matches(root, path, receipt, {key: wrapper}, {}))

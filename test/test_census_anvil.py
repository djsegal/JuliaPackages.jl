from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import census_anvil as anvil


def stub(root, work, plan, shard):
    results = []
    for index, row in enumerate(shard["rows"]):
        job = work / f"run-{index}"
        job.mkdir()
        manifest = b"[deps]\n"
        (job / "Manifest.toml").write_bytes(manifest)
        results.append(dict(request=row, status="verified", platform=anvil.ANVIL, job=job.name,
                            phases={"install": {"status": "verified",
                                                "manifest_after": sha256(manifest).hexdigest()}}))
    return dict(fence=anvil.FENCE, platform=anvil.ANVIL, registry_generation=plan["generation"],
                registry_archive={"uuid": anvil.capsule.GENERAL}, results=results)


class AnvilTest(TestCase):
    def test_production_plan_skips_a_previous_generations_admission(self):
        row = dict(name="Root", uuid="uuid", version="1", tree="tree", registry_uuid=anvil.capsule.GENERAL)
        policy = SimpleNamespace(counts={"uuid": 100}, status=lambda: {}, stale=set)
        with TemporaryDirectory() as temporary, patch.multiple(
                anvil.campaign, generation=lambda _: "current", plan=lambda *_: ([row], {}),
                TierLedger=lambda *_: policy):
            root = Path(temporary)
            work = root / anvil.campaign.CAMPAIGN / "previous" / "attempts" / "shard"
            work.mkdir(parents=True)
            anvil.write(work / "admission.json", ["previous", {}, [row]])
            self.assertEqual(anvil.production_plan(root, 1)["chunks"], [])
            anvil.write(work / "receipt.json", {})
            self.assertEqual(anvil.production_plan(root, 1)["chunks"][0][0]["rows"], [row])

    def test_stub_fixture_gate_and_append_only_import(self):
        rows = [dict(name=f"Root{i}", uuid=str(i), version="1", tree="tree", registry_uuid=anvil.capsule.GENERAL)
                for i in range(20)]
        plan = dict(generation="test", chunks=[[dict(name="shard", rows=rows)]])
        with TemporaryDirectory() as temporary, patch.object(
                anvil.shutil, "disk_usage", return_value=SimpleNamespace(free=100_000_000_000)):
            root = Path(temporary)
            (root / "build-census").mkdir()
            output = root / "fixture"
            anvil.execute(root, plan, 0, output, stub, repetitions=2)
            receipt = anvil.read(output / "0/shard/receipt.json")
            baseline = {"shard": receipt["results"]}
            self.assertEqual(anvil.score(plan, baseline, output)["determinism_matches"], 20)
            baseline["shard"][0]["phases"]["install"]["method"] = "macOS fixture"
            self.assertFalse(anvil.score(plan, baseline, output)["cross_platform_differences"])
            baseline["shard"][0]["artifacts"] = [{"tree": "tree", "sha256": "digest", "declared_url": "url"}]
            self.assertIn("artifacts", anvil.score(plan, baseline, output)["cross_platform_differences"]["Root0"])
            second = output / "1/shard/receipt.json"
            changed = anvil.read(second)
            changed["results"][0]["resolved_manifest_sha256"] = "changed"
            second.write_text(json.dumps(changed))
            self.assertEqual(anvil.score(plan, baseline, output)["determinism_matches"], 19)
            with self.assertRaisesRegex(anvil.campaign.LedgerConflict, "unexpected shard output"):
                anvil.import_task(root, plan, 0, output)

            production = root / "production"
            anvil.execute(root, plan, 0, production, stub)
            self.assertEqual(anvil.import_task(root, plan, 0, production), 20)
            self.assertEqual(anvil.import_task(root, plan, 0, production), 0)
            changed = production / "0/shard/receipt.json"
            changed.write_bytes(changed.read_bytes() + b"\n")
            with self.assertRaisesRegex(anvil.campaign.LedgerConflict, "Duplicate anvil admission"):
                anvil.import_task(root, plan, 0, production)
            self.assertEqual(len(list((root / anvil.LEDGER).glob("*/attempts/*/receipt.json"))), 1)

    def test_non_verified_linux_failure_persists_bounded_diagnostic_logs_without_symlink_escape(self):
        row = dict(name="StdlibConflict", uuid="u-1", version="1.0.0", tree="t" * 40, registry_uuid=anvil.capsule.GENERAL)
        plan = dict(generation="gen51", chunks=[[dict(name="shard-fail", rows=[row])]])

        def failing_stub(root, work, plan, shard):
            (work / "resolver").mkdir()
            (work / "resolver/resolve.log").write_bytes(b"X" * (anvil.DIAGNOSTIC_LOG_LIMIT + 500) + b"TAIL_MARKER")
            job = work / "run-0"
            job.mkdir()
            (job / "resolve-error.log").write_text("stdlib tree mismatch detail\n")
            secret = root / "outside.log"
            secret.write_text("SECRET_OUTSIDE\n")
            (job / "escape.log").symlink_to(secret)
            return dict(
                fence=anvil.FENCE, platform=anvil.ANVIL, registry_generation=plan["generation"],
                registry_archive={"uuid": anvil.capsule.GENERAL},
                results=[dict(request=row, status="resolver_job_error", platform=anvil.ANVIL,
                              job=job.name, phases={}, resolver={"status": "verified"})],
            )

        with TemporaryDirectory() as temporary, patch.object(
                anvil.shutil, "disk_usage", return_value=SimpleNamespace(free=100_000_000_000)):
            root = Path(temporary)
            (root / "build-census").mkdir()
            output = root / "diag"
            anvil.execute(root, plan, 0, output, failing_stub)
            receipt = anvil.read(output / "0/shard-fail/receipt.json")
            logs = receipt["results"][0]["diagnostic_logs"]
            by_path = {entry["path"]: entry for entry in logs}
            self.assertIn("diagnostics/resolver/resolve.log", by_path)
            self.assertIn("run-0/resolve-error.log", by_path)
            self.assertNotIn("run-0/escape.log", by_path)
            self.assertTrue(by_path["diagnostics/resolver/resolve.log"]["truncated"])
            saved_res = (output / "0/shard-fail/diagnostics/resolver/resolve.log").read_bytes()
            self.assertTrue(saved_res.endswith(b"TAIL_MARKER"))
            self.assertEqual(sha256(saved_res).hexdigest(), by_path["diagnostics/resolver/resolve.log"]["sha256"])
            self.assertEqual((output / "0/shard-fail/run-0/resolve-error.log").read_text(), "stdlib tree mismatch detail\n")
            self.assertNotIn("diagnostic_logs", anvil.sealed(receipt["results"][0]))

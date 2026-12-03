import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))
import local_retention as L


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def run_fixture(self, day, payload, status="published", channel="stable"):
        run = self.root / ("202612%02dT120000Z-fixture" % day)
        snapshot = run / "snapshot"
        snapshot.mkdir(parents=True)
        manifest = snapshot / "cn-manifest.json"
        manifest.write_text(json.dumps({"release": payload}))
        for name in ("snapshot", "before", "acceptance", "uploaded-check",
                     "self-hosted-transaction/overlay"):
            path = run / name
            path.mkdir(parents=True, exist_ok=True)
            (path / "package.tgz").write_bytes(payload.encode())
            (path / "catalog.json").write_text("{}")
        L.write(run / "result.json", {
            "status": status, "public_verified": status == "published",
            "channel": channel,
            "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        })
        return run

    def test_keep_current_previous_pinned_and_failed_runs(self):
        old = self.run_fixture(1, "one")
        pinned = self.run_fixture(2, "two")
        previous = self.run_fixture(3, "three")
        current = self.run_fixture(4, "four")
        failed = self.run_fixture(5, "five", "failed")
        pending = self.run_fixture(6, "six", "self-hosted-pending")
        L.write(self.root / "latest-stable-prepared.json", {"work_dir": str(pinned)})
        L.publisher(self.root, lambda path: L.read(path / "cn-manifest.json"))
        self.assertFalse((old / "snapshot/package.tgz").exists())
        for run in (pinned, previous, current, failed, pending):
            self.assertTrue((run / "snapshot/package.tgz").exists())
        for run in (failed, pending):
            self.assertTrue((run / "acceptance/package.tgz").exists())
        self.assertTrue((old / "snapshot/catalog.json").exists())

    def test_corrupt_rollback_stops_before_any_deletion(self):
        old = self.run_fixture(1, "one")
        newest = self.run_fixture(2, "two")
        (newest / "snapshot/cn-manifest.json").write_text("corrupt")
        with self.assertRaises(ValueError):
            L.publisher(self.root, lambda path: L.read(path / "cn-manifest.json"))
        self.assertTrue((old / "acceptance/package.tgz").exists())

    def test_missing_self_hosted_acceptance_and_unique_before_are_preserved(self):
        run = self.run_fixture(1, "one")
        receipt = L.read(run / "result.json")
        receipt.update(backend="self-hosted", edge={"public_verified": False})
        L.write(run / "result.json", receipt)
        L.publisher(self.root, lambda path: None)
        self.assertTrue((run / "acceptance/package.tgz").exists())
        receipt.pop("backend")
        L.write(run / "result.json", receipt)
        (run / "before/cn-manifest.json").write_text('{"old":true}')
        L.publisher(self.root, lambda path: None)
        self.assertTrue((run / "before/package.tgz").exists())

    def test_symlink_tree_and_source_workspaces_are_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "package.tgz").write_bytes(b"safe")
        link = self.root / "linked"
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            L.drop_payloads(link)
        (outside / ".git").mkdir()
        with self.assertRaises(ValueError):
            L.drop_payloads(outside)
        self.assertTrue((outside / "package.tgz").exists())

    def test_monitor_keeps_two_successes_and_failed_evidence(self):
        for i in range(4):
            run = self.root / ("2026120%d-check" % (i + 1))
            data = run / "cn-acceptance"
            data.mkdir(parents=True)
            (data / "package.tgz").write_bytes(b"pkg")
            L.write(run / "cn-public-acceptance.json", {
                "channels": {c: {"snapshot_verified": True} for c in ("beta", "stable")},
                "errors": {"stable": "failed"} if i == 3 else {},
            })
        L.monitor(self.root, self.root / "cache")
        self.assertFalse((self.root / "20261201-check/cn-acceptance/package.tgz").exists())
        for i in (2, 3, 4):
            self.assertTrue((self.root / ("2026120%d-check" % i) / "cn-acceptance/package.tgz").exists())

    def test_cleanup_failure_is_separate_from_publication_receipt(self):
        run = self.run_fixture(1, "one")
        saved = (run / "result.json").read_bytes()
        with mock.patch.object(L, "publisher", side_effect=ValueError("rollback unavailable")):
            result = L.after_publication(self.root, lambda path: None)
        self.assertEqual(result["status"], "deferred")
        self.assertEqual((run / "result.json").read_bytes(), saved)
        self.assertTrue((run / "snapshot/package.tgz").exists())
        with mock.patch.object(L, "publisher", return_value=[]):
            with mock.patch.object(L, "write", side_effect=OSError("disk full")):
                self.assertEqual(L.after_publication(self.root, lambda path: None)["status"], "deferred")
        self.assertEqual((run / "result.json").read_bytes(), saved)

    def test_distribution_requires_both_bound_receipts_and_completed_state(self):
        releases = self.root / "distribution"
        for day in (1, 2, 3):
            batch = releases / ("2026120%d" % day) / "release"
            channels = {}
            for channel in ("beta", "stable"):
                run = self.run_fixture(day + (0 if channel == "beta" else 10),
                                       channel + str(day), channel=channel)
                receipt = L.read(run / "result.json")
                snapshot = batch / "publication" / (channel + "-snapshot")
                snapshot.mkdir(parents=True)
                (snapshot / "cn-manifest.json").write_bytes((run / "snapshot/cn-manifest.json").read_bytes())
                (snapshot / "package.tgz").write_bytes(b"pkg")
                channels[channel] = {
                    "publication_result": str(run / "result.json"),
                    "manifest_sha256": receipt["manifest_sha256"],
                }
            L.write(batch / "release-record.json", {
                "checked_at": "2026-12-0%d" % day,
                "published_channels": ["beta", "stable"], "channels": channels,
            })
            (batch / "mgu-store-online.zip").write_bytes(b"archive")
            (batch / "idrive-apps-online.zip").write_bytes(b"unverified")
            for repo in ("mgu-store", "idrive-apps"):
                L.write(batch / (repo + "-online-verification.json"), {
                    "archive_digest": "sha256:" + hashlib.sha256(b"archive").hexdigest(),
                })
        L.distribution(releases, self.root, lambda path: L.read(path / "cn-manifest.json"))
        self.assertFalse((releases / "20261201/release/publication/beta-snapshot/package.tgz").exists())
        self.assertFalse((releases / "20261201/release/mgu-store-online.zip").exists())
        self.assertTrue((releases / "20261201/release/idrive-apps-online.zip").exists())
        self.assertTrue((releases / "20261203/release/mgu-store-online.zip").exists())
        self.assertTrue((releases / "20261202/release/publication/beta-snapshot/package.tgz").exists())
        self.assertTrue((releases / "20261203/release/publication/beta-snapshot/package.tgz").exists())
        batch = releases / "20261201/release"
        (batch / "publication/beta-snapshot/package.tgz").write_bytes(b"pending")
        L.write(batch / "run-state.json", {"status": "in_progress"})
        L.distribution(releases, self.root, lambda path: None)
        self.assertEqual((batch / "publication/beta-snapshot/package.tgz").read_bytes(), b"pending")


if __name__ == "__main__":
    unittest.main()

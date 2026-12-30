# SPDX-License-Identifier: GPL-3.0-or-later
"""ID7 map variants use a nested selection in one managed catalog."""
import copy
import json
from pathlib import Path
import shutil
import sys
import tarfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))
import map_editions as maps
import prepare_cn as prepare
import promote_cn as promote
import test_prepare_cn as fixtures


class MapEditionsTest(unittest.TestCase):
    def test_standalone_cards_release(self):
        item = dict(id="carplay-cards-pro", kind="tool", version="1.4.4", mguHmi=["ID7"],
                    path="tools/carplay-cards-pro")
        manifest = dict(schema=1, components=[item])
        name = "carplay-cards-pro@1.4.4.tgz"
        asset = dict(state="uploaded", size=42, digest="sha256:" + "a" * 64, browser_download_url=name)
        entry = maps.cards_catalog(manifest, "1.4.4", {name: asset})["components"][0]
        self.assertEqual(entry["artifact"]["sha256"], "a" * 64)
        self.assertIn("cluster-render", entry["requires"])
        self.assertIn("waze-on-cluster", entry["requires"])
        with self.assertRaises(ValueError):
            maps.cards_catalog(manifest, "1.4.5", {name: asset})
        with self.assertRaises(ValueError):
            maps.cards_catalog(manifest, "1.4.4", {name: dict(asset, digest=None)})

    def setUp(self):
        f = self.fixture = fixtures.PreparationTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        cache = self.cache = f.root.resolve() / "map-cache"
        (cache / "source").mkdir(parents=True)
        self.feeds = {}
        for n, (key, ids) in enumerate(maps.IDS.items(), 4):
            commit = str(n) * 40
            source = cache / "source" / (commit + ".tar.gz")
            fixtures.write_tar(source, {"LICENSE": b"fixture"}, commit)
            entries = []
            for identity in ids:
                name = identity + "@1.0.0.tgz"
                tmp = f.root / name
                fields = {"id": identity, "version": "1.0.0"}
                entry = dict(fields, requires={}, kind="tool")
                manifest = json.dumps(fields).encode()
                if identity == maps.MAP:
                    payload = {"mgu-app.json": manifest}
                    entry.update(kind="app", build="unit")
                elif identity == "id7_cockpit_plus":
                    entry.update(kind="app")
                    pkg = {"name": identity, "main": "javascript/app.js", "version": "1.0.0"}
                    payload = {"package/package.json": json.dumps(pkg).encode(),
                               "package/manifest.json": b"{}", "package/javascript/app.js": b"// SDK-free fixture"}
                else:
                    payload = {"component.json": manifest}
                if identity == "carplay-cards-pro":
                    entry["requires"] = {"waze-on-cluster": "1.0.0", "cluster-render": "1.0.0"}
                fixtures.write_tar(tmp, dict(payload, origin=key.encode()))
                entry["artifact"] = {"name": name, "sha256": prepare.digest(tmp), "size": tmp.stat().st_size}
                entry["artifact"]["url"] = maps.package_path(entry)
                prepare.copy_file(tmp, cache / maps.package_path(entry))
                entries.append(entry)
            self.feeds[key] = {"commit": commit, "repository": maps.REPOS[key], "tag": "v1.0.0",
                               "catalog_sha256": "a" * 64, "source_sha256": prepare.digest(source),
                               "components": entries}
        prepare.write_json(cache / "map-editions.json", self.feeds)

    def test_variants_survive_publication_and_promotion(self):
        f = self.fixture
        prepare.prepare(f.dirs["mgu-store"], f.dirs["idrive-apps"], f.sources["mgu-store"],
                        f.sources["idrive-apps"], f.bootstrap, f.validation, f.output, "beta", self.cache)
        catalog = prepare.read_json(f.output / "idrive-apps/catalog.json")
        self.assertEqual(len(catalog["components"]), len(f.catalogs["idrive-apps"]["components"]))
        self.assertEqual(maps.selected(catalog), self.feeds)
        baseline = promote.snapshot(f.output)
        note = f.root / "review.txt"
        note.write_text("fixture")
        proof = f.root / "review.json"
        prepare.write_json(proof, {"schema": 1, "state": "passed", "method": "owner-reviewed",
                                  "owner_authorized": True, "report": str(note),
                                  "snapshot_sha256": prepare.digest(f.output / "cn-manifest.json"),
                                  "checks": {c: "passed" for c in promote.OWNER_CHECKS}})
        stable = f.root / "stable"
        promote.promote(f.output, proof, stable)
        self.assertEqual(promote.payloads(baseline), promote.payloads(promote.snapshot(stable)))
        for feed in self.feeds.values():
            for item in feed["components"]:
                path = maps.package_path(item)
                self.assertEqual((self.cache / path).read_bytes(), (stable / "idrive-apps" / path).read_bytes())

    def test_each_feed_is_immutable_and_self_contained(self):
        replacement = copy.deepcopy(self.feeds)
        replacement["cockpit"]["components"][0]["artifact"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "replaced release"):
            maps.check_transition(self.feeds, replacement)
        with self.assertRaisesRegex(ValueError, "Missing map editions"):
            maps.check_transition(self.feeds, None)
        self.feeds["cards"]["components"][0]["requires"]["cluster-render"] = "2.0.0"
        with self.assertRaisesRegex(ValueError, "unmet dependency"):
            maps.validate(self.feeds, self.cache, self.fixture.catalogs)

    def test_cockpit_control_tracks_only_the_bundled_service(self):
        service = "waze-on-cluster"
        self.feeds["cockpit"]["components"][2]["requires"] = {service: "1.0.0"}
        updated = copy.deepcopy(self.feeds)
        cockpit = updated["cockpit"]
        cockpit["tag"] = "v1.1.0"
        cockpit["components"][1]["version"] = "1.1.0"
        control = cockpit["components"][2]
        control["requires"] = {service: "1.1.0"}
        maps.check_transition(self.feeds, updated)
        for changes in ({"requires": {}}, {"requires": {service: "1.0.1"}},
                        {"requires": {service: "1.1.0", "cluster-render": "1.0.0"}},
                        {"build": "other"}, {"artifact": dict(control["artifact"], sha256="0" * 64)}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "replaced release"):
                invalid = copy.deepcopy(updated)
                invalid["cockpit"]["components"][2].update(changes)
                maps.check_transition(self.feeds, invalid)
        cockpit["tag"] = self.feeds["cockpit"]["tag"]
        with self.assertRaisesRegex(ValueError, "replaced release"):
            maps.check_transition(self.feeds, updated)

    def test_fullview_uses_verified_requirements_only_when_missing(self):
        feed = self.feeds["cockpit"]
        item = feed["components"][3]
        path = self.cache / maps.package_path(item)
        requires = {"mgu-deploy": "0.7.0", "waze-on-cluster": "0.1.0"}
        spec = dict(id=item["id"], version=item["version"], requires=requires)
        fixtures.write_tar(path, {"component.json": json.dumps(spec).encode()})
        item["artifact"].update(size=path.stat().st_size, sha256=prepare.digest(path))
        item["artifact"]["url"] = maps.package_path(item)
        with self.assertRaisesRegex(ValueError, "requirements differ"):
            maps.inspect_package(path, item)
        maps.inspect_package(path, item, catalog_omits_requires=True)
        self.assertEqual(item["requires"], requires)
        maps.validate_feed("cockpit", feed)
        maps.inspect_package(path, item)
        item["requires"]["unknown"] = "0.1.0"
        with self.assertRaisesRegex(ValueError, "Invalid map package"):
            maps.validate_feed("cockpit", feed)

    def fullview(self, version, font):
        name = f"{maps.FULLVIEW}@{version}.tgz"
        file = self.fixture.root / name
        meta = dict(id=maps.FULLVIEW, kind="tool", version=version, requires={"cluster-render": "1.0.0"})
        fixtures.write_tar(file, {"component.json": json.dumps(meta).encode(), "files/bmw_font.js": font})
        item = dict(meta, artifact=dict(name=name, size=file.stat().st_size, sha256=prepare.digest(file)))
        item["artifact"]["url"] = maps.package_path(item)
        prepare.copy_file(file, self.cache / maps.package_path(item))
        return item

    def test_reviewed_fullview_gets_a_reproducible_install_version(self):
        previous = self.feeds["cockpit"]
        previous["components"][3] = self.fullview("1.2.24", b"old font")
        upstream = self.fullview("1.2.24", b"reviewed font")
        release = dict(tag_name="v0.10.10", draft=False, prerelease=False, assets=[])
        base = f"https://github.com/{maps.REPOS['cockpit']}/releases/download/v0.10.10/"
        entries = copy.deepcopy(previous["components"])
        entries[3] = copy.deepcopy(upstream)
        del entries[3]["requires"]
        for item in entries:
            item["mguHmi"] = ["ID7"]
            art = item["artifact"]
            art["url"] = base + art["name"]
            release["assets"].append(dict(name=art["name"], digest="sha256:" + art["sha256"]))
        catalog = self.fixture.root / "upstream.json"
        prepare.write_json(catalog, {"components": entries})
        release["assets"].append(dict(name="catalog.json", digest="sha256:" + prepare.digest(catalog)))

        def sync(prior):
            with mock.patch.object(maps, "fetch_json", side_effect=[release, {"sha": previous["commit"]}]), \
                    mock.patch.object(maps, "download", side_effect=lambda url, file, limit: shutil.copyfile(catalog, file)):
                return maps.read_feed(self.cache, "cockpit", prior)

        with self.assertRaisesRegex(ValueError, "replaced release: cockpit-fullview"):
            sync(previous)
        with mock.patch.object(maps, "FULLVIEW_FONT_SHA256", upstream["artifact"]["sha256"]):
            feed = sync(previous)
            revised = feed["components"][3]
            self.assertEqual(revised["version"], "1.2.25")
            self.assertEqual(revised["upstreamVersion"], "1.2.24")
            self.assertEqual(revised["upstreamSha256"], upstream["artifact"]["sha256"])
            self.assertEqual(revised["requires"], upstream["requires"])
            self.assertEqual(sync(None), feed)
            self.assertEqual(sync(feed), feed)
            maps.check_transition(self.feeds, dict(self.feeds, cockpit=feed))
            maps.validate(dict(self.feeds, cockpit=feed), self.cache, self.fixture.catalogs)
            with tarfile.open(self.cache / maps.package_path(revised)) as archive:
                self.assertEqual(json.load(archive.extractfile("component.json"))["version"], "1.2.25")
                self.assertEqual(archive.extractfile("files/bmw_font.js").read(), b"reviewed font")
            prepare.verified(self.cache / maps.package_path(upstream), revised["upstreamSha256"])
            other = self.fullview("1.2.24", b"unreviewed")
            with self.assertRaisesRegex(ValueError, "replaced release"):
                maps.revise_fullview(self.cache, other, feed)

    def test_fullview_returns_to_original_packages_after_an_upstream_version_gap(self):
        previous = self.fullview("1.2.24", b"reviewed")
        with mock.patch.object(maps, "FULLVIEW_FONT_SHA256", previous["artifact"]["sha256"]):
            maps.revise_fullview(self.cache, previous, None)
        current = self.fullview("1.2.25", b"next")
        maps.revise_fullview(self.cache, current, {"components": [previous]})
        self.assertEqual((current["upstreamVersion"], current["version"]), ("1.2.25", "1.2.26"))
        untouched = self.fullview("1.2.27", b"original")
        expected = copy.deepcopy(untouched)
        maps.revise_fullview(self.cache, untouched, {"components": [current]})
        self.assertEqual(untouched, expected)

    def test_only_the_named_cockpit_entry_can_use_the_npm_layout(self):
        package = self.cache / maps.package_path(self.feeds["cockpit"]["components"][-1])
        with self.assertRaisesRegex(ValueError, "Refusing bundled SDK"):
            prepare.inspect_tar(package)
        fixtures.write_tar(package, {"package/javascript/app.js": b"// entry", "package/node_modules/oap-sdk/index.js": b"bad"})
        with self.assertRaisesRegex(ValueError, "Refusing bundled SDK"):
            prepare.inspect_tar(package, cockpit=True)

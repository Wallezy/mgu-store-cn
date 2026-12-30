#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage upstream ID7 map packages without installing or executing them."""

import argparse
import concurrent.futures
import fcntl
import gzip
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
from urllib.parse import unquote

import prepare_cn as P

MAP = "robertn_waze_cluster"
FULLVIEW = "cockpit-fullview"
# Cockpit+ v0.10.10 ships a new bmw_font.js in FullView 1.2.24. Only this
# reviewed upstream archive gets a CN revision for the reused version.
FULLVIEW_FONT_SHA256 = "0beddf58c786da1fdb372b1f56029eec5142d0948977f5d92a20a187a68c9f6d"
COMMON = ("cluster-render", "waze-on-cluster", MAP)
REPOS = {
    "official": "robertnisipeanu/idrive-apps",
    "cockpit": "Hyperionism/idrive7-cockpit-plus",
    "cards": "EMUHUME/BMW-iD7-CarPlay-Cards-Pro",
}
IDS = {
    "official": COMMON,
    "cockpit": COMMON + (FULLVIEW, "id7_cockpit_plus"),
    "cards": ("carplay-cards-pro",),
}


def download(url, dest, limit):
    subprocess.run(["curl", "--proto", "=https", "--proto-redir", "=https",
                    "--fail", "--location", "--silent", "--show-error",
                    "--retry", "1", "--connect-timeout", "15", "--max-time", "900",
                    "--max-filesize", str(limit), "--output", str(dest), url], check=True)


def fetch_json(url, folder):
    with tempfile.NamedTemporaryFile(dir=folder) as f:
        download(url, f.name, 4 << 20)
        return P.read_json(Path(f.name))


def package_path(item):
    a = item["artifact"]
    return "packages/" + a["sha256"] + "/" + a["name"]


def inspect_package(file, item, *, catalog_omits_requires=False):
    a = item["artifact"]
    P.verified(file, a["sha256"])
    if file.stat().st_size != a["size"]:
        raise ValueError("Unexpected map package size")
    if item["id"] == "id7_cockpit_plus":
        # The upstream --omit-sdk npm layout is linked with the car's own donor.
        meta = P.inspect_tar(file, keep=("package/package.json",), cockpit=True)
        pkg = json.loads(meta["package/package.json"])
        if (pkg.get("name") != item["id"] or pkg.get("version") != item["version"]
                or pkg.get("main") != "javascript/app.js"):
            raise ValueError("Wrong Cockpit+ main package")
    else:
        meta = P.inspect_tar(file)
        pkg = json.loads(meta["mgu-app.json" if item["kind"] == "app" else "component.json"])
        if pkg.get("id") != item["id"] or pkg.get("version") != item["version"]:
            raise ValueError("Wrong map package identity")
        # FullView can publish its dependencies in the verified package alone.
        # A supplied catalog value, even an explicit {}, must agree with it.
        if catalog_omits_requires and item["id"] == FULLVIEW:
            item["requires"] = pkg.get("requires", {})
        if item["kind"] == "tool" and "requires" in pkg and pkg["requires"] != item["requires"]:
            raise ValueError("Map tool requirements differ from its catalog: " + item["id"])


def next_patch(version):
    base, patch = version.rsplit(".", 1)
    return f"{base}.{int(patch) + 1}"


def write_fullview_revision(source, package, version):
    """Rewrite only the install version in an inspected tool archive."""
    with (tarfile.open(source, "r:gz") as src, package.open("wb") as raw,
          gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as compressed,
          tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as dest):
        for member in src:
            data = src.extractfile(member) if member.isfile() else None
            if member.name == "component.json":
                manifest = json.load(data)
                manifest["version"] = version
                payload = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
                member.size = len(payload)
                data = io.BytesIO(payload)
            dest.addfile(member, data)


def revise_fullview(cache, item, previous):
    version, original = item["version"], item["artifact"]
    prior = next((c for c in (previous or {}).get("components", []) if c["id"] == FULLVIEW), {})
    if version == prior.get("upstreamVersion"):
        if original["sha256"] != prior["upstreamSha256"]:
            raise ValueError("cockpit replaced release: " + FULLVIEW)
    elif version != "1.2.24" or original["sha256"] != FULLVIEW_FONT_SHA256:
        # A genuine upstream upgrade can land on the version occupied by
        # our revision. Return to upstream packages as soon as it overtakes it.
        if "upstreamVersion" not in prior or version != prior["version"]:
            return
    installed = next_patch(version)
    with tempfile.TemporaryDirectory(dir=cache) as folder:
        package = Path(folder) / f"{FULLVIEW}@{installed}.tgz"
        write_fullview_revision(P.regular(cache, package_path(item)), package, installed)
        artifact = {"name": package.name, "size": package.stat().st_size, "sha256": P.digest(package)}
        item.update(version=installed, upstreamVersion=version, upstreamSha256=original["sha256"],
                    cnRevision=1, artifact=artifact)
        artifact["url"] = package_path(item)
        inspect_package(package, item)
        target = cache / artifact["url"]
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            P.verified(target, artifact["sha256"])
        else:
            package.replace(target)


def validate_feed(key, feed):
    if (feed["repository"] != REPOS[key] or not P.COMMIT.fullmatch(feed["commit"])
            or not P.SHA.fullmatch(feed["catalog_sha256"])):
        raise ValueError("Invalid map release provenance")
    entries = feed["components"]
    if [item["id"] for item in entries] != list(IDS[key]):
        raise ValueError("Unexpected map component selection")
    for item in entries:
        identity, version, a = item["id"], item["version"], item["artifact"]
        kind = "app" if identity in (MAP, "id7_cockpit_plus") else "tool"
        if (item["kind"] != kind or item.get("build") != ("unit" if identity == MAP else None)
                or not P.VERSION.fullmatch(version) or a["name"] != f"{identity}@{version}.tgz"
                or not P.SHA.fullmatch(a["sha256"]) or type(a["size"]) is not int
                or not 0 < a["size"] <= 64 << 20 or a["url"] != package_path(item)
                or not isinstance(item["requires"], dict)
                or any(dep not in (*IDS[key], *COMMON, "mgu-deploy") or dep == identity
                       or not isinstance(v, str) or not P.VERSION.fullmatch(v)
                       for dep, v in item["requires"].items())):
            raise ValueError("Invalid map package: " + identity)
        if any(field in item for field in ("upstreamVersion", "upstreamSha256", "cnRevision")):
            upstream = item.get("upstreamVersion", "")
            sha = item.get("upstreamSha256", "")
            if (identity != FULLVIEW or type(item.get("cnRevision")) is not int or item["cnRevision"] != 1
                    or not isinstance(upstream, str) or not P.VERSION.fullmatch(upstream)
                    or not isinstance(sha, str) or not P.SHA.fullmatch(sha)
                    or version != next_patch(upstream)
                    or (upstream == "1.2.24" and sha != FULLVIEW_FONT_SHA256)):
                raise ValueError("Invalid FullView revision")


def selected(catalog):
    return next((c.get("mapEditions") for c in catalog["components"] if c["id"] == MAP), None)


def check_transition(before, after):
    if not before:
        return
    if not after:
        raise ValueError("Missing map editions on a managed channel")
    for key, old in before.items():
        previous = {c["id"]: c for c in old["components"]}
        new = {c["id"]: c for c in after[key]["components"]}
        for c in old["components"]:
            current = new[c["id"]]
            if tuple(map(int, current["version"].split("."))) < tuple(map(int, c["version"].split("."))):
                raise ValueError(f"{key} downgrade: {c['id']}")
            if current["version"] == c["version"] and current != c:
                # Cockpit+ pins the map control's catalog requirement to the
                # service shipped in each set, even when the app is identical.
                if key == "cockpit" and c["id"] == MAP and old["tag"] != after[key]["tag"]:
                    service = "waze-on-cluster"
                    old_pin = {service: previous[service]["version"]}
                    new_pin = {service: new[service]["version"]}
                    if c["requires"] == old_pin and current == dict(c, requires=new_pin):
                        continue
                raise ValueError(f"{key} replaced release: {c['id']}")


def validate(editions, root, catalogs):
    if set(editions) != set(REPOS):
        raise ValueError("Incomplete set of map sources")
    inventory = set()
    for key, feed in editions.items():
        validate_feed(key, feed)
        for item in feed["components"]:
            rel = package_path(item)
            inspect_package(P.regular(root, rel), item)
            inventory.add("idrive-apps/" + rel)
        source = "source/" + feed["commit"] + ".tar.gz"
        archive = P.regular(root, source)
        P.verified(archive, feed["source_sha256"])
        P.inspect_tar(archive, feed["commit"])
        inventory.add("idrive-apps/" + source)
    other = [c for c in catalogs["idrive-apps"]["components"] if c["id"] not in COMMON]
    for key in REPOS:
        edition = editions[key]["components"]
        if key == "cards":
            edition = editions["official"]["components"] + edition
        P.validate_dependencies({"mgu-store": catalogs["mgu-store"],
                                 "idrive-apps": {"components": other + edition}})
    return inventory


def include(cache, dest, catalog, catalogs):
    editions = P.read_json(P.regular(cache, "map-editions.json"))
    inventory = validate(editions, cache, catalogs)
    for rel in sorted(inventory):
        name = rel.split("/", 1)[1]
        P.copy_file(cache / name, dest / name)
    target = next(c for c in catalog["components"] if c["id"] == MAP)
    target["mapEditions"] = editions


def source_archive(cache, key, commit):
    directory = cache / "source"
    directory.mkdir(exist_ok=True)
    archive = directory / (commit + ".tar.gz")
    if not archive.exists():
        git = cache / ("git-" + key)
        if not git.exists():
            subprocess.run(["git", "init", "-q", "--bare", str(git)], check=True)
        with tempfile.TemporaryDirectory(dir=cache) as stage:
            src = Path(stage) / "source.tar.gz"
            subprocess.run(["git", "fetch", "-q", "--no-tags", "--depth=1",
                            f"https://github.com/{REPOS[key]}.git", commit],
                           cwd=git, check=True, timeout=900)
            subprocess.run(["git", "archive", "--format=tar.gz", "--output", str(src), commit],
                           cwd=git, check=True)
            P.inspect_tar(src, commit)
            src.replace(archive)
    P.inspect_tar(archive, commit)
    return P.digest(archive)


def cards_catalog(manifest, version, assets):
    """A standalone Cards Pro release declares its ID7 tool in mgu-repo.json."""
    identity = IDS["cards"][0]
    matches = [c for c in manifest.get("components", []) if c.get("id") == identity]
    if manifest.get("schema") != 1 or len(matches) != 1:
        raise ValueError("Missing or ambiguous Cards Pro repository entry")
    item = matches[0].copy()
    if (item.get("version") != version or item.get("kind") != "tool"
            or "ID7" not in item.get("mguHmi", []) or item.get("path") != "tools/" + identity):
        raise ValueError("Cards Pro tag and repository metadata differ")
    name = f"{identity}@{version}.tgz"
    asset = assets.get(name, {})
    if asset.get("state") != "uploaded" or not re.fullmatch(r"sha256:[0-9a-f]{64}", asset.get("digest") or ""):
        raise ValueError("Missing verified Cards Pro release package")
    item["artifact"] = {"name": name, "size": asset["size"], "sha256": asset["digest"][7:],
                        "url": asset["browser_download_url"]}
    # The standalone installer still relies on the official map stack.
    item.setdefault("requires", {"mgu-deploy": "0.7.0", "cluster-render": "0.1.0", "waze-on-cluster": "0.1.0"})
    return {"components": [item]}


def read_feed(cache, key, previous):
    repo = REPOS[key]
    api = "https://api.github.com/repos/" + repo
    release = fetch_json(api + "/releases/" + ("tags/catalog" if key == "official" else "latest"), cache)
    tag = release["tag_name"]
    if release["draft"] or release["prerelease"] or not re.fullmatch(r"catalog|v\d+\.\d+\.\d+", tag):
        raise ValueError("Expected a stable map release")
    assets = {a["name"]: a for a in release["assets"]}
    base = f"https://github.com/{repo}/releases/download/{tag}/"
    commit = None
    if key != "official":
        commit = fetch_json(api + "/commits/" + tag, cache)["sha"]
        if not P.COMMIT.fullmatch(commit):
            raise ValueError("Invalid release commit")
    standalone = key == "cards" and "catalog.json" not in assets and tag.startswith("v")
    with tempfile.NamedTemporaryFile(dir=cache) as f:
        file = Path(f.name)
        if standalone:
            download(f"https://raw.githubusercontent.com/{repo}/{commit}/mgu-repo.json", file, 4 << 20)
            doc = cards_catalog(P.read_json(file), tag[1:], assets)
        else:
            download(base + "catalog.json", file, 4 << 20)
            if assets["catalog.json"]["digest"] != "sha256:" + P.digest(file):
                raise ValueError("GitHub catalog asset digest differs")
            doc = P.read_json(file)
        sha = P.digest(file)
    if key == "official":
        commit = doc["commit"]
    feed = {"repository": repo, "commit": commit, "tag": tag, "catalog_sha256": sha, "components": []}
    urls = {}
    missing_requires = set()
    for identity in IDS[key]:
        matches = [c for c in doc["components"] if c["id"] == identity]
        if len(matches) != 1 or "ID7" not in matches[0]["mguHmi"]:
            raise ValueError("Missing or ambiguous ID7 artifact: " + identity)
        entry = matches[0]
        if "requires" not in entry:
            missing_requires.add(identity)
        art = entry["artifact"]
        item = {"id": identity, "kind": entry["kind"], "version": entry["version"],
                "requires": entry.get("requires", {}),
                "artifact": {k: art[k] for k in ("name", "size", "sha256")}}
        if "build" in entry:
            item["build"] = entry["build"]
        item["artifact"]["url"] = package_path(item)
        expected = (f"https://github.com/{repo}/releases/download/{identity}@{item['version']}/"
                    if key == "official" else base) + art["name"]
        if unquote(art["url"]) != expected:
            raise ValueError("Unexpected map artifact origin")
        if key != "official" and assets[art["name"]]["digest"] != "sha256:" + art["sha256"]:
            raise ValueError("GitHub map asset digest differs")
        urls[identity] = art["url"]
        feed["components"].append(item)
    validate_feed(key, feed)
    if previous and previous["tag"] == tag and key != "official" and (
            previous["commit"] != commit or previous["catalog_sha256"] != sha):
        raise ValueError("A published release tag changed")
    for item in feed["components"]:
        path = cache / package_path(item)
        omitted = item["id"] in missing_requires
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=cache) as d:
                tmp = Path(d) / "download"
                download(urls[item["id"]], tmp, item["artifact"]["size"])
                inspect_package(tmp, item, catalog_omits_requires=omitted)
                tmp.replace(path)
        else:
            inspect_package(path, item, catalog_omits_requires=omitted)
        if item["id"] == FULLVIEW:
            revise_fullview(cache, item, previous)
    validate_feed(key, feed)
    if previous:
        check_transition({key: previous}, {key: feed})
    feed["source_sha256"] = source_archive(cache, key, commit)
    if previous and previous["commit"] == commit and previous["source_sha256"] != feed["source_sha256"]:
        raise ValueError("Same commit has a different source archive")
    return feed


def sync(cache):
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / ".sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        target = cache / "map-editions.json"
        existing = P.read_json(target) if target.exists() else {}
        updated = dict(existing)
        failures = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            tasks = {pool.submit(read_feed, cache, key, existing.get(key)): key for key in REPOS}
            for future in concurrent.futures.as_completed(tasks):
                key = tasks[future]
                try:
                    updated[key] = future.result()
                    print(key, "unchanged" if updated[key] == existing.get(key) else "staged",
                          [c["artifact"]["name"] for c in updated[key]["components"]], flush=True)
                except Exception as error:
                    failures[key] = str(error)
        if len(updated) == len(REPOS):
            tmp = cache / "map-editions.pending"
            P.write_json(tmp, {k: updated[k] for k in REPOS})
            os.replace(tmp, target)
        if failures:
            raise SystemExit(json.dumps(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    sync(parser.parse_args().cache.resolve())

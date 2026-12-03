# SPDX-License-Identifier: GPL-3.0-or-later
"""Bound local publication payloads without touching remote or vehicle data."""
import datetime
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

RUN = re.compile(r"\d{8}T\d{6}Z-[A-Za-z0-9_-]+")
PAYLOADS = (".tgz", ".tar.gz", ".zip", ".tar", ".png")
TRANSIENT = ("before", "acceptance", "uploaded-check", "existing-resources",
             "rollback-check", "self-hosted-transaction/overlay")


def read(path):
    return json.loads(path.read_text())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".retention-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def ordinary(path):
    """Reject symlinks in every path component, including directory roots."""
    path = Path(path).absolute()
    return all(not p.is_symlink() for p in (path, *path.parents))


def accepted(value):
    if value.get("status") not in ("published", "unchanged") or value.get("public_verified") is not True:
        return False
    if value.get("backend") == "self-hosted":
        edge = value.get("edge", {})
        return (edge.get("public_verified") is True
                and edge.get("backend") == "self-hosted"
                and edge.get("oss_used") is False)
    return True


def drop_payloads(root):
    """Keep catalogs, logs, source workspaces and a resumable deletion journal."""
    if not root.exists():
        return {"files": 0, "bytes": 0}
    if not ordinary(root):
        raise ValueError("Retention refuses symlink roots")
    files = []
    for directory, dirs, names in os.walk(root, followlinks=False):
        if ".git" in dirs or ".git" in names:
            raise ValueError("Retention refuses source workspaces")
        # Do not traverse or remove aliases to a different release workspace.
        dirs[:] = [name for name in dirs if not (Path(directory) / name).is_symlink()]
        for name in names:
            path = Path(directory) / name
            if (not path.is_symlink() and name.endswith(PAYLOADS)
                    and stat.S_ISREG(path.stat().st_mode)):
                files.append(path)
    removed = total = 0
    journal = root / "local-retention-files.jsonl.gz"
    # Append supports recovery after partial cleanup without losing its audit.
    with gzip.open(journal, "at", encoding="utf-8") as stream:
        for path in files:
            h = hashlib.sha256()
            with path.open("rb") as source:
                for block in iter(lambda: source.read(4 << 20), b""):
                    h.update(block)
            size = path.stat().st_size
            stream.write(json.dumps({"path": str(path.relative_to(root)),
                                     "size": size, "sha256": h.hexdigest()}) + "\n")
            stream.flush()
            path.unlink()
            removed += 1
            total += size
    return {"files": removed, "bytes": total}


def publisher(root, validate):
    """Caller holds the publisher lock; retain two distinct successes per channel."""
    root = Path(root).absolute()
    if not ordinary(root):
        raise ValueError("Retention refuses symlink work directories")
    runs = []
    for run in sorted(root.iterdir(), reverse=True):
        if not RUN.fullmatch(run.name) or not run.is_dir() or not ordinary(run):
            continue
        result = run / "result.json"
        if result.is_file() and accepted(value := read(result)):
            if value.get("channel") in ("beta", "stable"):
                runs.append((run, value))
    pins = set()
    for pointer in root.glob("latest-*.json"):
        target = Path(read(pointer).get("work_dir", "")).absolute()
        if target.parent == root:
            pins.add(target)
    for channel in ("beta", "stable"):
        seen = set()
        for run, value in runs:
            if value["channel"] != channel:
                continue
            sha = value.get("manifest_sha256")
            if len(seen) < 2 and sha not in seen:
                pins.add(run)
                seen.add(sha)
    # All retained rollback snapshots must pass before any payload is deleted.
    protected_hashes = set()
    for run, value in runs:
        if run in pins:
            manifest = run / "snapshot" / "cn-manifest.json"
            validate(manifest.parent)
            sha = hashlib.sha256(manifest.read_bytes()).hexdigest()
            if sha != value.get("manifest_sha256"):
                raise ValueError("Retained publication differs from its receipt")
            protected_hashes.add(sha)
    results = []
    for run, value in runs:
        scopes = list(TRANSIENT)
        if run not in pins:
            scopes.append("snapshot")
        # Keep a unique prior snapshot until another full rollback copy exists.
        before = run / "before" / "cn-manifest.json"
        if (run in pins and before.is_file()
                and hashlib.sha256(before.read_bytes()).hexdigest() not in protected_hashes):
            scopes.remove("before")
        deleted = {name: drop_payloads(run / name) for name in scopes}
        write(run / "local-retention.json", {
            "schema": 1, "status": "completed",
            "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "complete_snapshot_retained": run in pins, "payloads": deleted,
        })
        results.append({"run": str(run), "payloads": deleted})
    return results


def monitor(work_root, cache):
    """Caller holds the audit lock; keep two successful complete audit snapshots."""
    work_root, cache = Path(work_root).absolute(), Path(cache).absolute()
    if not ordinary(work_root) or not ordinary(cache):
        raise ValueError("Retention refuses symlink audit roots")
    good = []
    for run in sorted(work_root.iterdir(), reverse=True):
        result = run / "cn-public-acceptance.json"
        if not run.is_dir() or not ordinary(run) or not result.is_file():
            continue
        state = run / "run-state.json"
        if state.is_file() and read(state).get("status") not in ("completed", "complete", "recovered"):
            continue
        value = read(result)
        channels = value.get("channels", {})
        if (not value.get("errors") and set(channels) == {"beta", "stable"}
                and all(v.get("snapshot_verified") is True for v in channels.values())):
            good.append(run)
    results = []
    for run in good[2:]:
        results.append({"run": str(run), **drop_payloads(run / "cn-acceptance")})
    # Receipts pin reusable objects; old complete audits have their own files.
    for channel in ("beta", "stable"):
        state = cache / channel / "state.json"
        objects = cache / channel / "objects"
        if not state.is_file() or not ordinary(state) or not ordinary(objects):
            continue
        receipts = read(state).get("receipts", {})
        keep = {v["sha256"] for v in receipts.values() if v.get("sha256")}
        if not keep:
            continue
        for path in objects.glob("*"):
            if (re.fullmatch("[a-f0-9]{64}", path.name) and path.name not in keep
                    and ordinary(path) and path.is_file()):
                path.unlink()
    return results


def after_publication(work_root, validate):
    """Cleanup errors are separate from the accepted publication's outcome."""
    root = Path(work_root)
    try:
        result = {"status": "completed", "runs": publisher(root, validate)}
    except (OSError, ValueError, KeyError) as error:
        result = {"status": "deferred", "error": str(error)}
    try:
        write(root / "latest-local-retention.json", result)
    except OSError as error:
        result = {"status": "deferred", "error": "Cannot write cleanup receipt: " + str(error)}
    return result


def distribution(root, publisher_root, validate):
    """Only dual-channel batches bound to successful publisher receipts qualify."""
    root, publisher_root = Path(root).absolute(), Path(publisher_root).absolute()
    if not ordinary(root) or not ordinary(publisher_root):
        raise ValueError("Retention refuses symlink release roots")
    good = []
    for day in root.iterdir():
        if not re.fullmatch(r"\d{8}", day.name) or not day.is_dir():
            continue
        for batch in day.iterdir():
            record = batch / "release-record.json"
            if not ordinary(batch) or not record.is_file():
                continue
            value = read(record)
            if set(value.get("published_channels", [])) != {"beta", "stable"}:
                continue
            state = batch / "run-state.json"
            if state.is_file() and read(state).get("status") != "completed":
                continue
            hashes = {}
            for channel in ("beta", "stable"):
                evidence = value.get("channels", {}).get(channel, {})
                receipt = Path(evidence.get("publication_result", "")).absolute()
                if (receipt.name != "result.json" or receipt.parent.parent != publisher_root
                        or not ordinary(receipt) or not receipt.is_file()):
                    break
                result = read(receipt)
                if (not accepted(result) or result.get("channel") != channel
                        or result.get("manifest_sha256") != evidence.get("manifest_sha256")):
                    break
                hashes[channel] = result["manifest_sha256"]
            if len(hashes) == 2:
                good.append((value.get("checked_at", ""), batch, hashes))
    good.sort(key=lambda v: (v[0], str(v[1])), reverse=True)
    pins, seen = set(), set()
    for _, batch, hashes in good:
        identity = tuple(sorted(hashes.items()))
        if len(seen) < 2 and identity not in seen:
            seen.add(identity)
            pins.add(batch)
    for _, batch, hashes in good:
        if batch in pins:
            for channel, sha in hashes.items():
                snapshot = batch / "publication" / (channel + "-snapshot")
                validate(snapshot)
                if hashlib.sha256((snapshot / "cn-manifest.json").read_bytes()).hexdigest() != sha:
                    raise ValueError("Retained release differs from publisher receipt")
    results = []
    for _, batch, _ in good:
        if batch in pins:
            continue
        targets = [p for p in batch.iterdir() if p.is_dir() and ordinary(p)
                   and (p.name.startswith("publication")
                        or p.name in ("apps-online-out", "store-online-out"))]
        removed = {p.name: drop_payloads(p) for p in targets}
        archives = []
        for repo in ("mgu-store", "idrive-apps"):
            archive = batch / (repo + "-online.zip")
            proof = batch / (repo + "-online-verification.json")
            if not (archive.is_file() and proof.is_file() and ordinary(archive) and ordinary(proof)):
                continue
            expected = read(proof).get("archive_digest", "")
            h = hashlib.sha256()
            with archive.open("rb") as stream:
                for block in iter(lambda: stream.read(4 << 20), b""):
                    h.update(block)
            if expected != "sha256:" + h.hexdigest():
                continue
            archives.append({"path": archive.name, "size": archive.stat().st_size,
                             "sha256": h.hexdigest()})
        if archives:
            # Persist archive identity before unlinking its accepted build input.
            write(batch / "local-retention-online-archives.json", archives)
            for item in archives:
                (batch / item["path"]).unlink()
            removed["online-archives"] = {
                "files": len(archives), "bytes": sum(item["size"] for item in archives),
            }
        write(batch / "local-retention.json", {
            "status": "completed", "complete_snapshot_retained": False,
            "payloads": removed,
        })
        results.append({"run": str(batch), "payloads": removed})
    return results

"""Inspect Git index blobs, including unchanged tracked files in CI. No value logging."""

import hashlib
import json
import re
import subprocess
from pathlib import PurePosixPath


def git(*args):
    return subprocess.check_output(["git", *args])


def check():
    manifest_path = "scripts/synthetic-digests.json"
    manifest = json.loads(git("show", ":" + manifest_path))
    errors = []
    seen = set()
    if not isinstance(manifest, dict) or any(
        not isinstance(d, str)
        or not re.fullmatch("[a-f0-9]{64}", d)
        or not k.startswith("src/wealth/examples/synthetic/")
        for k, d in manifest.items()
    ):
        return [manifest_path]
    for raw in git("ls-files", "--stage", "-z").split(b"\0"):
        if not raw:
            continue
        meta, path = raw.split(b"\t", 1)
        mode, oid, stage = meta.split()
        name = path.decode("utf-8")
        p = PurePosixPath(name)
        if mode not in (b"100644", b"100755") or stage != b"0":
            errors.append(name)
            continue
        data = git("cat-file", "blob", oid.decode())
        if name.startswith("src/wealth/examples/synthetic/"):
            seen.add(name)
            if manifest.get(name) != hashlib.sha256(data).hexdigest():
                errors.append(name)
            continue
        forbidden = (
            {"private", "backups", "runtime", "exports", "statements", ".ssh"}
            & set(i.lower() for i in p.parts)
            or p.name.startswith((".env", ".wealth-login-"))
            or p.suffix.lower()
            in {
                ".csv",
                ".xlsx",
                ".xls",
                ".json",
                ".txt",
                ".tsv",
                ".ofx",
                ".qif",
                ".zip",
                ".pdf",
                ".db",
                ".sqlitedb",
                ".sqlite",
                ".sqlite3",
                ".bak",
                ".png",
                ".jpg",
                ".jpeg",
                ".pem",
                ".key",
                ".p12",
            }
        )
        if name == manifest_path:
            continue
        if (
            forbidden
            or b"\x00" in data
            or re.search(
                rb"(?:gh[pousr]_[A-Za-z0-9]{24,}|github_pat_[A-Za-z0-9_]{24,}|/(?:Users|home)/[a-zA-Z0-9_.-]+/|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|(?<!\d)62\d{14,17}(?!\d))",
                data,
            )
        ):
            errors.append(name)
    if set(manifest) != seen:
        errors.append(manifest_path)
    return errors


if __name__ == "__main__":
    failures = check()
    for f in failures:
        print("需核查的暂存路径", f)
    raise SystemExit(bool(failures))

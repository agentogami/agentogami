"""04.85/D207: remove only unused, exact upstream browser directories.

The fixed service calls chromium.launch(headless=True); Playwright selects its
separate headless shell. Keep that executable and every OS library unchanged.
The final scratch stage excludes removed bytes, including from exported layers.
"""
import hashlib
import json
from pathlib import Path
import shutil
import re


def sha(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def tree_identity(root):
    rows = []
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            rows.append([name, "symlink", path.readlink().as_posix()])
        elif path.is_file():
            rows.append([name, "file", path.stat().st_size, sha(path)])
        elif path.is_dir():
            rows.append([name, "directory"])
        else:
            raise ValueError("unsupported browser filesystem entry")
    return {"entries": len(rows), "bytes": sum(row[2] for row in rows if row[1] == "file"),
        "sha256": hashlib.sha256(json.dumps(rows, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()}


def prune(root, notices, lock):
    for relative, expected in lock["retained"].items():
        path = root / relative
        if path.is_symlink() or sha(path) != expected:
            raise ValueError("required renderer browser differs")
    for name, expected in lock["removed"].items():
        path = root / name
        if not re.fullmatch(r"[a-z0-9_-]+", name) or path.is_symlink() or not path.is_dir() or tree_identity(path) != expected:
            raise ValueError("unused browser payload differs")
    # Validate ALL payloads before the first deletion; never prune on partial proof.
    for name in lock["removed"]:
        path = root / name
        for source in path.rglob("*"):
            if source.is_file() and any(marker in source.name.lower() for marker in ("license", "copying", "notice")):
                target = notices / name / source.relative_to(path)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
        shutil.rmtree(path)
    notices.mkdir(parents=True, exist_ok=True)
    (notices / "removed-inventory.json").write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    lock = json.loads(Path("/app/unused_browsers.lock.json").read_text())
    prune(Path("/ms-playwright"), Path("/app/removed-browser-notices"), lock)

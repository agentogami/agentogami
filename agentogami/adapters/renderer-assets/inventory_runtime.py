"""04.85: emit exact runtime facts and retained distribution notices as a tar.

Executed only in our owned, network-none renderer images. Nothing from a
reference checkout is executed. Only these explicit metadata roots are read.
"""
import hashlib
import importlib.metadata
import io
import json
from pathlib import Path
import sys
import tarfile


def sha(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for data in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(data)
    return result.hexdigest()


def package_rows(status):
    rows = []
    for paragraph in status.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in paragraph.splitlines() if ": " in line and not line.startswith(" "))
        if fields.get("Status") != "install ok installed":
            continue
        source = fields.get("Source", fields["Package"]).split()
        rows.append({"package": fields["Package"], "version": fields["Version"],
            "architecture": fields["Architecture"], "source": source[0],
            "source_version": source[1].strip("()") if len(source) > 1 else fields["Version"]})
    return sorted(rows, key=lambda row: row["package"])


def main():
    status = Path("/var/lib/dpkg/status")
    facts = {"python": sys.version.split()[0], "dpkg_status_sha256": sha(status),
        "os_packages": package_rows(status.read_text()),
        "python_packages": sorted([[d.metadata["Name"], d.version] for d in importlib.metadata.distributions()])}
    paths = {status}
    # OS copyright symlinks are followed into the same installed doc tree.
    for root in (Path("/usr/share/doc"), Path("/usr/share/common-licenses")):
        for path in root.rglob("*"):
            if path.is_file() and (root.name == "common-licenses" or any(
                    marker in path.name.lower() for marker in ("copyright", "license", "copying", "notice"))):
                paths.add(path)
    for dist in importlib.metadata.distributions():
        for relative in dist.files or ():
            name = str(relative)
            if any(marker in name.lower() for marker in ("license", "copying", "notice")) or name.endswith(("/METADATA", "/RECORD")):
                path = Path(dist.locate_file(relative))
                if path.is_file():
                    paths.add(path)
    browser = Path("/ms-playwright/chromium_headless_shell-1228/chrome-headless-shell-linux64/chrome-headless-shell")
    driver = Path("/usr/local/lib/python3.12/dist-packages/playwright/driver")
    if browser.is_file():
        facts.update(browser_sha256=sha(browser), node_sha256=sha(driver / "node"),
            driver_sha256=sha(driver / "package/lib/coreBundle.js"),
            ffmpeg_executable_present=Path("/ms-playwright/ffmpeg-1011/ffmpeg-linux").exists(),
            browser_directories=sorted(path.name for path in Path("/ms-playwright").iterdir() if path.is_dir()))
        paths.add(driver / "package/lib/coreBundle.js")  # exact modified source, not just a provenance label
        for root in (Path("/ms-playwright"), driver):
            for path in root.rglob("*"):
                if path.is_file() and any(marker in path.name.lower() for marker in ("license", "copying", "notice")):
                    paths.add(path)
        paths.update(path for path in Path("/app/removed-browser-notices").rglob("*") if path.is_file())
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
        for path in sorted(paths):
            data = path.read_bytes()
            member = tarfile.TarInfo(path.as_posix().lstrip("/"))
            member.size = len(data)
            member.mode = 0o644
            archive.addfile(member, io.BytesIO(data))
        data = (json.dumps(facts, indent=2, sort_keys=True) + "\n").encode()
        member = tarfile.TarInfo("inventory.json")
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))


if __name__ == "__main__":
    main()

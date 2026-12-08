"""04.85/D192: prepare exact renderer inputs, offline contexts and local receipts.

Acquisition is explicit; assembly/build never installs into the host interpreter.
This does not activate a host or grant distribution clearance. See MATERIALS.md.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from urllib.request import urlopen
from uuid import uuid4
import zipfile

ROOT = Path(__file__).resolve().parents[1]
ASSETS = Path("agentogami/adapters/renderer-assets")


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def child(root, relative):
    path = PurePosixPath(relative)
    if (not relative or path.is_absolute() or ".." in path.parts or "\\" in relative
            or ":" in relative or path.as_posix() != relative):
        raise ValueError("invalid locked relative path")
    result = root.joinpath(*path.parts)
    if not result.resolve().is_relative_to(root.resolve()):
        raise ValueError("locked path escapes output")
    return result


# Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
# scripts/ci/archive_inputs.py:InputPin.__post_init__, with changes: HTTPS only,
# no mirror credentials or single-user package manager dependency.
def validate_input(item):
    child(Path.cwd(), item["path"])
    parsed = urlsplit(item["url"])
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError("locked inputs require credential-free HTTPS")
    if not re.fullmatch("[0-9a-f]{64}", item["sha256"]):
        raise ValueError("locked input requires exact SHA256")


def verify_inputs(directory, items):
    verified = {}
    for item in items:
        validate_input(item)
        path = child(directory, item["path"])
        if not path.is_file():
            raise ValueError("missing locked input: " + item["path"])
        if digest(path) != item["sha256"]:
            raise ValueError("SHA256 differs: " + item["path"])
        verified[item["path"]] = item["sha256"]
    return verified


def acquire(directory, items):
    """Publish a downloaded input only after reading back its locked digest."""
    for item in items:
        validate_input(item)
        target = child(directory, item["path"])
        if target.exists():
            verify_inputs(directory, [item])
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".download-", dir=target.parent) as temporary:
            part = Path(temporary) / "input"
            with urlopen(item["url"], timeout=60) as response, part.open("wb") as stream:
                if urlsplit(response.url).scheme != "https":
                    raise ValueError("input redirected away from HTTPS")
                shutil.copyfileobj(response, stream, length=1024 * 1024)
            if digest(part) != item["sha256"]:
                raise ValueError("download SHA256 differs: " + item["path"])
            part.replace(target)


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="")


def canonical(path):
    return path.read_bytes().replace(b"\r\n", b"\n")


def assemble(root, output, lock):
    """Only named, verified inputs enter fresh contexts; no ambient source copy."""
    verified = verify_inputs(output / "inputs", lock["downloads"])
    for relative, expected in lock["sources"].items():
        if hashlib.sha256(canonical(child(root, relative))).hexdigest() != expected:
            raise ValueError("source SHA256 differs: " + relative)
    contexts = {}
    for kind, paths in lock["contexts"].items():
        context = output / (kind + "-context")
        context.mkdir()  # no stale context from an interrupted or different build
        for source, destination in paths.items():
            target = child(context, destination)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(canonical(child(root, source)))
        if kind == "worker":
            for item in lock["downloads"]:
                if item.get("runtime_wheel"):
                    target = context / "wheelhouse" / item["path"]
                    target.parent.mkdir(exist_ok=True)
                    shutil.copyfile(output / "inputs" / item["path"], target)
        else:
            wheel = next(item for item in lock["downloads"] if item.get("broker_wheel"))
            with zipfile.ZipFile(output / "inputs" / wheel["path"]) as archive:
                for member in archive.infolist():
                    # Verify every path before extraction, including ignored entries.
                    destination = child(context, member.orig_filename.rstrip("/"))
                    if member.is_dir():
                        continue
                    if member.external_attr >> 16 & 0o170000 == 0o120000:
                        raise ValueError("wheel symlink is unsupported")
                    if not (member.filename.startswith("h11/") or member.filename.startswith("h11-0.16.0.dist-info/")):
                        raise ValueError("unexpected h11 wheel member")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(archive.read(member))
        contexts[kind] = {p.relative_to(context).as_posix(): digest(p)
            for p in sorted(context.rglob("*")) if p.is_file()}
    receipt = {"schema": 1, "kind": "renderer", "inputs": verified, "sources": lock["sources"],
        "contexts": contexts, "distribution_ready": False}
    write_json(output / "assembly.json", receipt)
    return receipt


def check_frozen(root, output, lock, receipt):
    if verify_inputs(output / "inputs", lock["downloads"]) != receipt["inputs"]:
        raise ValueError("locked inputs changed during preparation")
    sources = {path: hashlib.sha256(canonical(child(root, path))).hexdigest() for path in lock["sources"]}
    if sources != receipt["sources"]:
        raise ValueError("source changed during preparation")
    for kind, expected in receipt["contexts"].items():
        context = output / (kind + "-context")
        actual = {p.relative_to(context).as_posix(): digest(p) for p in context.rglob("*") if p.is_file()}
        if actual != expected:
            raise ValueError("context changed during preparation: " + kind)


def command(args, output, name, *, stdin=None):
    result = subprocess.run(args, input=stdin, capture_output=True, timeout=1800)
    (output / (name + ".stdout")).write_bytes(result.stdout)
    (output / (name + ".stderr")).write_bytes(result.stderr)
    write_json(output / (name + ".command.json"), {"command": args, "exit_code": result.returncode})
    if result.returncode:
        raise ValueError("renderer command failed; see " + name + ".stderr")
    return result.stdout


def inspect_image(value, output, name):
    data = json.loads(command(["docker", "image", "inspect", value], output, name))[0]
    if data["Os"] != "linux" or data["Architecture"] != "amd64":
        raise ValueError("renderer image platform differs")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", data["Id"]):
        raise ValueError("Docker did not return a local image ID")
    return {"image_id": data["Id"], "repo_digests": data.get("RepoDigests", []),
        "config": data["Config"], "rootfs": data["RootFS"], "descriptor": data.get("Descriptor") or {}}


def build(output, lock, *, builder=None, download=False):
    images = {}
    for kind, base in lock["bases"].items():
        if download:
            command(["docker", "pull", "--platform", "linux/amd64", base], output, kind + "-pull")
        inspect_image(base, output, kind + "-base")
        iid = output / (kind + ".iid")
        metadata = output / (kind + "-build-metadata.json")
        tag = "agentogami-renderer-inputs:" + uuid4().hex + "-" + kind
        args = ["docker", "buildx", "build"]
        if builder:
            args += ["--builder", builder]
        args += ["--platform", "linux/amd64", "--network=none", "--pull=false", "--provenance=false",
            "--load", "--tag", tag, "--iidfile", str(iid), "--metadata-file", str(metadata),
            "-f", str(output / (kind + "-context") / "Dockerfile"),
            str(output / (kind + "-context"))]
        command(args, output, kind + "-build")
        images[kind] = inspect_image(tag, output, kind + "-image")
        descriptors = json.loads(metadata.read_text())
        # The containerd image store (Docker 29 default) omits the config digest from buildx
        # metadata; its local image descriptor still names the exact OCI config blob.
        config = descriptors.get("containerimage.config.digest") or \
            (images[kind]["descriptor"].get("annotations") or {}).get("config.digest")
        manifest = descriptors["containerimage.digest"]
        build_iid = iid.read_text().strip()
        if any(not re.fullmatch(r"sha256:[0-9a-f]{64}", value) for value in (config, manifest, build_iid)):
            raise ValueError("build metadata lacks exact OCI identities")
        if build_iid not in (config, manifest):
            raise ValueError("build IID differs from both OCI descriptors")
        images[kind].update(build_iid=build_iid, local_tag=tag, oci_config_digest=config, manifest_digest=manifest)
    return images


def inventory(output, images, lock):
    """Capture actual runtime/config/notices; materials cannot be inferred from a tag."""
    for kind, image in images.items():
        script = canonical(ROOT / ASSETS / "inventory_runtime.py")
        args = ["docker", "run", "--rm", "--name", "agentogami-renderer-materials-" + uuid4().hex,
            "--pull", "never", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--user", "65534:65534", "-i",
            "--entrypoint", "python3" if kind == "worker" else "python", image["image_id"], "-B", "-"]
        data = command(args, output, kind + "-materials", stdin=script)
        # The archive contains only explicit notice/source/metadata roots, no host env.
        import io
        import tarfile
        destination = output / "materials" / kind
        destination.mkdir(parents=True)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            for member in archive:
                path = child(destination, member.name)
                if not member.isfile():
                    raise ValueError("material archive contains a non-file")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(archive.extractfile(member).read())
        actual = json.loads((destination / "inventory.json").read_text())
        expected = lock["runtime"][kind]
        for key, value in expected.items():
            if actual.get(key) != value:
                raise ValueError("runtime inventory differs: " + kind + "/" + key)
        image["runtime"] = actual
        image["materials"] = {p.relative_to(destination).as_posix(): digest(p)
            for p in sorted(destination.rglob("*")) if p.is_file()}
    return images


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--download-inputs", action="store_true")
    parser.add_argument("--accept-locked-inventory", action="store_true")
    parser.add_argument("--builder")
    args = parser.parse_args(argv)
    if not args.output_dir.is_absolute():
        parser.error("--output-dir must be absolute")
    if not args.accept_locked_inventory:
        parser.error("review the lock and pass --accept-locked-inventory")
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    # No stale successful receipt may survive any failed retry.
    receipt = output / "renderer-receipt.json"
    if receipt.exists():
        raise ValueError("use a fresh output directory; previous receipts are immutable")
    lock_path = ROOT / ASSETS / "inputs.lock.json"
    lock_sha, script_sha = digest(lock_path), digest(Path(__file__))
    lock = json.loads(lock_path.read_text())
    if args.download_inputs:
        acquire(output / "inputs", lock["downloads"])
    assembled = assemble(ROOT, output, lock)
    images = inventory(output, build(output, lock, builder=args.builder, download=args.download_inputs), lock)
    check_frozen(ROOT, output, lock, assembled)
    if digest(lock_path) != lock_sha or digest(Path(__file__)) != script_sha:
        raise ValueError("renderer lock/helper changed during preparation")
    assembled.update(images=images, environment={
        "AGENTOGAMI_TEST_RENDERER_IMAGE": images["worker"]["image_id"],
        "AGENTOGAMI_TEST_RENDERER_BROKER_IMAGE": images["broker"]["image_id"],
        "AGENTOGAMI_TEST_RENDERER_NSS_DEB": str(output / "inputs" / lock["nss_deb"])},
        status="local-test-artifact", distribution_materials=lock["distribution_materials"],
        frozen=True, lock_sha256=lock_sha, helper_sha256=script_sha)
    write_json(receipt, assembled)
    print(str(receipt))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)

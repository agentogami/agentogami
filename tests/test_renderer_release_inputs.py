"""04.85 portable renderer preparation uses exact inputs, never a host install."""
from pathlib import Path
import importlib.util
import hashlib
import zipfile
import json
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


def helper():
    path = ROOT / "scripts" / "renderer_release_inputs.py"
    assert path.is_file(), "04.85 requires portable hash-verified renderer input assembly"
    spec = importlib.util.spec_from_file_location("renderer_release_inputs", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_renderer_portable_inputs_refuse_missing_or_changed_bytes_before_context(tmp_path):
    api = helper()
    source = tmp_path / "source"
    source.mkdir()
    item = {"path": "wheel.whl", "sha256": hashlib.sha256(b"reviewed").hexdigest(),
        "url": "https://files.pythonhosted.org/wheel.whl"}
    with pytest.raises(ValueError, match="missing locked input"):
        api.verify_inputs(source, [item])
    (source / "wheel.whl").write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA256 differs"):
        api.verify_inputs(source, [item])
    (source / "wheel.whl").write_bytes(b"reviewed")
    assert api.verify_inputs(source, [item]) == {"wheel.whl": item["sha256"]}


def prepared(tmp_path, *, member="h11/__init__.py"):
    root, output = tmp_path / "repo", tmp_path / "delivery"
    root.mkdir()
    (root / "worker.py").write_bytes(b"# reviewed source\r\n")
    (root / "Dockerfile").write_bytes(b"FROM locked\n")
    (output / "inputs").mkdir(parents=True)
    wheel = output / "inputs" / "h11.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(member.replace("\\", "X"), b"# exact h11 source\n")
    if "\\" in member:
        # ZipInfo normalizes Windows separators when writing; plant the actual
        # archive bytes that an upstream Unix writer could have supplied.
        wheel.write_bytes(wheel.read_bytes().replace(member.replace("\\", "X").encode(), member.encode()))
    lock = {"downloads": [{"path": "h11.whl", "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
        "url": "https://files.pythonhosted.org/h11.whl", "runtime_wheel": True, "broker_wheel": True}],
        "sources": {"worker.py": hashlib.sha256(b"# reviewed source\n").hexdigest(),
            "Dockerfile": hashlib.sha256(b"FROM locked\n").hexdigest()},
        "contexts": {"worker": {"worker.py": "agentogami/worker.py", "Dockerfile": "Dockerfile"},
            "broker": {"Dockerfile": "Dockerfile"}}}
    return root, output, lock


def test_renderer_portable_contexts_are_explicit_offline_and_reject_source_drift(tmp_path):
    api = helper()
    root, output, lock = prepared(tmp_path)
    (root / "ambient.txt").write_bytes(b"must never be copied")
    result = api.assemble(root, output, lock)
    assert set(result["contexts"]["worker"]) == {"Dockerfile", "agentogami/worker.py", "wheelhouse/h11.whl"}
    assert (output / "worker-context/agentogami/worker.py").read_bytes() == b"# reviewed source\n"
    assert (output / "broker-context/h11/__init__.py").read_bytes() == b"# exact h11 source\n"
    assert result["distribution_ready"] is False
    # A fresh assembly must verify source before creating either context.
    other = tmp_path / "other"
    (other / "inputs").mkdir(parents=True)
    (other / "inputs/h11.whl").write_bytes((output / "inputs/h11.whl").read_bytes())
    (root / "worker.py").write_bytes(b"# unreviewed source\n")
    with pytest.raises(ValueError, match="source SHA256 differs"):
        api.assemble(root, other, lock)
    assert not (other / "worker-context").exists()


@pytest.mark.parametrize("member", ["../outside", "/absolute", "h11/../../outside", "h11\\outside"])
def test_renderer_portable_wheel_extraction_refuses_escaping_members(tmp_path, member):
    api = helper()
    root, output, lock = prepared(tmp_path, member=member)
    with pytest.raises(ValueError, match="invalid locked relative path"):
        api.assemble(root, output, lock)
    assert not (output / "assembly.json").exists()


def test_renderer_unused_browser_pruning_verifies_payload_and_retains_used_runtime(tmp_path):
    path = ROOT / "agentogami/adapters/renderer-assets/prune_unused_browsers.py"
    assert path.is_file(), "04.85 requires hash-checked unused-browser pruning with retained notices"
    spec = importlib.util.spec_from_file_location("prune_unused_browsers", path)
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    root = tmp_path / "browsers"
    (root / "headless").mkdir(parents=True)
    (root / "unused").mkdir()
    (root / "headless/browser").write_bytes(b"required Chromium")
    (root / "unused/browser").write_bytes(b"unused payload")
    (root / "unused/LICENSE").write_bytes(b"retain this notice")
    lock = {"retained": {"headless/browser": hashlib.sha256(b"required Chromium").hexdigest()},
        "removed": {"unused": api.tree_identity(root / "unused")}}
    (root / "unused/browser").write_bytes(b"unreviewed payload")
    with pytest.raises(ValueError, match="unused browser payload differs"):
        api.prune(root, tmp_path / "notices", lock)
    assert (root / "unused/LICENSE").is_file()
    (root / "unused/browser").write_bytes(b"unused payload")
    api.prune(root, tmp_path / "notices", lock)
    assert not (root / "unused").exists()
    assert (root / "headless/browser").read_bytes() == b"required Chromium"
    assert (tmp_path / "notices/unused/LICENSE").read_bytes() == b"retain this notice"


def test_renderer_build_resolves_engine_config_and_manifest_identities_separately(tmp_path, monkeypatch):
    api = helper()
    calls = []
    def engine(args, **kwargs):
        calls.append(args)
        if args[:3] == ["docker", "buildx", "build"]:
            assert "--tag" in args, "buildx IIDs must be resolved through an owned loaded tag"
            assert "--metadata-file" in args, "portable receipts need actual OCI config and manifest descriptors"
            assert "--network=none" in args and "--pull=false" in args and "--load" in args
            Path(args[args.index("--iidfile") + 1]).write_text("sha256:" + "1" * 64)
            Path(args[args.index("--metadata-file") + 1]).write_text(json.dumps({
                "containerimage.config.digest": "sha256:" + "1" * 64,
                "containerimage.digest": "sha256:" + "6" * 64}))
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        assert args[:3] == ["docker", "image", "inspect"]
        assert args[3] != "sha256:" + "1" * 64, "a build IID is not necessarily Docker's local image ID"
        value = {"Id": "sha256:" + "2" * 64, "RepoDigests": ["renderer@sha256:" + "3" * 64],
            "Os": "linux", "Architecture": "amd64", "Config": {"User": "65534:65534"},
            "RootFS": {"Type": "layers", "Layers": ["sha256:" + "4" * 64]}}
        return SimpleNamespace(returncode=0, stdout=json.dumps([value]).encode(), stderr=b"")
    monkeypatch.setattr(api.subprocess, "run", engine)
    result = api.build(tmp_path, {"bases": {"worker": "base@sha256:" + "5" * 64}})
    assert result["worker"]["image_id"] == "sha256:" + "2" * 64
    assert result["worker"]["build_iid"] == "sha256:" + "1" * 64
    assert result["worker"]["oci_config_digest"] == "sha256:" + "1" * 64
    assert result["worker"]["manifest_digest"] == "sha256:" + "6" * 64
    assert result["worker"]["repo_digests"] == ["renderer@sha256:" + "3" * 64]
    assert all("pull" not in args for args in calls)


def test_renderer_build_reads_config_digest_from_containerd_image_descriptor(tmp_path, monkeypatch):
    api = helper()
    def engine(args, **kwargs):
        if args[:3] == ["docker", "buildx", "build"]:
            Path(args[args.index("--iidfile") + 1]).write_text("sha256:" + "6" * 64)
            # Docker's containerd image store omits the config digest from the metadata file.
            Path(args[args.index("--metadata-file") + 1]).write_text(json.dumps({
                "containerimage.digest": "sha256:" + "6" * 64}))
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        value = {"Id": "sha256:" + "6" * 64, "RepoDigests": [], "Os": "linux", "Architecture": "amd64",
            "Config": {}, "RootFS": {"Type": "layers", "Layers": []},
            "Descriptor": {"annotations": {"config.digest": "sha256:" + "7" * 64}}}
        return SimpleNamespace(returncode=0, stdout=json.dumps([value]).encode(), stderr=b"")
    monkeypatch.setattr(api.subprocess, "run", engine)
    result = api.build(tmp_path, {"bases": {"worker": "base@sha256:" + "5" * 64}})
    assert result["worker"]["oci_config_digest"] == "sha256:" + "7" * 64
    assert result["worker"]["manifest_digest"] == "sha256:" + "6" * 64


def test_renderer_preparation_refuses_changed_inputs_before_completion_receipt(tmp_path):
    api = helper()
    assert hasattr(api, "check_frozen"), "renderer completion must recheck source/context/input identities"
    root, output, lock = prepared(tmp_path)
    receipt = api.assemble(root, output, lock)
    api.check_frozen(root, output, lock, receipt)
    (output / "worker-context/agentogami/worker.py").write_bytes(b"unreviewed after assembly")
    with pytest.raises(ValueError, match="context changed"):
        api.check_frozen(root, output, lock, receipt)


def test_committed_renderer_lock_hashes_match_the_final_source_files():
    """05.41: a notices or source edit must regenerate the lock; the release gate refuses a stale hash."""
    lock = json.loads((ROOT / "agentogami/adapters/renderer-assets/inputs.lock.json").read_bytes())
    stale = [path for path, expected in lock["sources"].items()
             if hashlib.sha256((ROOT / path).read_bytes().replace(b"\r\n", b"\n")).hexdigest() != expected]
    assert not stale, f"renderer inputs.lock.json is stale for {stale}"

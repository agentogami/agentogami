"""T05.41 remote admission, using an injected offline Git transport."""

from dataclasses import replace
import base64
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/release_dry_run.py"
REPOSITORY = "example/agentogami"
SHA = "a" * 40


def load_dry_run():
    assert SCRIPT.is_file(), "PR release dry-run helper is missing"
    spec = importlib.util.spec_from_file_location("release_dry_run", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def dry_tree(tmp_path):
    (tmp_path / "agentogami").mkdir()
    for name in ("CHANGELOG.md", "agentogami/_version.py"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    return tmp_path


def test_release_pr_dry_run_uses_fresh_remote_and_genuine_checker(dry_tree):
    module = load_dry_run()
    calls = []

    def transport(repository, git):
        calls.append(repository)
        return module.TagListing(repository, f"{SHA}\trefs/tags/v0.0.9\n".encode(), 0, True, time.monotonic())

    assert module.dry_run(dry_tree, REPOSITORY, Path(shutil.which("git")), transport=transport) == 0
    assert calls == [REPOSITORY]


@pytest.mark.parametrize("output", [b"", f"{SHA}\trefs/tags/v0.0.9\n{'b' * 40}\trefs/tags/v0.0.9^{{}}\n".encode()])
def test_release_pr_dry_run_accepts_empty_and_annotated_remote(dry_tree, output):
    module = load_dry_run()
    assert module.dry_run(dry_tree, REPOSITORY, Path(shutil.which("git")), transport=lambda repo, git: module.TagListing(repo, output, 0, True, time.monotonic())) == 0


@pytest.mark.parametrize("change", [
    {"returncode": 1}, {"complete": False}, {"complete": 1}, {"stdout": None},
    {"repository": "attacker/agentogami"}, {"observed_at": 0}, {"observed_at": float("nan")},
    {"observed_at": "future"}, {"stdout": b"a" * (1024 * 1024 + 1)},
    {"stdout": f"{SHA}\trefs/tags/v0.0.9".encode()},
    {"stdout": b"invalid\trefs/tags/v0.0.9\n"},
    {"stdout": f"{SHA}\trefs/heads/main\n".encode()},
    {"stdout": f"{SHA}\trefs/tags/v0.0.9^{{}}\n".encode()},
    {"stdout": f"{SHA}\trefs/tags/v0.0.9\n{'b' * 40}\trefs/tags/v0.0.9\n".encode()},
    {"stdout": f"{SHA}\trefs/tags/bad..name\n".encode()},
    {"stdout": f"{SHA}\trefs/tags/v0.1.0\n".encode()},
])
def test_release_pr_dry_run_refuses_unknown_stale_malformed_or_published(dry_tree, change):
    module = load_dry_run()
    def transport(repo, git):
        # A future stamp is taken when the test runs, not at collection: a long run would age it.
        values = {key: time.monotonic() + 1000 if value == "future" else value for key, value in change.items()}
        return replace(module.TagListing(repo, b"", 0, True, time.monotonic()), **values)
    assert module.dry_run(dry_tree, REPOSITORY, Path(shutil.which("git")), transport=transport) == 1


@pytest.mark.parametrize("repository", ["https://github.com/example/agentogami", "example/../agentogami", "example/agentogami.git", "-owner/repo", "example/repo?x", "example/repo\n", "example/repo/extra"])
def test_release_pr_dry_run_refuses_repository_substitution_before_transport(dry_tree, repository):
    module = load_dry_run()
    def forbidden(*args):
        pytest.fail("unsafe repository reached transport")
    assert module.dry_run(dry_tree, repository, Path(shutil.which("git")), transport=forbidden) == 1


@pytest.mark.parametrize("failure", [OSError("hidden transport detail"), subprocess.TimeoutExpired("git", 30)])
def test_release_pr_dry_run_refuses_transport_failure_without_diagnostics(dry_tree, failure, capsys):
    module = load_dry_run()
    def transport(*args):
        raise failure
    assert module.dry_run(dry_tree, REPOSITORY, Path(shutil.which("git")), transport=transport) == 1
    assert "hidden transport detail" not in capsys.readouterr().err


def test_release_pr_dry_run_preserves_checker_changelog_refusal(dry_tree):
    module = load_dry_run()
    (dry_tree / "CHANGELOG.md").write_bytes(b"# Changelog\n")
    assert module.dry_run(dry_tree, REPOSITORY, Path(shutil.which("git")), transport=lambda repo, git: module.TagListing(repo, b"", 0, True, time.monotonic())) == 1


def test_release_pr_transport_scrubs_checkout_and_host_configuration(monkeypatch, tmp_path):
    module = load_dry_run()
    for name in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_SSH_COMMAND", "GIT_EXEC_PATH", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "GIT_ASKPASS"):
        monkeypatch.setenv(name, "checkout-controlled")
    git = Path(shutil.which("git"))
    with module.git_context(git) as (cwd, env, command):
        assert cwd != ROOT and not (cwd / ".git").exists()
        assert all(value != "checkout-controlled" for value in env.values())
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert "credential.helper=" in command
        assert "http.followRedirects=false" in command
        assert "protocol.allow=never" in command
        assert "http.sslVerify=true" in command
        result = subprocess.run(command + ["check-ref-format", "refs/tags/v0.1.0"], cwd=cwd, env=env, capture_output=True, timeout=5)
        assert result.returncode == 0
    assert not cwd.exists()


def test_release_pr_transport_bounds_output_and_timeout(tmp_path):
    module = load_dry_run()
    with pytest.raises(ValueError, match="output"):
        module.bounded_output([sys.executable, "-I", "-S", "-c", "import sys;sys.stdout.buffer.write(b'x'*10000)"], tmp_path, os.environ.copy(), timeout=5, limit=100)
    with pytest.raises(subprocess.TimeoutExpired):
        module.bounded_output([sys.executable, "-I", "-S", "-c", "import threading;threading.Event().wait(60)"], tmp_path, os.environ.copy(), timeout=0.1, limit=100)


def test_release_pr_transport_never_discovers_parent_checkout_config(monkeypatch, tmp_path):
    module = load_dry_run()
    # A host TMPDIR may point into a checkout. Git must stop before discovering
    # any parent .git/config, even when its global/system config is scrubbed.
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/objects").mkdir()
    (tmp_path / ".git/refs").mkdir()
    (tmp_path / ".git/HEAD").write_bytes(b"ref: refs/heads/main\n")
    (tmp_path / ".git/config").write_bytes(b'[url "ext::unsafe-command"]\n\tinsteadOf = https://github.com/\n')
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with module.git_context(Path(shutil.which("git"))) as (cwd, env, command):
        result = subprocess.run(command + ["ls-remote", "--get-url", "https://github.com/example/agentogami.git"], cwd=cwd, env=env, capture_output=True, timeout=5)
        assert result.returncode == 0
        assert result.stdout.strip() == b"https://github.com/example/agentogami.git"


def test_release_pr_transport_uses_complete_unfiltered_fixed_https_listing(monkeypatch):
    module = load_dry_run()
    calls = []
    def capture(command, cwd, env):
        calls.append(command)
        assert command[-4:] == ["ls-remote", "--tags", "--", "https://github.com/example/agentogami.git"]
        assert cwd != ROOT
        return 0, b""
    monkeypatch.setattr(module, "bounded_output", capture)
    result = module.remote_tags(REPOSITORY, Path(shutil.which("git")))
    assert result.returncode == 0 and result.complete is True and result.stdout == b""
    assert len(calls) == 1


@pytest.mark.parametrize("missing", [None, {}, [], "", False])
def test_release_pr_dry_run_refuses_untyped_missing_evidence(dry_tree, missing):
    module = load_dry_run()
    assert module.dry_run(dry_tree, REPOSITORY, Path(shutil.which("git")), transport=lambda *args: missing) == 1


@pytest.mark.parametrize("listing", [
    f"{SHA}\trefs/tags/old\n{'b' * 40}\trefs/tags/old^{{}}\n{'c' * 40}\trefs/tags/old^{{}}^{{}}\n",
    f"{SHA}\trefs/tags/old\n{SHA}\trefs/tags/old^{{}}\n",
])
def test_release_pr_dry_run_refuses_ambiguous_peeled_identity(dry_tree, listing):
    module = load_dry_run()
    assert module.dry_run(dry_tree, REPOSITORY, Path(shutil.which("git")), transport=lambda repo, git: module.TagListing(repo, listing.encode(), 0, True, time.monotonic())) == 1


def test_release_pr_token_is_ephemeral_and_scoped_to_exact_base_destination(monkeypatch):
    module = load_dry_run()
    token = "ghs_synthetic_offline_token"
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    monkeypatch.setenv("RELEASE_READ_TOKEN", "host-token-must-not-be-inherited")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "http.https://attacker.invalid/.extraheader")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "host-authorization-must-not-be-inherited")
    with module.git_context(Path(shutil.which("git")), repository=REPOSITORY, token=token) as (cwd, env, command):
        assert env["GIT_CONFIG_COUNT"] == "1"
        assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/example/agentogami.git.extraHeader"
        assert env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {encoded}"
        assert token not in repr(command) and encoded not in repr(command)
        assert "RELEASE_READ_TOKEN" not in env
        assert "host-authorization-must-not-be-inherited" not in repr(env)
        assert not list(cwd.iterdir()), "credential material was written to disk"
        # Ask Git's real URL matcher locally; this never contacts a server.
        for url, expected in [
            ("https://github.com/example/agentogami.git", True),
            ("https://github.com/example/other.git", False),
            ("https://github.com/attacker/agentogami.git", False),
            ("https://attacker.invalid/example/agentogami.git", False),
            ("http://github.com/example/agentogami.git", False),
            ("https://github.com/example/agentogami.git.evil", False),
        ]:
            result = subprocess.run(command + ["config", "--get-urlmatch", "http.extraHeader", url], cwd=cwd, env=env, capture_output=True, timeout=5)
            assert (result.returncode == 0) is expected
            if not expected:
                assert encoded.encode() not in result.stdout
        assert "http.followRedirects=false" in command
    with module.git_context(Path(shutil.which("git"))) as (_, env, _):
        assert "GIT_CONFIG_COUNT" not in env
        assert encoded not in repr(env) and token not in repr(env)


@pytest.mark.parametrize("repository", ["attacker.invalid/example/repo", "example/repo\n", "https://github.com/example/repo", None])
def test_release_pr_token_refuses_unvalidated_destination(repository):
    module = load_dry_run()
    with pytest.raises(ValueError):
        with module.git_context(Path(shutil.which("git")), repository=repository, token="ghs_synthetic"):
            pytest.fail("token configuration accepted an unsafe destination")


@pytest.mark.parametrize("token", ["", "ghs_a\r\nheader:evil", "ghs_a b", False, b"ghs_bytes"])
def test_release_pr_token_refuses_malformed_material(token):
    module = load_dry_run()
    with pytest.raises(ValueError):
        with module.git_context(Path(shutil.which("git")), repository=REPOSITORY, token=token):
            pytest.fail("malformed token was accepted")


def test_release_pr_token_only_reaches_remote_git_not_checker_or_logs(dry_tree, monkeypatch, capsys):
    module = load_dry_run()
    token = "ghs_synthetic_private_token"
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    calls = []
    real_bounded = module.bounded_output
    def checker_run(command, cwd, env, **kwargs):
        # The checker is the only child dry_run starts itself (the transport here is a stub): no token in argv or env.
        assert token not in repr(command) + repr(env) + repr(kwargs)
        assert encoded not in repr(command) + repr(env) + repr(kwargs)
        calls.append("checker")
        return real_bounded(command, cwd, env, **kwargs)
    monkeypatch.setattr(module, "bounded_output", checker_run)
    def transport(repo, git, *, token):
        assert token == "ghs_synthetic_private_token"
        calls.append(repo)
        return module.TagListing(repo, b"", 0, True, time.monotonic())
    assert module.dry_run(dry_tree, REPOSITORY, Path(shutil.which("git")), transport=transport, token=token) == 0
    captured = capsys.readouterr()
    assert token not in captured.out + captured.err
    assert encoded not in captured.out + captured.err
    assert calls == [REPOSITORY, "checker"]


def test_release_pr_token_remote_transport_keeps_credentials_out_of_argv_and_files(monkeypatch, capsys):
    module = load_dry_run()
    token = "ghs_synthetic_transport_token"
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    calls = []
    def capture(command, cwd, env):
        assert command[-4:] == ["ls-remote", "--tags", "--", "https://github.com/example/agentogami.git"]
        assert token not in repr(command) and encoded not in repr(command)
        assert env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {encoded}"
        assert not list(cwd.iterdir())
        calls.append(command)
        return 0, b""
    monkeypatch.setattr(module, "bounded_output", capture)
    assert module.remote_tags(REPOSITORY, Path(shutil.which("git")), token=token).complete is True
    assert len(calls) == 1
    assert token not in repr(capsys.readouterr())


def test_release_pr_token_entrypoint_consumes_only_explicit_workflow_token(monkeypatch, dry_tree):
    module = load_dry_run()
    monkeypatch.setenv("RELEASE_READ_TOKEN", "ghs_synthetic_entrypoint_token")
    monkeypatch.setenv("GITHUB_TOKEN", "host-token-is-not-authority")
    calls = []
    def admission(root, repository, git, *, token):
        assert "RELEASE_READ_TOKEN" not in os.environ
        assert token == "ghs_synthetic_entrypoint_token"
        calls.append(repository)
        return 0
    monkeypatch.setattr(module, "dry_run", admission)
    assert module.main(["--root", str(dry_tree), "--repository", REPOSITORY, "--git", shutil.which("git")]) == 0
    assert calls == [REPOSITORY]


# GitHub's installation tokens, which include the Actions GITHUB_TOKEN, are `ghs_<app id>_<JWT>` since the stateless rollout
# (began 2026-04-27, complete 2026-10-02): about 520 characters with two dots. The 2026-10-15 token check rejected the dots, so
# `release-dry-run` refused on every run in CI (the workflow's token is the only one of this shape; gh's local tokens have none).
STATELESS_TOKEN = "ghs_1234567_" + ".".join(["eyJ" + "A" * 36, "B" * 340 + "-_", "C" * 120 + "_-"])


def test_release_pr_token_accepts_githubs_stateless_installation_token_shape(monkeypatch, capsys):
    module = load_dry_run()
    assert len(STATELESS_TOKEN) > 500 and STATELESS_TOKEN.count(".") == 2
    encoded = base64.b64encode(f"x-access-token:{STATELESS_TOKEN}".encode()).decode()
    with module.git_context(Path(shutil.which("git")), repository=REPOSITORY, token=STATELESS_TOKEN) as (_, env, command):
        assert env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {encoded}"
        assert STATELESS_TOKEN not in repr(command) and encoded not in repr(command)
    calls = []
    def capture(command, cwd, env):
        assert env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {encoded}"
        calls.append(command)
        return 0, b""
    monkeypatch.setattr(module, "bounded_output", capture)
    assert module.remote_tags(REPOSITORY, Path(shutil.which("git")), token=STATELESS_TOKEN).complete is True
    assert len(calls) == 1
    assert STATELESS_TOKEN not in repr(capsys.readouterr())


@pytest.mark.parametrize("token", ["ghs_a.b c", "ghs_a.b\r\nheader:evil", "ghs_a/b", "ghs_a:b", "ghs_a=b", "ghs_é.b"])
def test_release_pr_token_still_refuses_anything_that_could_break_out_of_a_header_value(token):
    module = load_dry_run()
    with pytest.raises(ValueError):
        with module.git_context(Path(shutil.which("git")), repository=REPOSITORY, token=token):
            pytest.fail("malformed token was accepted")


def refusal(module, dry_tree, capsys, **options):
    options.setdefault("transport", lambda repo, git: module.TagListing(repo, b"", 0, True, time.monotonic()))
    assert module.dry_run(dry_tree, REPOSITORY, Path(shutil.which("git")), **options) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    return captured.err


def test_release_pr_refusal_names_the_failed_check_for_a_rejected_token(dry_tree, capsys):
    module = load_dry_run()
    # The default transport validates the token before any network use, so this stays offline.
    err = refusal(module, dry_tree, capsys, transport=module.remote_tags, token="ghs_a b")
    assert "check: remote tags; Invalid ephemeral repository read token" in err
    assert "ghs_a b" not in err


def test_release_pr_refusal_names_the_exit_code_of_a_failed_listing(dry_tree, capsys):
    module = load_dry_run()
    err = refusal(module, dry_tree, capsys, transport=lambda repo, git: module.TagListing(repo, b"remote said: SECRET-BODY", 128, True, time.monotonic()))
    assert "check: tag evidence; git ls-remote failed with exit code 128" in err
    assert "SECRET-BODY" not in err


def test_release_pr_refusal_names_the_check_for_each_other_failure_without_remote_data(dry_tree, capsys):
    module = load_dry_run()
    listing = lambda output, **fields: (lambda repo, git: replace(module.TagListing(repo, output, 0, True, time.monotonic()), **fields))
    err = refusal(module, dry_tree, capsys, transport=listing(b"SECRET-LINE\n"))
    assert "check: tag evidence; Malformed remote tag listing" in err and "SECRET-LINE" not in err
    assert "check: tag evidence; Fresh complete successful remote tag evidence is required" in refusal(module, dry_tree, capsys, transport=listing(b"", observed_at=0))
    assert module.dry_run(dry_tree, "https://github.com/example/agentogami", Path(shutil.which("git")), transport=lambda *a: pytest.fail("reached transport")) == 1
    assert "check: repository; Expected a canonical base GitHub owner/repository" in capsys.readouterr().err


def test_release_pr_refusal_names_the_checker_reason_for_a_published_tag_and_a_missing_changelog(dry_tree, capsys):
    module = load_dry_run()
    published = module.TagListing(REPOSITORY, f"{SHA}\trefs/tags/v0.1.0\n".encode(), 0, True, time.monotonic())
    err = refusal(module, dry_tree, capsys, transport=lambda repo, git: replace(published, observed_at=time.monotonic()))
    assert "check: checker; Existing release metadata checker refused the candidate: Release refused: v0.1.0 is already published" in err
    (dry_tree / "CHANGELOG.md").write_bytes(b"# Changelog\n")
    assert "check: changelog; Candidate needs exactly one dated changelog section" in refusal(module, dry_tree, capsys)
    (dry_tree / "agentogami/_version.py").write_bytes(b'__version__ = "not-semver"\n')
    assert "check: release version; Version must be canonical stable X.Y.Z" in refusal(module, dry_tree, capsys)


def test_release_pr_refusal_names_only_the_class_of_an_unexpected_error(dry_tree, capsys):
    module = load_dry_run()
    def transport(*args):
        raise OSError("hidden transport detail /home/runner/secret-path")
    err = refusal(module, dry_tree, capsys, transport=transport)
    assert "check: remote tags; OSError)" in err
    assert "hidden transport detail" not in err and "secret-path" not in err


def fake_checker(tmp_path, body):
    """A stand-in checker: the real one's source with its final check replaced by `body` (an OSError, a flood on stderr)."""
    source = (ROOT / "scripts/check_release.py").read_text(encoding="utf-8")
    needle = "        require_unpublished(args.publication_evidence, args.tag)\n"
    assert source.count(needle) == 1
    path = tmp_path / "check_release.py"
    path.write_text(source.replace(needle, body), encoding="utf-8")
    return path


def test_release_pr_refusal_forwards_only_the_class_of_an_os_error_in_the_checker(dry_tree, tmp_path, monkeypatch, capsys):
    module = load_dry_run()
    monkeypatch.setattr(module, "CHECKER", fake_checker(tmp_path, "        open(args.root / 'no-such-file-xyz').close()\n"))
    err = refusal(module, dry_tree, capsys)
    assert "check: checker; Existing release metadata checker refused the candidate: Release refused: FileNotFoundError)." in err
    assert "no-such-file-xyz" not in err and str(dry_tree) not in err and "Errno" not in err


def test_release_pr_refusal_reads_the_checker_stderr_with_a_bound(dry_tree, tmp_path, monkeypatch, capsys):
    module = load_dry_run()
    flood = "        sys.stderr.write('Release refused: ' + 'x' * 10_000_000)\n        sys.stderr.flush()\n        return 1\n"
    monkeypatch.setattr(module, "CHECKER", fake_checker(tmp_path, flood))
    err = refusal(module, dry_tree, capsys)
    assert "check: checker; Checker error output exceeds limit)." in err
    assert len(err) < 400


def test_release_pr_refusal_drops_checker_stderr_that_is_not_its_own_refusal_line(dry_tree, tmp_path, monkeypatch, capsys):
    module = load_dry_run()
    noise = "        print('Traceback: secret /home/runner/work', file=sys.stderr)\n        return 1\n"
    monkeypatch.setattr(module, "CHECKER", fake_checker(tmp_path, noise))
    err = refusal(module, dry_tree, capsys)
    assert "check: checker; Existing release metadata checker refused the candidate)." in err
    assert "secret" not in err and "/home/runner" not in err


def test_release_pr_bounded_output_can_read_stderr_and_bounds_it(tmp_path):
    module = load_dry_run()
    code, data = module.bounded_output([sys.executable, "-I", "-S", "-c", "import sys;print('out');sys.stderr.write('reason')"],
                                       tmp_path, os.environ.copy(), stderr=True)
    assert (code, data) == (0, b"reason")
    with pytest.raises(ValueError, match="Checker error output exceeds limit"):
        module.bounded_output([sys.executable, "-I", "-S", "-c", "import sys;sys.stderr.write('x'*10000)"],
                              tmp_path, os.environ.copy(), timeout=5, limit=100, stderr=True)

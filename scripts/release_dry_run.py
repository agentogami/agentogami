"""Fresh remote admission for PRs (05.41, design section 12.6).

The trusted caller supplies the base GitHub repository and installed Git path.
No origin, cached snapshot, tag creation, publication or release gate is used.
Later publication must separately bind the admitted tag to the tested commit,
distinguish that tag from a published wheel and enforce never-replace semantics.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import threading
import time


# NET-NEW: one bounded Git listing; 1 MiB comfortably covers thousands of tags.
# A larger repository fails closed rather than accepting a truncated listing.
TIMEOUT = 30
OUTPUT_LIMIT = 1024 * 1024
# NET-NEW: the checker's refusal is one short line; 4 KiB of its error stream is generous, and more is a misbehaving child
# (killed, and the run refused) rather than something to buffer. The line is cut to 200 characters when it is printed.
REASON_LIMIT = 4096
REASON_CHARS = 200
# NET-NEW: consume evidence immediately in this process, never a saved receipt.
MAX_AGE = 60
CHECKER = Path(__file__).resolve().with_name("check_release.py")
# The ephemeral token is a header value, so only these characters may reach Git. Since GitHub's stateless rollout
# (began 2026-04-27, complete 2026-10-02) an installation token, which includes the Actions GITHUB_TOKEN, is
# `ghs_<app id>_<JWT>`: about 520 characters with two dots. The earlier class had no dot, so the workflow's token was refused.
TOKEN = re.compile(r"[A-Za-z0-9._-]+")


@dataclass(frozen=True)
class TagListing:
    repository: str
    stdout: bytes
    returncode: int
    complete: bool
    observed_at: float


def require_repository(repository: str) -> None:
    # GitHub's base repository context, never a URL, fork identity or Git origin.
    if not isinstance(repository, str) or not re.fullmatch(
        r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", repository
    ) or repository.endswith(".git") or ".." in repository:
        raise ValueError("Expected a canonical base GitHub owner/repository")


@contextmanager
def git_context(git: Path, *, repository: str | None = None, token: str | None = None):
    """Git cannot read checkout, global/system config, helpers or proxy env."""
    if not git.is_absolute() or not git.is_file():
        raise ValueError("Trusted installed Git must be an absolute executable path")
    if token is not None:
        require_repository(repository)
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise ValueError("Invalid ephemeral repository read token")
    with tempfile.TemporaryDirectory(prefix="agentogami-release-") as directory:
        cwd = Path(directory)
        env = {
            "HOME": directory, "USERPROFILE": directory,
            "XDG_CONFIG_HOME": directory,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "GIT_CEILING_DIRECTORIES": str(cwd.parent),
            "GCM_INTERACTIVE": "never", "PYTHONUTF8": "1",
            # The offline checker invokes Git's builtin ref verifier by name.
            "PATH": str(git.parent),
        }
        # Windows needs its system directory to locate OS libraries. Nothing
        # else is inherited: GIT_CONFIG_*, SSH, proxy, askpass and TLS overrides
        # from the checkout/host environment cannot alter this HTTPS listing.
        if os.name == "nt":
            env["SystemRoot"] = os.environ["SystemRoot"]
        if token is not None:
            # The trusted workflow supplies its ephemeral contents:read token.
            # Git receives a URL-scoped header only in memory, never argv or a
            # credential file/helper. No redirects can carry it elsewhere.
            encoded = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
            env.update({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"http.https://github.com/{repository}.git.extraHeader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {encoded}",
            })
        command = [
            str(git), "-c", "credential.helper=", "-c", "core.askPass=",
            "-c", "http.proxy=", "-c", "http.followRedirects=false",
            "-c", "http.sslVerify=true", "-c", "protocol.allow=never",
            "-c", "protocol.https.allow=always",
        ]
        yield cwd, env, command


def bounded_output(command, cwd, env, *, timeout=TIMEOUT, limit=OUTPUT_LIMIT, stderr=False):
    """Bound memory while reading; kill/drain the child on overflow or timeout.

    Reads stdout (the other stream is discarded), or with `stderr` the error stream (stdout is discarded)."""
    what = "Checker error" if stderr else "Remote tag"
    with subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL if stderr else subprocess.PIPE,
                          stderr=subprocess.PIPE if stderr else subprocess.DEVNULL) as process:
        stream = process.stderr if stderr else process.stdout
        chunks = []
        failures = []

        def read():
            try:
                data = stream.read(limit + 1)
                chunks.append(data)
                if len(data) > limit:
                    process.kill()
            except OSError as exc:
                failures.append(exc)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise
        finally:
            reader.join(timeout=timeout)
        if reader.is_alive() or failures or len(chunks) != 1:
            raise ValueError(f"{what} output is incomplete")
        if len(chunks[0]) > limit:
            raise ValueError(f"{what} output exceeds limit")
        return process.returncode, chunks[0]


# Ported from hermes-agent@0a374d167 scripts/releases/sequencer.py:_remote_tags
# (L179-196), with changes: trusted HTTPS base identity, all tags, scrubbed Git,
# bounded transport and explicit complete-success proof instead of origin/globs.
def remote_tags(repository: str, git: Path, *, token: str | None = None) -> TagListing:
    require_repository(repository)
    observed_at = time.monotonic()
    with git_context(git, repository=repository, token=token) as (cwd, env, command):
        code, data = bounded_output(command + [
            "ls-remote", "--tags", "--", f"https://github.com/{repository}.git",
        ], cwd, env)
    return TagListing(repository, data, code, True, observed_at)


def tag_names(evidence: TagListing, repository: str) -> list[str]:
    # Deep Agents check-version L411-458: unknown transport is never availability.
    if isinstance(evidence, TagListing) and type(evidence.returncode) is int and evidence.returncode != 0:
        # The exit code is the only diagnostic kept: Git's own output may hold remote data.
        raise ValueError(f"git ls-remote failed with exit code {evidence.returncode}")
    if (not isinstance(evidence, TagListing) or evidence.repository != repository
            or type(evidence.returncode) is not int or evidence.returncode != 0
            or evidence.complete is not True or type(evidence.stdout) is not bytes
            or len(evidence.stdout) > OUTPUT_LIMIT
            or type(evidence.observed_at) not in (int, float)
            or not math.isfinite(evidence.observed_at)
            or not 0 <= time.monotonic() - evidence.observed_at <= MAX_AGE):
        raise ValueError("Fresh complete successful remote tag evidence is required")
    if evidence.stdout and not evidence.stdout.endswith(b"\n"):
        raise ValueError("Remote tag listing is truncated")
    refs = {}
    widths = set()
    for line in evidence.stdout.splitlines():
        match = re.fullmatch(rb"([0-9a-f]{40}|[0-9a-f]{64})\t(refs/tags/[^\x00-\x20\x7f]+)", line)
        if match is None:
            raise ValueError("Malformed remote tag listing")
        sha, ref_bytes = match.groups()
        if not sha.strip(b"0"):
            raise ValueError("Invalid remote object identity")
        ref = ref_bytes.decode("utf-8")
        if ref in refs:
            raise ValueError("Conflicting duplicate remote ref")
        refs[ref] = sha
        widths.add(len(sha))
    if len(widths) > 1:
        raise ValueError("Conflicting remote object formats")
    for ref in refs:
        if ref.endswith("^{}"):
            base = ref[:-3]
            if base.endswith("^{}") or base not in refs or refs[base] == refs[ref]:
                raise ValueError("Remote peeled tag has ambiguous object identity")
    # A tag object and its peeled target are different identities by design;
    # each ref must be unique and the existing checker owns tag-name grammar.
    return [ref[len("refs/tags/"):] for ref in refs if not ref.endswith("^{}")]


def checker_reason(stderr: bytes) -> str:
    """The checker's first error line when it is its own refusal ("Release refused: ..."), as bounded printable ASCII, else
    nothing. The checker gets no token, and prints a message only for its own plain ValueError (its authored text) and the
    class name of any other error, never an OSError's path or the tag listing (tests/test_release_metadata.py)."""
    line = stderr.decode("utf-8", "replace").strip().splitlines()[:1]
    if not line or not line[0].startswith("Release refused: "):
        return ""
    return ": " + re.sub(r"[^\x20-\x7e]", "?", line[0])[:REASON_CHARS]


def dry_run(root: Path, repository: str, git: Path, *, transport=remote_tags, token: str | None = None) -> int:
    check = "repository"  # which check refused; named in the refusal so a failed run says why
    try:
        require_repository(repository)
        check = "release version"
        checker = runpy.run_path(str(CHECKER))
        version = checker["read_version"](root)
        # Extract the claimed date only; the existing checker owns all dated
        # changelog validation, semver, exact tag matching and tag admission.
        check = "changelog"
        dates = re.findall(r"^## \[" + re.escape(version) + r"\] - (.+)$",
                           (root / "CHANGELOG.md").read_text(encoding="utf-8"), re.MULTILINE)
        if len(dates) != 1:
            raise ValueError("Candidate needs exactly one dated changelog section")
        check = "remote tags"
        evidence = transport(repository, git) if token is None else transport(repository, git, token=token)
        check = "tag evidence"
        tags = tag_names(evidence, repository)
        check = "checker"
        with git_context(git) as (cwd, env, _):
            snapshot = cwd / "tags.json"
            snapshot.write_text(json.dumps({"channel": "git-tags", "complete": True, "tags": tags}), encoding="utf-8")
            code, reason = bounded_output([
                sys.executable, "-I", "-S", str(CHECKER), "--root", str(root.resolve()),
                "--tag", f"v{version}", "--date", dates[0], "--publication-evidence", str(snapshot),
            ], cwd, env, limit=REASON_LIMIT, stderr=True)
            if code != 0:
                raise ValueError("Existing release metadata checker refused the candidate" + checker_reason(reason))
        # Do not print remote data, URLs, subprocess diagnostics or credentials.
        print(f"Release PR dry run passed for v{version}; fresh base-repository tags checked; no publication.")
        return 0
    except (OSError, ValueError, SyntaxError, subprocess.TimeoutExpired) as exc:
        # Name the check and, for this script's own refusals (a plain ValueError with authored text), the reason. Any other
        # error is named by its class only: its message can hold a path or remote data.
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(f"Release dry run refused: metadata or fresh remote evidence cannot be verified (check: {check}; {reason}).",
              file=sys.stderr)
        return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--repository", required=True, help="Trusted base GitHub repository context")
    parser.add_argument("--git", required=True, type=Path, help="Trusted installed Git executable")
    args = parser.parse_args(argv)
    # Consume only the explicit workflow input. Host credential variables are
    # not authority, and neither token variable is inherited by child commands.
    token = os.environ.pop("RELEASE_READ_TOKEN", None)
    return dry_run(args.root, args.repository, args.git, token=token)


if __name__ == "__main__":
    raise SystemExit(main())

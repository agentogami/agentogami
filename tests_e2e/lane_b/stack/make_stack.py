#!/usr/bin/env python3
"""Render the lane B deployment into $E2E_B_HOME/stack/generated/ (default ~/agentogami-temp/claude-gates/stage5/e2e-b):

    brain-client/   a copy of clients/brain with the test changes below (the shipped files are never edited)
    stack.env       test-only generated values (mode 600); no real credential, no .env read
    task-sandbox.json, nginx.conf, stack.mode.env

Test changes to the brain copy: provider base_urls point at the offline `gateway` service (so no model call can leave the
machine); three tokens (owner, a second client user, an operator); the deployment-day budget is lifted to USD 40 so a long
test day does not trip the brake; the sandbox config is the reviewed python image pinned by digest, with the admission caps
the operator would set (`max_active_runs`, `max_tenant_active_runs`, `max_queued_runs`).
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

HOME = Path(os.environ.get("E2E_B_HOME", Path.home() / "agentogami-temp/claude-gates/stage5/e2e-b"))
GEN = HOME / "stack" / "generated"
SRC_BRAIN = HOME / "build" / "src" / "clients" / "brain"
SCOPES = ["tools.read", "tools.execute", "workspace.propose", "workspace.build", "workspace.notes", "tasks.read", "tasks.write",
          "credentials.write", "workspace.evaluate", "memory.read", "memory.write"]
OPERATOR = "operator"


def main() -> int:
    GEN.mkdir(parents=True, exist_ok=True)
    sha = (HOME / "build" / "image.sha").read_text().strip()
    client = GEN / "brain-client"
    # in place: a running app container has this directory bind-mounted, and removing the directory itself leaves it a stale mount
    if client.exists():
        for child in client.iterdir():
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    shutil.copytree(SRC_BRAIN, client, ignore=shutil.ignore_patterns("docs", "__pycache__"), dirs_exist_ok=True)
    agent = yaml.safe_load((client / "agent.yaml").read_text(encoding="utf-8"))
    agent["budget"]["per_deployment_day"] = "40.000000"
    agent["budget"]["per_run"] = "5.000000"
    agent["policy"]["roles"]["operator"] = [*agent["policy"]["roles"]["client"], OPERATOR]
    (client / "agent.yaml").write_text(yaml.safe_dump(agent, sort_keys=False, allow_unicode=True, width=10_000), encoding="utf-8")
    deploy = yaml.safe_load((client / "deploy/dev.yaml").read_text(encoding="utf-8"))
    deploy["providers"]["anthropic"]["base_url"] = "http://gateway:9000/api/anthropic"
    deploy["providers"]["openrouter"]["base_url"] = "http://gateway:9000/api/openrouter/v1"
    deploy["budget"] = {"principal_day": {"amount": 40_000_000, "currency": "USD"}}
    deploy["credentials"] = {"active_key_id": "v1", "keys": {"v1": {"secret": "credentials/sealing/v1"}}}
    deploy["identity"] = {"tokens": [
        {"token": {"secret": "tokens_owner"}, "account": "acme", "user": "owner", "scopes": SCOPES, "roles": ["client"], "client_staff": True},
        {"token": {"secret": "tokens_second"}, "account": "acme", "user": "second", "scopes": SCOPES, "roles": ["client"], "client_staff": True},
        *({"token": {"secret": f"tokens_c{n}"}, "account": "acme", "user": f"crowd{n}", "scopes": SCOPES, "roles": ["client"], "client_staff": True} for n in range(1, 13)),
        *({"token": {"secret": f"tokens_b{n}"}, "account": "acme", "user": f"builder{n}", "scopes": SCOPES, "roles": ["client"], "client_staff": True} for n in range(1, 9)),
        {"token": {"secret": "tokens_outsider"}, "account": "other-co", "user": "outsider", "scopes": SCOPES, "roles": ["client"], "client_staff": True},
        {"token": {"secret": "tokens_ops"}, "account": "acme", "user": "ops", "scopes": [*SCOPES, OPERATOR], "roles": ["operator"], "client_staff": True},
    ]}
    (client / "deploy/dev.yaml").write_text(yaml.safe_dump(deploy, sort_keys=False, allow_unicode=True, width=10_000), encoding="utf-8")

    env_path = GEN / "stack.env"
    old = {}
    if env_path.exists():
        old = dict(line.split("=", 1) for line in env_path.read_text().splitlines() if "=" in line and not line.startswith("#"))
    pg = old.get("POSTGRES_PASSWORD") or secrets.token_hex(16)
    values = {
        "POSTGRES_PASSWORD": pg,
        "AGENTOGAMI_DATABASE_URL": f"postgresql+psycopg://agentogami:{pg}@postgres:5432/agentogami",
        "AGENTOGAMI_SECRET_POSTGRES_DSN": f"postgresql+psycopg://agentogami:{pg}@postgres:5432/agentogami",
        "AGENTOGAMI_CLIENT_ID": "e2e-b", "AGENTOGAMI_CLIENT_ROOT": "/client", "AGENTOGAMI_ENV": "dev", "AGENTOGAMI_BIND": "0.0.0.0",
        "AGENTOGAMI_PORT": "8000", "AGENTOGAMI_ARTIFACTS_DIR": "/data/artifacts", "WORKSPACES_DIR": "/data/workspaces",
        "AGENTOGAMI_TRUST_PROXY": "1", "AGENTOGAMI_TASK_SANDBOX_CONFIG": "/e2e/generated/task-sandbox.json",
        "AGENTOGAMI_SECRET_ANTHROPIC_API_KEY": "sk-e2e-b-offline-not-a-credential",
        "AGENTOGAMI_SECRET_OPENAI_API_KEY": "sk-e2e-b-offline-not-a-credential",
        "AGENTOGAMI_SECRET_OPENROUTER_API_KEY": "sk-e2e-b-offline-not-a-credential",
        "AGENTOGAMI_SECRET_TOKENS_OWNER": old.get("AGENTOGAMI_SECRET_TOKENS_OWNER") or "akt-e2eb-owner-" + secrets.token_hex(16),
        "AGENTOGAMI_SECRET_TOKENS_SECOND": old.get("AGENTOGAMI_SECRET_TOKENS_SECOND") or "akt-e2eb-second-" + secrets.token_hex(16),
        **{f"AGENTOGAMI_SECRET_TOKENS_C{n}": old.get(f"AGENTOGAMI_SECRET_TOKENS_C{n}") or f"akt-e2eb-c{n}-" + secrets.token_hex(16) for n in range(1, 13)},
        **{f"AGENTOGAMI_SECRET_TOKENS_B{n}": old.get(f"AGENTOGAMI_SECRET_TOKENS_B{n}") or f"akt-e2eb-b{n}-" + secrets.token_hex(16) for n in range(1, 9)},
        "AGENTOGAMI_SECRET_TOKENS_OUTSIDER": old.get("AGENTOGAMI_SECRET_TOKENS_OUTSIDER") or "akt-e2eb-outsider-" + secrets.token_hex(16),
        "AGENTOGAMI_SECRET_TOKENS_OPS": old.get("AGENTOGAMI_SECRET_TOKENS_OPS") or "akt-e2eb-ops-" + secrets.token_hex(16),
        "AGENTOGAMI_SECRET_CREDENTIALS_SEALING_V1": old.get("AGENTOGAMI_SECRET_CREDENTIALS_SEALING_V1") or secrets.token_hex(32),
    }
    env_path.write_text("# generated by make_stack.py: test-only values, none is a real credential\n"
                        + "".join(f"{k}={v}\n" for k, v in values.items()))
    env_path.chmod(0o600)

    staging = HOME / "sandbox-staging"
    staging.mkdir(exist_ok=True)
    staging.chmod(0o777)     # the app container runs as uid 10001 and writes the sandbox's staging files here (a PermissionError makes run_code outcome-uncertain)
    digest = "sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e"
    (GEN / "task-sandbox.json").write_text(json.dumps({
        "image_digest": digest, "image": "python@" + digest, "staging_root": str(staging),
        "limits": {"cpus": 1.0, "memory_bytes": 256 * 1024 * 1024, "max_processes": 64, "wall_time_s": 60.0, "output_bytes": 65536},
        "scratch_quota_bytes": 10 * 1024 * 1024, "manifest_limit_bytes": 65536, "sandbox_python": "python",
        "max_active_runs": 8, "max_tenant_active_runs": 2, "max_queued_runs": 16}), encoding="utf-8")
    (GEN / "stack.mode.env").write_text(f"IMAGE=e2e-b-app:{sha}\nE2E_B_HOME={HOME}\nSANDBOX_STAGING={staging}\n")
    nginx = subprocess.run(["docker", "run", "--rm", f"e2e-b-app:{sha}", "python", "-c", "from agentogami.hosts.package import _nginx; print(_nginx())"],
                           capture_output=True, text=True, check=True).stdout
    (GEN / "nginx.conf").write_text(nginx, encoding="utf-8")
    # the judge pin a quality set carries: the digest of the deploy file's own provider and model record
    pin = subprocess.run(["docker", "run", "--rm", "-v", f"{client}:/client:ro", "--user", "10001", f"e2e-b-app:{sha}", "python", "-c",
        "import json,sys\nfrom pathlib import Path\nfrom agentogami.hosts.client import load_client\nfrom agentogami.hosts.quality_judge import judge_configuration_sha256\n"
        "c=load_client(Path('/client'),'dev')\nprovider,record=next(iter(c.deploy.providers.items()))\nmodel=next(iter(record.models))\n"
        "print(json.dumps({'judge':{'provider':provider,'model':model,'configuration_sha256':judge_configuration_sha256(c.deploy,provider,model)}}))"],
        capture_output=True, text=True, check=True).stdout.strip().splitlines()[-1]
    (GEN / "judge_pin.json").write_text(pin, encoding="utf-8")
    print(json.dumps({"image": f"e2e-b-app:{sha}", "tokens": "AGENTOGAMI_SECRET_TOKENS_{OWNER,SECOND,OPS} in generated/stack.env (mode 600)"}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

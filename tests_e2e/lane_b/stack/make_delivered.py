#!/usr/bin/env python3
"""Render the DELIVERED agents of the lane B stack from the ladder's exported projects ($E2E_B_HOME/delivered/<client>/).

    make_delivered.py            (after tests_e2e/test_lane_b_export_project.py has exported blue-door and blue-door-kb)

For each delivered agent (d1 = blue-door, the FAQ chatbot; d2 = blue-door-kb, the knowledge assistant) it writes, under
$E2E_B_HOME/stack/generated/<d>/: `project/` (the export, with the operator's part added: the provider pointed at the offline
gateway, an API token, the `public_widget` channel, a principal budget, and `deploy/dev.delivery.yaml` that switches on the docs,
the OpenAI-compatible endpoint and the chat widget) and `env` (test-only generated values). It also writes the model rules of
the two rungs (the ladder's own) for the gateway to answer the delivered agents with, and one nginx.conf per page.

What stays the operator's, as in `agentogami package`: nothing about the agent changes; only where it runs, the budget, the secrets
and the integration surfaces.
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
TREE = Path(subprocess.run(["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True).stdout.strip())
AGENTS = {"d1": "blue-door", "d2": "blue-door-kb"}
PORT = {"d1": {"ui": 28181, "app": 28111}, "d2": {"ui": 28182, "app": 28112}}
EMBED_HOST = {"d1": 28183, "d2": 28183}      # the third-party page that embeds the widget (an allowed origin)
OTHER_ORIGIN = 28184                         # a page whose origin is NOT allowed


def public_key(d: str) -> str:
    return f"e2eb-{d}-public-key-0123456789"


def main() -> int:
    sys.path.insert(0, str(TREE / "tests" / "ladder"))
    from rungs import RUNG1, RUNG2
    rules = {"d1": RUNG1.model_rules, "d2": RUNG2.model_rules}
    # one rules file for the gateway: the rules of both rungs are told apart by their own questions, the default is the cafe's refusal
    # two rules the ladder's rungs do not have: another workspace's guide (the isolation tests) and an empty search must END the run
    # with an answer, so a scripted agent never repeats one search until the no-progress guard asks for an approval
    extra = [{"if": {"tool_result_has": "brownies are nut free"}, "say": "Our brownies are nut free."},
             {"if": {"tool_result_has": "no relevant passages"}, "say": "I could not find that in what I was given."}]
    merged = {"rules": [*extra, *rules["d1"]["rules"], *rules["d2"]["rules"]], "default": "I can only help with this cafe."}
    (HOME / "stack" / "rules.json").write_text(json.dumps(merged), encoding="utf-8")
    nginx_template = (GEN / "nginx.conf").read_text(encoding="utf-8")
    (GEN / "delivered").mkdir(exist_ok=True)
    (HOME / "stack" / "postgres-init").mkdir(exist_ok=True)
    (HOME / "stack" / "postgres-init" / "init.sql").write_text("CREATE DATABASE d1;\nCREATE DATABASE d2;\n", encoding="utf-8")
    pg = (dict(l.split("=", 1) for l in (GEN / "stack.env").read_text().splitlines() if "=" in l and not l.startswith("#")))["POSTGRES_PASSWORD"]
    summary = {}
    for d, client in AGENTS.items():
        source = HOME / "delivered" / client
        if not source.is_dir():
            print(f"skip {d}: {source} is not exported yet")
            continue
        target = GEN / "delivered" / d
        project = target / "project"
        old_env = {}
        env_file = target / "env"
        if env_file.exists():
            old_env = dict(l.split("=", 1) for l in env_file.read_text().splitlines() if "=" in l and not l.startswith("#"))
        project.mkdir(parents=True, exist_ok=True)
        for child in project.iterdir():            # in place: the app container has this folder bind-mounted
            shutil.rmtree(child) if child.is_dir() else child.unlink()
        shutil.copytree(source, project, dirs_exist_ok=True)
        agent = yaml.safe_load((project / "agent.yaml").read_text(encoding="utf-8"))
        name = agent["name"]
        for envname in ("dev", "prod"):
            path = project / "deploy" / f"{envname}.yaml"
            if not path.is_file():
                continue
            deploy = yaml.safe_load(path.read_text(encoding="utf-8"))
            for pname, provider in deploy["providers"].items():
                provider["base_url"] = "http://gateway:9000/api/anthropic" if provider["wire"] == "anthropic" else "http://gateway:9000/api/openrouter/v1"
            deploy["budget"] = {"principal_day": {"amount": 5_000_000, "currency": "USD"}}
            deploy["channels"] = ["authenticated_api", "public_widget"]
            deploy["identity"] = {"tokens": [{"token": {"secret": "api_token"}, "account": name, "user": "api-user", "scopes": ["tools.read"], "roles": ["client"]}]}
            path.write_text(yaml.safe_dump(deploy, sort_keys=False, allow_unicode=True, width=10_000), encoding="utf-8")
            (project / "deploy" / f"{envname}.delivery.yaml").write_text(yaml.safe_dump({
                "docs": True, "openai": True,
                # d1 serves the functional journeys, so its per-address limits are lifted; d2 keeps the shipped defaults (10 sessions,
                # 20 messages, 30 completions, 30 ratings a minute) for the rate-limit step
                **({"limits": {"window_s": 60, "session": 500, "messages": 500, "completions": 500, "feedback": 500}} if d == "d1" else {}),
                "widget": {"public_key": public_key(d), "account": name, "scopes": ["text.read", "knowledge.read"], "roles": ["client"],
                           "allowed_origins": [f"http://127.0.0.1:{PORT[d]['ui']}", f"http://localhost:{PORT[d]['ui']}", f"http://127.0.0.1:{EMBED_HOST[d]}"],
                           "session_secret": {"secret": "widget_session"}, "identity_secret": {"secret": "widget_identity"},
                           "title": "Blue Door Cafe" if d == "d1" else "Blue Door Cafe guide", "language": "auto"}}, sort_keys=False, allow_unicode=True), encoding="utf-8")
        dsn = f"postgresql+psycopg://agentogami:{pg}@postgres-d:5432/{d}"
        values = {
            "AGENTOGAMI_DATABASE_URL": dsn, "AGENTOGAMI_SECRET_POSTGRES_DSN": dsn,
            "AGENTOGAMI_CLIENT_ID": name[:40], "AGENTOGAMI_CLIENT_ROOT": "/client", "AGENTOGAMI_ENV": "dev", "AGENTOGAMI_BIND": "0.0.0.0",
            "AGENTOGAMI_PORT": "8000", "AGENTOGAMI_TRUST_PROXY": "1",
            "AGENTOGAMI_SECRET_ANTHROPIC_API_KEY": "sk-e2e-b-offline-not-a-credential",
            "AGENTOGAMI_SECRET_OPENAI_API_KEY": "sk-e2e-b-offline-not-a-credential",
            "AGENTOGAMI_SECRET_OPENROUTER_API_KEY": "sk-e2e-b-offline-not-a-credential",
            "AGENTOGAMI_SECRET_API_TOKEN": old_env.get("AGENTOGAMI_SECRET_API_TOKEN") or f"akt-e2eb-{d}-api-" + secrets.token_hex(16),
            "AGENTOGAMI_SECRET_WIDGET_SESSION": old_env.get("AGENTOGAMI_SECRET_WIDGET_SESSION") or secrets.token_hex(32),
            "AGENTOGAMI_SECRET_WIDGET_IDENTITY": old_env.get("AGENTOGAMI_SECRET_WIDGET_IDENTITY") or secrets.token_hex(32),
        }
        env_file.write_text("# generated by make_delivered.py: test-only values, none is a real credential\n" + "".join(f"{k}={v}\n" for k, v in values.items()))
        env_file.chmod(0o600)
        (target / "nginx.conf").write_text(nginx_template.replace("http://app:8000", f"http://{d}-app:8000"), encoding="utf-8")
        summary[d] = {"client": client, "agent_name": name, "ui": f"http://127.0.0.1:{PORT[d]['ui']}/chat", "api": f"http://127.0.0.1:{PORT[d]['app']}",
                      "public_key": public_key(d), "embed_page_origin": f"http://127.0.0.1:{EMBED_HOST[d]}"}
    (GEN / "delivered" / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

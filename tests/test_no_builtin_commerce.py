"""The engine has no commerce code of its own: billing, credits for sale, referral programs and their payments are a host plugin's
(`hosts/services.py`, the `host:` entry points), reached only through the neutral seams (`hosts/billing_port.py`,
`hosts/team_join.py`, the usage and budget hooks). This test reads the source, so the line cannot move back by accident.

It fails on:
- an import of the billing library (`billingkit`) anywhere in the engine, the clients, Studio or the tests;
- the words of a referral program (affiliate, commission, payout) in the engine, the clients or Studio's source;
- paid plan keys used as plan names in the engine, the clients or Studio's source.

Allowed: the one history's migration 0047 and the `bk_*` table names it created (the erasure registry lists them), and the word
"stripe" (the secret detectors and redactors recognise such keys in order to hide them).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MIGRATION_0047 = REPO / "agentogami" / "kernel" / "state" / "migrations" / "versions" / "0047_billing.py"
PRODUCT = ("agentogami", "clients", "ui/src")
CODE_SUFFIXES = {".py", ".ts", ".tsx", ".js", ".mjs", ".json", ".yaml", ".yml", ".css", ".md"}
SKIP_PARTS = {"node_modules", ".venv", "dist", "__pycache__", ".pytest_cache"}

PROGRAM_WORDS = re.compile(r"affiliat|commission|payout", re.IGNORECASE)
TABLE_NAMES = re.compile(r"\bbk_\w+")
PAID_KEYS = "pro|max|ultra"
PLAN_KEY_SHAPES = (
    re.compile(rf"\bplans?\.({PAID_KEYS})\b", re.IGNORECASE),                                    # plans.pro, billing.plan.max
    re.compile(rf"plan\w*['\"]?\s*(?:===?|!==?|:|=)\s*['\"]({PAID_KEYS})['\"]", re.IGNORECASE),  # plan: 'pro', plan_key == "max"
    re.compile(r"['\"]ultra['\"]", re.IGNORECASE),
)


def _files(*roots: str, suffixes: set[str] = CODE_SUFFIXES) -> list[Path]:
    found = []
    for root in roots:
        base = REPO / root
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if path.is_file() and path.suffix in suffixes and not SKIP_PARTS.intersection(path.relative_to(REPO).parts) \
                    and path != MIGRATION_0047:
                found.append(path)
    return sorted(found)


def _imports_billing_library(source: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else \
            [node.module or ""] if isinstance(node, ast.ImportFrom) else []
        if any(name.split(".")[0] == "billingkit" for name in names):
            return True
    return False


def test_nothing_imports_the_billing_library() -> None:
    offenders = [str(path.relative_to(REPO)) for path in _files("agentogami", "clients", "tests", "tests_e2e", suffixes={".py"})
                 if _imports_billing_library(path.read_text(encoding="utf-8"))]
    offenders += [str(path.relative_to(REPO)) for path in _files("ui", suffixes={".ts", ".tsx", ".js", ".mjs"})
                  if re.search(r"""from\s+['"]billingkit|require\(['"]billingkit""", path.read_text(encoding="utf-8"))]
    assert offenders == []


def test_no_referral_program_words_in_the_engine_or_studio() -> None:
    offenders = []
    for path in _files(*PRODUCT):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if PROGRAM_WORDS.search(TABLE_NAMES.sub("", line)):
                offenders.append(f"{path.relative_to(REPO)}:{number}: {line.strip()[:100]}")
    assert offenders == []


def test_no_paid_plan_keys_in_the_engine_or_studio() -> None:
    offenders = []
    for path in _files(*PRODUCT):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if any(shape.search(line) for shape in PLAN_KEY_SHAPES):
                offenders.append(f"{path.relative_to(REPO)}:{number}: {line.strip()[:100]}")
    assert offenders == []


def test_attack_the_guard_catches_each_thing_it_names() -> None:
    """The patterns themselves: each forbidden shape is caught, and the allowed neighbours are not."""
    assert _imports_billing_library("import billingkit") and _imports_billing_library("from billingkit.db import metadata")
    assert _imports_billing_library("def f():\n    from billingkit import x\n")
    assert not _imports_billing_library("import stripe\nfrom agentogami.hosts import billing_port\n")
    for line in ("affiliateLink = 1", "/api/billing/affiliate", "commission_rate", "Payouts due", "adminAffiliates"):
        assert PROGRAM_WORDS.search(TABLE_NAMES.sub("", line)), line
    for line in ('"bk_affiliates", "bk_commissions", "bk_payouts"', "STRIPE_KEY_PATTERN = r'sk_live_'"):
        assert not PROGRAM_WORDS.search(TABLE_NAMES.sub("", line)), line
    for line in ("t('billing.plan.pro')", "plans.max.price", "if (plan === 'pro')", "{plan_key: \"max\"}", "tier = 'ultra'"):
        assert any(shape.search(line) for shape in PLAN_KEY_SHAPES), line
    for line in ("t('billing.plan.free')", "max_tokens = 3", "mode: 'max'", "profile = 'pro'", "plan: 'team'"):
        assert not any(shape.search(line) for shape in PLAN_KEY_SHAPES), line

"""Only the gateway imports the concrete model classes (work item 02.50; gateway-budget.md section 5 row
02.50; design section 4.5 L351, "only the gateway imports provider classes"; `.importlinter` block 5,
"Limit").

import-linter names an external package only by its top-level name, so it keeps `anthropic` and `openai`
inside the gateway (contracts 3 and `provider-clients-only-in-gateway`) but cannot name
`pydantic_ai.models.<x>`: runtime and compose import `pydantic_ai` itself. This AST check closes that
gap. Outside `agentogami/kernel/gateway/` and `agentogami/testing/` (the fakes and probes are models of their
own), no module of `agentogami/` imports:

- a submodule of `pydantic_ai.models` (`pydantic_ai.models.openai`, `.anthropic`, `.wrapper`, ...), in
  any statement form: `import pydantic_ai.models.x`, `from pydantic_ai.models.x import Y`, or
  `from pydantic_ai.models import x`;
- `pydantic_ai.models.infer_model`, which builds those classes from a provider string;
- `pydantic_ai.providers` or any of its submodules (the provider clients);
- `pydantic_ai.direct` (`model_request` and its siblings call a model with no agent) and
  `pydantic_ai.embeddings` (the embedder builds a provider client of its own), in the same forms.

Attribute access reaches the same classes without an import statement that names them, once the
package is imported (`import pydantic_ai.models`, then `pydantic_ai.models.openai.OpenAIChatModel(...)`;
`from pydantic_ai import models`, then `models.infer_model(...)`). The scan resolves a chain that
starts at a name an import binds to `pydantic_ai` or below, and flags the first link that is a model
submodule, `providers`, `direct` or `embeddings`; an attribute named `infer_model` is flagged on any
object. A model given as a string (`Agent('openai:gpt-x')`) builds a provider through the SDK without
naming a class here: that is 02.90's compose and `agentogami check`'s (G6), not this scan's.

`pydantic_ai.models` itself stays allowed (`Model`, `ModelRequestContext`, `ModelRequestParameters`):
dispatch imports `ModelRequestContext`. A dynamic import (`importlib.import_module`, `__import__`) whose
target is a literal string is checked the same way; one with a computed target cannot be read, and
`.importlinter` cannot see it either.

Ported from hermes-agent@0a374d167 scripts/ci/check_lazy_deps_imports.py:_import_sites, with changes: each site keeps its full module path and the names it imports, since the rule is about submodules, not roots.
"""

from __future__ import annotations

import ast
import pkgutil
from pathlib import Path

import pydantic_ai.models
import pytest

REPO = Path(__file__).resolve().parents[3]
PACKAGE = REPO / "agentogami"
# The places the concrete classes may be imported: the gateway, and the test kit's fakes and probes.
EXEMPT = ("agentogami/kernel/gateway/", "agentogami/testing/")
PYDANTIC_AI = "pydantic_ai"
MODELS = "pydantic_ai.models"
PROVIDERS = "pydantic_ai.providers"
# Packages that reach a provider whatever is taken from them: the provider clients, a direct model call
# with no agent, and the embedder, which builds a provider client of its own.
OFF_LIMITS = frozenset({PROVIDERS, "pydantic_ai.direct", "pydantic_ai.embeddings"})
MODEL_SUBMODULES = frozenset(module.name for module in pkgutil.iter_modules(pydantic_ai.models.__path__))
BUILDERS = frozenset({"infer_model"})  # a name in `pydantic_ai.models` that builds a concrete class
_DYNAMIC_IMPORTS = frozenset({"__import__", "import_module"})


def _forbidden(module: str) -> bool:
    """Whether importing the module `module` reaches a concrete model or provider class."""
    if any(module == package or module.startswith(package + ".") for package in OFF_LIMITS):
        return True
    return module.startswith(MODELS + ".")


def _forbidden_path(path: str | None) -> bool:
    """Whether the dotted path of an attribute chain is a concrete model submodule, the builder, or an
    off-limits package (or something inside one). `pydantic_ai.models` and `pydantic_ai.models.Model`
    are not."""
    if path is None:
        return False
    parts = path.split(".")
    if len(parts) >= 3 and parts[:2] == [PYDANTIC_AI, "models"]:
        return parts[2] in MODEL_SUBMODULES or parts[2] in BUILDERS
    return len(parts) >= 2 and parts[0] == PYDANTIC_AI and f"{PYDANTIC_AI}.{parts[1]}" in OFF_LIMITS


def _bound_names(tree: ast.AST) -> dict[str, str]:
    """The dotted path each name denotes, for the names an import binds to `pydantic_ai` or below:
    `import pydantic_ai.models` binds `pydantic_ai`; `from pydantic_ai import models as m` binds `m` to
    `pydantic_ai.models`. One table for the whole tree, ignoring scope: a name bound to something else
    elsewhere can only make the scan stricter."""
    bound: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == PYDANTIC_AI or alias.name.startswith(PYDANTIC_AI + "."):
                    if alias.asname:
                        bound[alias.asname] = alias.name
                    else:
                        bound[PYDANTIC_AI] = PYDANTIC_AI
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == PYDANTIC_AI or node.module.startswith(PYDANTIC_AI + "."):
                for alias in node.names:
                    bound[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return bound


def _path(node: ast.expr, bound: dict[str, str]) -> str | None:
    """The dotted path of a name or attribute chain that starts at a `pydantic_ai` name, else None."""
    if isinstance(node, ast.Name):
        return bound.get(node.id)
    if isinstance(node, ast.Attribute):
        base = _path(node.value, bound)
        return None if base is None else f"{base}.{node.attr}"
    return None


def model_class_imports(tree: ast.AST) -> list[tuple[int, str]]:
    """(line, what) for each import in `tree` that reaches a concrete model or provider class,
    wherever it sits: inside functions, classes, `try` blocks and `if TYPE_CHECKING:` too (`ast.walk`)."""
    found: list[tuple[int, str]] = []
    bound = _bound_names(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, f"import of '{a.name}'") for a in node.names if _forbidden(a.name)]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            module = node.module
            names = [alias.name for alias in node.names]
            if _forbidden(module):
                found.append((node.lineno, f"from-import of '{module}' ({', '.join(names)})"))
            elif module == MODELS:
                found += [
                    (node.lineno, f"from-import of '{MODELS}.{name}'")
                    for name in names
                    if name in MODEL_SUBMODULES or name in BUILDERS
                ]
            elif module == PYDANTIC_AI:
                found += [
                    (node.lineno, f"from-import of '{PYDANTIC_AI}.{name}'")
                    for name in names
                    if f"{PYDANTIC_AI}.{name}" in OFF_LIMITS
                ]
        elif isinstance(node, ast.Attribute):
            path = _path(node, bound)
            if node.attr in BUILDERS:
                found.append((node.lineno, f"use of '.{node.attr}'"))
            elif _forbidden_path(path) and not _forbidden_path(_path(node.value, bound)):
                found.append((node.lineno, f"use of '{path}'"))
        elif isinstance(node, ast.Call):
            target = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
            if target in _DYNAMIC_IMPORTS and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str) and _forbidden(first.value):
                    found.append((node.lineno, f"dynamic import of '{first.value}'"))
    return sorted(found)


def offenders(package: Path) -> list[str]:
    """`path:line: what` for each import of a concrete model or provider class outside the exempt
    folders of `package` (the `agentogami` folder of a tree)."""
    root = package.parent
    lines: list[str] = []
    for path in sorted(package.rglob("*.py")):
        relpath = path.relative_to(root).as_posix()
        if relpath.startswith(EXEMPT):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=relpath)
        lines += [f"{relpath}:{line}: {what}" for line, what in model_class_imports(tree)]
    return lines


def test_only_the_gateway_imports_concrete_model_classes() -> None:
    """The real tree keeps the rule, and the scan read something: the gateway does import them."""
    assert offenders(PACKAGE) == [], "only agentogami/kernel/gateway/ imports concrete model classes"
    gateway = [line for path in sorted((PACKAGE / "kernel" / "gateway").rglob("*.py"))
               for line in model_class_imports(ast.parse(path.read_text(encoding="utf-8")))]
    assert gateway, "the scan saw no concrete model import in the gateway: it read nothing"


PLANTED = [
    pytest.param("import pydantic_ai.models.openai\n", id="import-submodule"),
    pytest.param("import pydantic_ai.models.anthropic as m\n", id="import-submodule-aliased"),
    pytest.param("from pydantic_ai.models.openai import OpenAIChatModel\n", id="from-submodule"),
    pytest.param("from pydantic_ai.models import openai\n", id="from-package-the-submodule"),
    pytest.param("from pydantic_ai.models import Model, wrapper\n", id="from-package-a-submodule-among-names"),
    pytest.param("from pydantic_ai.models import infer_model\n", id="the-builder"),
    pytest.param("from pydantic_ai.providers.anthropic import AnthropicProvider\n", id="a-provider"),
    pytest.param("from pydantic_ai import providers\n", id="the-providers-package"),
    pytest.param("def f():\n    from pydantic_ai.models.test import TestModel\n", id="lazy-in-a-function"),
    pytest.param("import importlib\nimportlib.import_module('pydantic_ai.models.openai')\n", id="dynamic"),
    # The 02.50 review's forms: the direct and embeddings packages, and attribute access.
    pytest.param("import pydantic_ai.direct\n", id="import-direct"),
    pytest.param("from pydantic_ai.direct import model_request\n", id="from-direct"),
    pytest.param("from pydantic_ai import direct\n", id="the-direct-package"),
    pytest.param("import pydantic_ai.embeddings\n", id="import-embeddings"),
    pytest.param("from pydantic_ai.embeddings import Embedder\n", id="from-embeddings"),
    pytest.param("from pydantic_ai import embeddings\n", id="the-embeddings-package"),
    pytest.param("import importlib\nimportlib.import_module('pydantic_ai.direct')\n", id="dynamic-direct"),
    pytest.param(
        "import pydantic_ai.models\nmodel = pydantic_ai.models.openai.OpenAIChatModel('gpt-x')\n",
        id="attribute-submodule-after-import-models",
    ),
    pytest.param(
        "import pydantic_ai.models as m\nmodel = m.anthropic.AnthropicModel('claude-x')\n",
        id="attribute-submodule-through-an-alias",
    ),
    pytest.param(
        "from pydantic_ai import models\nmodel = models.wrapper.WrapperModel(inner)\n",
        id="attribute-submodule-after-from-models",
    ),
    pytest.param(
        "import pydantic_ai.models\nmodel = pydantic_ai.models.infer_model('openai:gpt-x')\n",
        id="attribute-infer-model-after-import-models",
    ),
    pytest.param("from pydantic_ai import models\nmodel = models.infer_model('test')\n", id="attribute-infer-model"),
    pytest.param("def f(sdk):\n    return sdk.infer_model('test')\n", id="infer-model-on-any-object"),
    pytest.param(
        "import pydantic_ai\nreply = pydantic_ai.direct.model_request(model, [])\n", id="attribute-direct-after-import"
    ),
    pytest.param("import pydantic_ai\nembedder = pydantic_ai.embeddings.Embedder('x')\n", id="attribute-embeddings"),
    pytest.param("import pydantic_ai\nprovider = pydantic_ai.providers.infer_provider('openai')\n", id="attribute-providers"),
]


@pytest.mark.parametrize("source", PLANTED)
def test_a_concrete_model_import_is_found(source: str) -> None:
    assert len(model_class_imports(ast.parse(source))) == 1


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("from pydantic_ai.models import ModelRequestContext\n", id="dispatch's-import"),
        pytest.param("from pydantic_ai.models import Model, ModelRequestParameters\n", id="the-base-types"),
        pytest.param("import pydantic_ai.models\n", id="the-package-itself"),
        pytest.param("from pydantic_ai import Agent, models\n", id="the-package-by-name"),
        pytest.param("importlib.import_module(name)\n", id="a-computed-target"),
        # Attribute access to what stays allowed.
        pytest.param("import pydantic_ai.models\nbase = pydantic_ai.models.Model\n", id="attribute-the-base-type"),
        pytest.param("from pydantic_ai import models\nparams = models.ModelRequestParameters()\n", id="attribute-a-base-type"),
        pytest.param("import pydantic_ai\nagent = pydantic_ai.Agent(model)\n", id="attribute-the-agent"),
        pytest.param("class Fake:\n    def infer(self):\n        return self.infer_models\n", id="a-similar-attribute"),
        # A model given as a string builds a provider through the SDK without naming a class: not this
        # scan's (02.90's compose refuses it, and `agentogami check`, G6).
        pytest.param("from pydantic_ai import Agent\nagent = Agent('openai:gpt-x')\n", id="agent-by-string-is-02.90s"),
    ],
)
def test_the_package_itself_stays_allowed(source: str) -> None:
    assert model_class_imports(ast.parse(source)) == []

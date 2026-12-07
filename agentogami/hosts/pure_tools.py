"""A pure custom tool's tests run on the designer's workbench with no client card, and its receipt binds its code.

The whole path, in one place (the security review reads this file first):

1. **What "pure" means** (`impurity`). A scaffold (the exact files `test_scaffold` captured: manifest.json, tool.py,
   test_tool.py) is pure when ALL of these hold, checked on the files themselves, never on what the model says:

   * its manifest declares nothing it may reach: `side_effects` false and `egress`, `secret_refs` and `dependencies` all empty
     (so no host, no key and no package beyond the standard library). its `reads` and `writes` are not read here: the
     designer fills them with descriptions as often as with folders, and no file is reachable anyway (`open` is a refused name
     below and every file module is outside `PURE_MODULES`);
   * tool.py and test_tool.py import only modules of `PURE_MODULES`, a closed list of standard-library modules that compute
     (numbers, dates, text, JSON and CSV parsing, collections), and of `io` only its in-memory `StringIO` and
     `BytesIO`; a test may import from the tool itself the functions and classes tool.py defines. Every other module is not
     pure, whatever it does: `os`, `sys`, the rest of `io`, `pathlib`, `socket`, `subprocess`, `time`, `random`, `zoneinfo` (it reads files), `logging` (it can open files),
     every network module and every third-party package; and four that compute but reach objects by name from a string,
     which the static check cannot see: `typing` (`get_type_hints` evaluates a string annotation), `operator`
     (`attrgetter`), `string` (`Formatter.get_field`), `dataclasses` and `functools` (`singledispatch(...).register`
     evaluates a string annotation); and every annotation is a plain type (names, subscripts, `X | None`), never a string or
     another expression. Top-level modules only: no submodule
     (`json.tool`, `collections.abc`) and no relative import;
   * a name bound to a module is used only as `module.attribute` (never passed, stored or returned, so no helper can reach
     past it), and neither that attribute nor a `from module import name` is a module (`json.codecs`, `fractions.sys`,
     `from re import sre_compile`), judged by name (`MODULE_NAMES`), so the answer is the same on every Python;
   * security reviews 1 and 2 (the object graph): no identifier or attribute that starts with `_` (`__builtins__`,
     `__globals__`, `__class__`, a `_helper`), no attribute with a frame, generator, coroutine, async generator, traceback or
     code-object prefix (`ag_`, `gi_`, `cr_`, `f_`, `tb_`, `co_`), the same for a `match` class pattern's keywords (each reads
     that attribute), and no `.format` or `.format_map`, which walk attributes and indexes inside a string the syntax tree
     never sees (an f-string is syntax, and checked);
   * neither file names a builtin that reaches outside its arguments (`REFUSED_NAMES`: `open`, `input`, `help` and the other
     interactive or dynamic-code builtins);
   * the tool's function says what it returns (`-> dict`, `-> list`, `-> str`, `-> int`, `-> float`, `-> bool`, or one of them
     subscripted; or 's `-> Reply`, finished text the agent places in its reply), so the build card can name its output beside the inputs its signature already types.

   The scaffold's own static check (`brain.ext.scaffold.static_check`, run by `scaffold_execution.capture` before this) still
   applies on top, and this check does not lean on it: each reviewed escape is refused here alone (`tests/hosts/
   test_pure_tools.py`). Imports, names and attributes are allow-listed or refused by their shape; the rest of the syntax is
   not, so this check decides only which path a test run takes and what the card may call pure. It is never the boundary: a
   tool's code, pure or not, runs only confined (its tests in the task sandbox with no network, its calls through
   `hosts/custom_tool_sandbox.py`, refused by name where no confined runner exists).

2. **Where it is enforced.** `hosts/task_execution.TaskExecutionAuthority.facts` captures the scaffold and, only on the
   workbench task (`capabilities/tasks/workbench.is_workbench`), calls `impurity`: a pure scaffold gets the workbench's own
   fixed scope (no network, no credentials, the deployment's image, the run's deadline, `requires_approval` False) and the
   digest-bound precondition `pure: true`; any other scaffold is refused there by name, with the recipe of the approved-task
   path, which is unchanged (a task whose execution scope the client approved, and a card for each run). The facts are
   computed again at admission and at publication (`check`), so a file changed in between refuses the run.

3. **The receipt binds the code.** When the engine counts the tests as passed (`scaffold_execution.tests_passed`: the trusted
   driver's nonce line), the engine registers the tool as its content-addressed module `agentogami_tool_<sha256 of its
   declaration>` (the declaration holds the code, its typed arguments and the hash of the exact tested files) and writes a
   `custom_tool` trial receipt on `build_checks.custom_tool_hash(module)` (`scaffold_execution.ScaffoldExecution._receipt`).
   `brain.build_agent` refuses a draft whose tool module has no passing receipt on that same hash (
   `build_checks.draft_checks`): a receipt for other code is another module, so it never satisfies the check.

4. **The build card approves the tool**. The card shows each custom tool's name, purpose, typed inputs and output and
   the sha256 of its exact code (`card_tool`); the client's approval binds the build manifest's digest, which holds the module
   name, so a changed tool is a new module, a new manifest and a new card (AGENTS.md invariant 3). A pure tool reads only, so it
   has no key and no write rule.

Benchmark: Hermes gates agent-written code with a pattern scan (hermes-agent@0a374d16 tools/skills_guard.py THREAT_PATTERNS)
and an isolated backend that runs without asking (tools/approval.py); Codex's workspace-write sandbox runs without a prompt
with the network off. Here the isolated backend is the workbench (unchanged), and the gate is an allow-list, which is stricter
than a pattern scan: nothing is ported.
"""
from __future__ import annotations

import ast
import json
import sys

# The standard-library modules a pure tool may import: they compute on values and open nothing. Closed list.
PURE_MODULES = frozenset({
    '__future__', 'base64', 'bisect', 'cmath', 'collections', 'csv', 'datetime', 'decimal', 'difflib', 'fractions',
    'hashlib', 'heapq', 'html', 'itertools', 'json', 'math', 'numbers', 're', 'statistics', 'textwrap',
    'unicodedata',
})
# Not `functools`: `singledispatch`, `singledispatchmethod` and `register` call `get_type_hints`, which
# evaluates a string annotation, so code written in a string ran (the reviewer forged the driver's pass that way). The rest of the
# list was read for the same pattern (eval, exec, get_type_hints, __annotations__, import_module, getattr by a computed name):
# only collections.namedtuple evaluates code, built from field names it checks are identifiers, and hashlib's getattr and globals()
# build its own constructors from fixed names.
# Builtins that reach outside the arguments (files, the terminal, the interpreter's help and site helpers) or run new code.
REFUSED_NAMES = frozenset({
    'open', 'input', 'help', 'license', 'credits', 'copyright', 'exit', 'quit', 'breakpoint', '__import__', 'exec', 'eval',
    'compile', 'globals', 'locals', 'vars', 'getattr', 'setattr', 'delattr', 'memoryview',
    # recheck (review 4, R1): `type(name, bases, {'__match' + '_args__': ...})` sets dunder names as dict keys, which
    # no name rule sees; its one-argument form returns `type` itself, so the name goes
    'type',
})
# recheck: the only classes a `match` class pattern may name. A class pattern reads attributes through the class's
# `__match_args__` and asks its instance check; only a builtin type fixes both in advance (it matches the subject itself).
PATTERN_TYPES = frozenset({'bool', 'bytes', 'complex', 'dict', 'float', 'frozenset', 'int', 'list', 'set', 'str', 'tuple'})
# `Reply` is a str the agent places in its reply with a marker (agentogami/custom_tools.py); live p14 run of 2026-11-26: without it
# here, load_agent refused the `-> Reply` the format line asks for and the designer fell back to `-> str`
RETURN_TYPES = frozenset({'dict', 'list', 'str', 'int', 'float', 'bool', 'Reply'})
# (the p14 and p13l live runs: `csv.DictReader(io.StringIO(text))`): a module a pure tool may import for some of its members
# only, which compute in memory and open nothing; any other member (`io.open`, `io.FileIO`, `io.open_code`, the file wrappers) is
# not pure.
MODULE_MEMBERS = {'io': frozenset({'StringIO', 'BytesIO'})}
# Not `reads` and `writes` (module docstring, point 1)
_EMPTY_FIELDS = ('egress', 'secret_refs', 'dependencies')
_FIELD_WORDS = {'egress': 'network hosts (egress)', 'secret_refs': 'keys (secret_refs)', 'dependencies': 'packages (dependencies)'}


# Names of modules, judged by name and never by importing them, so the answer is the same on every Python: the standard library's
# own list, plus the submodules of the listed modules that are not in it. An attribute of a listed module, or a name imported
# from it, with one of these names is a module, which a pure tool never holds.
MODULE_NAMES = frozenset(sys.stdlib_module_names) | {
    'abc', 'decoder', 'encoder', 'scanner', 'tool', 'entities', 'parser', 'sre_compile', 'sre_parse', 'sre_constants'}
# (live run lean-uc09-p14-a-r1: "imports datetime from datetime, which is not one of the modules a pure tool may use (...,
# datetime, ...)"): the members of a listed module that share a module's name but are a class or a function, judged by name too.
# tests/hosts/test_pure_tools.py checks this list against the real modules.
NOT_MODULES = frozenset({('datetime', 'datetime'), ('datetime', 'time'), ('bisect', 'bisect'), ('unicodedata', 'decimal')})
# Attribute prefixes of frames, generators, coroutines, async generators, tracebacks and code objects (review 1, finding 1b),
# and the two methods that walk attributes and indexes inside a string, where the syntax tree never sees them (finding 1c).
FRAME_PREFIXES = ('ag_', 'gi_', 'cr_', 'f_', 'tb_', 'co_')
STRING_WALKERS = frozenset({'format', 'format_map'})


def _identifiers(tree):
    """(node, name) for every name the code itself writes: variables, functions, classes, arguments, keywords, attributes and
    imported names."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            yield node, node.id
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node, node.name
        elif isinstance(node, ast.arg):
            yield node, node.arg
        elif isinstance(node, ast.keyword) and node.arg is not None:
            yield node, node.arg
        elif isinstance(node, ast.Attribute):
            yield node, node.attr
        elif isinstance(node, ast.alias):
            # The imported name and its alias both (`from collections import _sys as s` reads a private member)
            yield node, node.name
            if node.asname:
                yield node, node.asname
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                yield node, name
        elif isinstance(node, ast.ExceptHandler) and node.name:
            yield node, node.name
        elif isinstance(node, ast.MatchClass):
            # review 2: a class pattern's keywords are strings in the tree, and each reads that attribute of the subject
            for name in node.kwd_attrs:
                yield node, name
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            yield node, node.name
        elif isinstance(node, ast.MatchMapping) and node.rest:
            yield node, node.rest


def _reads_a_member(node, name) -> bool:
    """Whether `name` at `node` reads a member of an object or a module (an attribute, a class pattern's keyword, an imported
    name), rather than naming something the code itself defines."""
    return isinstance(node, (ast.Attribute, ast.MatchClass)) or (isinstance(node, ast.alias) and name == node.name)


def _syntax_rule(tree, label) -> str | None:
    """Review 1 (finding 1): no name that starts with `__` (`__builtins__`, `__globals__`, `__class__` and the rest) and no
    member read whose name starts with `_` (`re._compiler`, `from collections import _sys`), no attribute of a frame, generator,
    traceback or code object, and no string method that walks attributes. a name the code itself defines may start with
    one `_` (a private helper `_round`, a variable `_rows`): it names only what the tool wrote, and the namespaces a tool runs in
    hold no such name of the platform's (`custom_tools._DRIVER`, `scaffold_execution._CHILD`)."""
    for node, name in _identifiers(tree):
        member = _reads_a_member(node, name)
        if name.startswith('__') or (name.startswith('_') and member):
            what = 'reads the private member' if member and not name.startswith('__') else 'uses the name'
            return (f'{label} {what} {name}: a pure tool uses no name that starts with "__" and reads no member that starts '
                    'with "_" (its own helpers and variables may start with one "_")')
        if isinstance(node, (ast.Attribute, ast.MatchClass)) and name in STRING_WALKERS:
            return f'{label} uses .{name}, which can walk past its arguments; write an f-string instead'
        if isinstance(node, (ast.Attribute, ast.MatchClass)) and name.startswith(FRAME_PREFIXES):
            return f'{label} uses .{name}, which reaches past its arguments'
    return None


# What an annotation of a pure tool may be made of: names, attributes of names, subscripts, tuples of them and `X | None`.
_ANNOTATION_NODES = (ast.Name, ast.Attribute, ast.Subscript, ast.Tuple, ast.BinOp, ast.BitOr, ast.Load)


def _annotation_rule(tree, label) -> str | None:
    """An annotation can be evaluated later, by name from a string (`get_type_hints` and
    the helpers that call it), so in a pure tool it is a name, an attribute of one, a subscript of them or `X | None`, and never
    a string or any other expression."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = node.args
            annotations = [node.returns, *(arg.annotation for arg in (*arguments.posonlyargs, *arguments.args,
                           *arguments.kwonlyargs, arguments.vararg, arguments.kwarg) if arg is not None)]
        elif isinstance(node, ast.AnnAssign):
            annotations = [node.annotation]
        else:
            continue
        for annotation in annotations:
            if annotation is None:
                continue
            for part in ast.walk(annotation):
                plain = isinstance(part, _ANNOTATION_NODES) and not (isinstance(part, ast.BinOp)
                                                                     and not isinstance(part.op, ast.BitOr))
                if not (plain or (isinstance(part, ast.Constant) and (part.value is None or part.value is Ellipsis))):
                    return (f'{label} has an annotation that is not a plain type ({ast.unparse(annotation)[:60]}): write '
                            'types as names, such as int, list[str] or str | None, never in quotes')
    return None


def _class_rule(tree, label) -> str | None:
    """recheck (review 4, R1 and R2): every escape so far reached an attribute by a name made at run time. Besides the
    refused names, the routes left were a class's own machinery: a metaclass (its instance check), a class pattern on a class
    whose `__match_args__` the code sets, and PEP 695 type aliases and parameters, whose values are evaluated later."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and any(keyword.arg == 'metaclass' for keyword in node.keywords):
            return f'{label} gives a class a metaclass, which a pure tool does not use'
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and getattr(node, 'type_params', None):
            return f'{label} uses type parameters ({node.name}[...]); write plain annotations instead'
        if type(node).__name__ == 'TypeAlias':
            return f'{label} uses a type alias statement; write plain annotations instead'
        if isinstance(node, ast.MatchClass) and not (isinstance(node.cls, ast.Name) and node.cls.id in PATTERN_TYPES):
            return (f'{label} matches against the class {ast.unparse(node.cls)[:40]}: a pure tool matches only builtin types '
                    '(int, str, list, dict and the like), lists, dicts and values')
    return None


def _module_rule(tree, label, own_module=None, own_names=frozenset()) -> str | None:
    """Imports only top-level modules of PURE_MODULES (no submodule, no relative import), and of MODULE_MEMBERS only their
    listed members; a name bound to a module is used only as `module.attribute`, never passed, stored or returned (so no helper
    can reach past it); and neither such an attribute nor a name imported from a module is a module itself (`json.codecs`,
    `fractions.sys`, `from re import sre_compile`), judged by name (MODULE_NAMES), never by importing anything.

    The tests (`own_module`, the tool's name) may import from the tool itself the functions and classes its code defines
    (`own_names`): they run in the tool's module, so the import resolves to it; nothing else is importable that way."""
    bound = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if own_module is not None and alias.name == own_module:
                    return (f'{label}: `import {own_module}` takes the whole tool module; import its functions by name, '
                            f'`from {own_module} import {own_module}`')
                if (alias.name not in PURE_MODULES and alias.name not in MODULE_MEMBERS) or alias.name == '__future__':
                    return _not_pure(label, f'it imports {alias.name}')
                bound[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                return _not_pure(label, 'a relative import')
            if own_module is not None and node.module == own_module:
                for alias in node.names:
                    if alias.name not in own_names:
                        return (f'{label}: `from {own_module} import {alias.name}` takes what the tool does not define; a test '
                                'imports from its tool only the functions and classes tool.py defines ('
                                + (', '.join(sorted(own_names)) or 'none') + ')')
                continue
            if node.module in MODULE_MEMBERS:
                outside = [alias.name for alias in node.names if alias.name not in MODULE_MEMBERS[node.module]]
                if outside:
                    return _member_refused(label, node.module, outside[0])
                continue
            if node.module not in PURE_MODULES:
                return _not_pure(label, f'it imports {node.module}')
            for alias in node.names:
                if node.module != '__future__' and (alias.name == '*' or (alias.name in MODULE_NAMES
                                                                           and (node.module, alias.name) not in NOT_MODULES)):
                    return (f'{label}: `from {node.module} import {alias.name}` takes a module, which a pure tool may not '
                            'hold; import the functions and classes it needs by name instead')
    if not bound:
        return None
    bases = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in bound and id(node) not in bases:
            return f'{label} uses the module {node.id} as a value; call its functions directly ({node.id}.name(...))'
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in bound
                and bound[node.value.id] in MODULE_MEMBERS and node.attr not in MODULE_MEMBERS[bound[node.value.id]]):
            return _member_refused(label, bound[node.value.id], node.attr)
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in bound
                and node.attr in MODULE_NAMES and (bound[node.value.id], node.attr) not in NOT_MODULES):
            return f'{label} reaches {node.value.id}.{node.attr}, which is a module a pure tool may not use'
    return None


def _member_refused(label, module, member):
    return (f'{label} uses {module}.{member}: of {module} a pure tool uses only '
            + ' and '.join(sorted(MODULE_MEMBERS[module])) + ', which work in memory and open nothing')


def _not_pure(label, what):
    return (f'{label}: {what}, which is not one of the modules a pure tool may use ('
            + ', '.join(sorted(PURE_MODULES - {'__future__'}))
            + ''.join(f'; {module} for {" and ".join(sorted(members))} only' for module, members in MODULE_MEMBERS.items()) + ')')


def _own_names(tree) -> frozenset:
    """What a tool's tests may import from the tool: the functions and classes its code defines at the top, by a name
    that does not start with `_`."""
    return frozenset(node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                     and not node.name.startswith('_'))


def _returns(tree, name) -> str | None:
    function = next((node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and node.name == name), None)
    annotation = None if function is None else function.returns
    if isinstance(annotation, ast.Subscript):
        annotation = annotation.value
    return annotation.id if isinstance(annotation, ast.Name) and annotation.id in RETURN_TYPES else None


def impurity(manifest: dict, code: str, tests: str) -> str | None:
    """None when the scaffold is pure (module docstring, point 1); else the first reason, in plain words the model can act on."""
    if not isinstance(manifest, dict) or manifest.get('side_effects') is not False:
        return 'it declares that it changes things (side_effects true)'
    for field in _EMPTY_FIELDS:
        if manifest.get(field):
            return f'it declares {_FIELD_WORDS[field]}'
    own = frozenset()
    for label, text in (('tool.py', code), ('test_tool.py', tests)):
        try:
            tree = ast.parse(text)
            if label == 'tool.py':
                own = _own_names(tree)
            tests_of = manifest.get('name') if label == 'test_tool.py' and isinstance(manifest.get('name'), str) else None
            why = (_syntax_rule(tree, label) or _module_rule(tree, label, tests_of, own) or _annotation_rule(tree, label)
                   or _class_rule(tree, label))
        except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError):
            # Source too deep to read fails closed here, never by leaning on the static check
            return f'{label} does not parse'
        if why is not None:
            return why
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in REFUSED_NAMES:
                return f'{label} uses {node.id}, which reaches outside its arguments'
        if label == 'tool.py' and _returns(tree, manifest.get('name')) is None:
            return (f'its function {manifest.get("name")} does not say what it returns: annotate it with one of '
                    + ', '.join(f'-> {kind}' for kind in sorted(RETURN_TYPES)))
    return None


def snapshot_impurity(snapshot: dict) -> str | None:
    """`impurity` of a captured scaffold snapshot (`scaffold_execution.capture`: the exact bytes the sandbox will run)."""
    files = snapshot['files']
    try:
        manifest = json.loads(files['manifest.json']['content'])
    except (KeyError, TypeError, ValueError):
        return 'its manifest is not readable'
    return impurity(manifest, files['tool.py']['content'], files['test_tool.py']['content'])


def card_tool(declaration: dict) -> dict:
    """What the build card shows of one custom tool beside its name: its purpose, typed inputs and output, what it reads
    or writes and reaches, and the sha256 of its exact code. Display only: the approval binds the manifest digest."""
    import hashlib
    code = declaration.get('code') or ''
    try:
        returns = _returns(ast.parse(code), declaration.get('name'))
    except (SyntaxError, ValueError):
        returns = None
    return {'purpose': declaration.get('purpose') or None,
            'inputs': [{'name': param['name'], 'type': param['type'], 'required': param['required']}
                       for param in declaration.get('params') or ()],
            'returns': returns,
            'effect': declaration.get('effect'),
            'reaches': list(declaration.get('egress') or ()),
            'code_hash': 'sha256:' + hashlib.sha256(code.encode('utf-8')).hexdigest()}

"""04.88(5): read reserved packages as inert declarations at a trusted root.

No import lookup, module cache, submitted code evaluation or executable loader
participates. The declaration's canonical data supplies its content identity.
W7a: a connector recipe (`agentogami_conn_<sha256>`, agentogami/connector_recipes.py)
is read the same way as a kept query (`agentogami_kept_<sha256>`); W7b: so is a custom tool the engine
tested (`agentogami_tool_<sha256>`, agentogami/custom_tools.py), whose code the host runs in its own process.
"""
import os
from pathlib import Path
import re
import stat

from agentogami.connector_recipes import PREFIX as CONNECTOR_PREFIX, read_source as _connector_source
from agentogami.custom_tools import PREFIX as TOOL_PREFIX, read_source as _custom_tool_source
from agentogami.client_mcp import PREFIX as MCP_PREFIX, read_declaration as _mcp_declaration, read_source as _mcp_source
from agentogami.adapters.sql.kept import _source_read
from agentogami.kernel.compose.skill_pins import SkillPinRefused, _identity, _link, _source_directory

KEPT_PREFIX = 'agentogami_kept_'


class SourceRefused(ValueError):
    """A generated module's file is not a regular single-link file, or is a link."""


class SourceChanged(ValueError):
    """A generated module's file or folder changed while it was read."""


def _read_query(client_root, module):
    if not re.fullmatch(r'agentogami_kept_[0-9a-f]{64}', module):
        raise ValueError('fixed query requires its exact client source')
    return _source_read(module, _module_text(client_root, module))


def _read_connector(client_root, module):
    """W7a: the inert tools of a connector recipe's generated module."""
    if not re.fullmatch(r'agentogami_conn_[0-9a-f]{64}', module):
        raise ValueError('connector requires its exact client source')
    return _connector_source(module, _module_text(client_root, module))


def _read_custom_tool(client_root, module):
    """W7b: the inert tool of a custom tool's generated module."""
    if not re.fullmatch(r'agentogami_tool_[0-9a-f]{64}', module):
        raise ValueError('custom tool requires its exact client source')
    return _custom_tool_source(module, _module_text(client_root, module))


def _read_client_mcp(client_root, module):
    """Item C: the inert (tool-less) reading of an MCP server a client connected."""
    if not re.fullmatch(r'agentogami_mcp_[0-9a-f]{64}', module):
        raise ValueError('MCP server requires its exact client source')
    return _mcp_source(module, _module_text(client_root, module))


def client_mcp_servers(client_root, modules):
    """{server name: its declaration} of the client MCP server modules among `modules`, each read as data and checked against
    its own name. A module that does not read is left out (the module walk reports it); two modules for one server name are
    both left out, so a server is never ambiguous."""
    found, doubled = {}, set()
    for module in modules:
        if not module.startswith(MCP_PREFIX):
            continue
        try:
            if not re.fullmatch(r'agentogami_mcp_[0-9a-f]{64}', module):
                continue
            declaration = _mcp_declaration(module, _module_text(client_root, module))
        except (ValueError, OSError, TypeError, SyntaxError, RecursionError):
            continue
        if declaration['name'] in found:
            doubled.add(declaration['name'])
        found[declaration['name']] = declaration
    return {name: declaration for name, declaration in found.items() if name not in doubled}


def _module_text(client_root, module):
    if client_root is None:
        raise ValueError('a generated module requires its exact client source')
    directory = Path(client_root).absolute() / 'src' / module
    _source_directory(directory)
    path = directory / '__init__.py'
    # Reuse SkillPackageStore._skill_manifest_bytes' bounded opened identity
    # checks here, below hosts, so the kernel never imports a host or executes
    # the source a host previously checked. Keep the directory identity too.
    parent = _identity(directory.lstat())
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or _link(before)
            or before.st_size > 8 * 1024 * 1024):
        raise SourceRefused('fixed query source refused')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0)
                 | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as stream:
        if (_identity(os.fstat(stream.fileno())) != _identity(before)
                or _identity(path.lstat()) != _identity(before) or path.resolve(strict=True) != path
                or _identity(directory.lstat()) != parent):
            raise SourceChanged('fixed query source changed')
        raw = stream.read(8 * 1024 * 1024 + 1)
        if (len(raw) != before.st_size or len(raw) > 8 * 1024 * 1024
                or _identity(os.fstat(stream.fileno())) != _identity(before)
                or _identity(path.lstat()) != _identity(before)):
            raise SourceChanged('fixed query source changed')
    _source_directory(directory)
    if _identity(directory.lstat()) != parent:
        raise SourceChanged('fixed query source changed')
    return raw.decode('utf-8')


def module_text(client_root, module):
    """The public spelling of `_module_text` (the exact source of a generated module under a client root, read with its
    identity checks), for a host in another component (tests/test_private_imports.py). Resolved at each call, so a test that
    replaces `_module_text` still takes effect."""
    return _module_text(client_root, module)


def check_module_sources(client_root, modules):
    """Check reserved declarations using the same inert reader as composition.

    Parse only the one string literal of our fixed factory invocation. Source
    is never evaluated, and its canonical declaration hash must name the file.
    """
    try:
        return module_source_problem(client_root, modules) is None
    except TypeError:   # `modules` is not a sequence of names
        return False


def _reader(module):
    for prefix, read in ((KEPT_PREFIX, _read_query), (CONNECTOR_PREFIX, _read_connector),
                         (TOOL_PREFIX, _read_custom_tool), (MCP_PREFIX, _read_client_mcp)):
        if module.startswith(prefix):
            return read
    return None


def module_source_problem(client_root, modules):
    """(module, reason) of the first generated module among `modules` that does not check, or None when all do.

    The reason is one fixed phrase for the operator's log, never a path, source text or exception text. The refusal
    the person sees stays the fixed one; this only says which module and which check.
    """
    for module in modules:
        read = _reader(module)
        if read is None:
            continue
        if client_root is None:
            return module, 'the deployment has no client folder'
        try:
            read(client_root, module)
        except FileNotFoundError:
            return module, 'source missing from the client folder'
        except (SourceRefused, SkillPinRefused):
            return module, 'source is not a regular single-link file, or is a link'
        except SourceChanged:
            return module, 'source changed during the read'
        except OSError as error:
            return module, f'source could not be read ({type(error).__name__})'
        except (ValueError, TypeError, SyntaxError, RecursionError):
            return module, 'declaration does not match its name'
    return None

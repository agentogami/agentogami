"""S1 / the code sandbox's tools, with Hermes's names, arguments and descriptions where they fit.

Seven tools on the conversation's folder in the agent's sidecar (agentogami/adapters/code_sandbox/server.py):
- `terminal`, `execute_code`, `write_file`, `patch`: EXECUTE. Their bodies never run (I14, design §5 L497): dispatch
  hands the admitted action to the host's trusted execution binding (hosts/code_sandbox.py), which sends it to the
  sidecar. Each resource key is the conversation (`sandbox:conversation:<key>`), so two conversations never wait on
  each other and an unclear outcome blocks only its own conversation (admission's live-resource rule).
- `read_file`, `search_files`, `offer_file`: READ. Their bodies ask the host port, which reads the same folder.
  `offer_file` (S2) offers a file the agent made to the person as a download link (the files routes, hosts/sandbox_files.py).

No call asks for approval: the sidecar has no network, no credential and nothing of the client's systems,
so a call can change nothing outside it (Hermes `approval.py:_should_skip_container_guards`). Every result
is untrusted data. Only an internal agent may have them, never beside `exec` (kernel/compose/validation.py).

Ported from hermes-agent@89a6e05d tools/terminal_tool.py:TERMINAL_SCHEMA, tools/file_tools.py:READ_FILE_SCHEMA,
WRITE_FILE_SCHEMA, PATCH_SCHEMA, SEARCH_FILES_SCHEMA and tools/code_execution_tool.py:build_execute_code_schema, with
changes: no background, pty, notify or workdir (every process ends with its call); patch is exact replace only (no
fuzzy strategies, no V4A); search has no output modes or context lines; read_file reads text only (no document
extraction); execute_code starts a fresh interpreter per call (no persistent kernel) and reaches the agent's read
tools through `sandbox_tools.call`.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agentogami.contracts import ApprovalNever, EffectClass, GuardViolation, ToolBinding, ToolSpec

__all__ = ['EXECUTE_TOOLS', 'READ_TOOLS', 'make_tools']

EXECUTE_TOOLS = ('terminal', 'execute_code', 'write_file', 'patch')
READ_TOOLS = ('read_file', 'search_files', 'offer_file')
# NET-NEW: a tool's dispatch bound is the server's own limit plus this, the time to reach the sidecar, end every
# process and answer; the host gives the server a limit this much shorter than what dispatch admits.
GRACE_S = 30.0
# The server's limits (agentogami/adapters/code_sandbox/server.py, OBSERVED from Hermes there); repeated here because the
# capability does not import the sidecar's file.
TERMINAL_TIMEOUT_S, TERMINAL_MAX_TIMEOUT_S, CODE_TIMEOUT_S = 180, 600, 300
# NET-NEW: a file tool or a search ends well within this (the server's search stops at 25 s).
FILE_TOOL_S = 30.0


class _Input(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)


# Ported from hermes-agent@89a6e05d tools/terminal_tool.py:TERMINAL_SCHEMA, tools/file_tools.py:READ_FILE_SCHEMA,
# WRITE_FILE_SCHEMA, PATCH_SCHEMA, SEARCH_FILES_SCHEMA, tools/code_execution_tool.py:build_execute_code_schema (with
# changes: see the module docstring)
class Terminal(_Input):
    command: str = Field(min_length=1, description='The shell command to execute')
    timeout: int | None = Field(default=None, ge=1, le=TERMINAL_MAX_TIMEOUT_S, description=(
        f'Max seconds (default {TERMINAL_TIMEOUT_S}, max {TERMINAL_MAX_TIMEOUT_S}). Finishing early returns at once, '
        'so set it generously.'))


class OfferFile(_Input):
    path: str = Field(min_length=1, description='The file in the sandbox folder to hand to the person, e.g. outputs/report.csv')


class ExecuteCode(_Input):
    code: str = Field(min_length=1, description=(
        "Python code to execute. Call tools with `from sandbox_tools import call` and `call('tool_name', arg=value)`, "
        'and print your final result to stdout.'))


class ReadFile(_Input):
    path: str = Field(min_length=1, description='Path to the file to read, relative to the sandbox folder')
    offset: int = Field(default=1, ge=1, description='Line number to start reading from (1-indexed, default: 1)')
    limit: int = Field(default=2000, ge=1, le=2000, description=(
        'Maximum number of lines to read (default: 2000, max: 2000). Reads are additionally capped at a ~100K-character '
        'budget with a next_offset continuation.'))


class WriteFile(_Input):
    path: str = Field(min_length=1, description=(
        "Path to the file to write (will be created if it doesn't exist, overwritten if it does)"))
    content: str = Field(description='Complete content to write to the file')


class Patch(_Input):
    path: str = Field(min_length=1, description='File path to edit.')
    old_string: str = Field(min_length=1, description=(
        'Exact text to find and replace. Must be unique in the file unless replace_all=true. Include surrounding '
        'context lines to ensure uniqueness.'))
    new_string: str = Field(description=(
        "Changed replacement text; it must differ from old_string. Pass empty string '' to delete the matched text."))
    replace_all: bool = Field(default=False, description=(
        'Replace all occurrences instead of requiring a unique match (default: false)'))


class SearchFiles(_Input):
    pattern: str = Field(min_length=1, description=(
        "Regex pattern for content search, or glob pattern (e.g., '*.py') for file search"))
    target: Literal['content', 'files'] = Field(default='content', description=(
        "'content' searches inside file contents, 'files' searches for files by name"))
    path: str = Field(default='.', description='Directory or file to search in (default: the sandbox folder)')
    file_glob: str | None = Field(default=None, description=(
        "Filter files by pattern in content search (e.g., '*.py' to only search Python files)"))
    limit: int = Field(default=50, ge=1, le=1000, description='Maximum number of results to return (default: 50)')
    offset: int = Field(default=0, ge=0, description='Skip first N results for pagination (default: 0)')


async def terminal(action, context):
    """Run a shell command (bash) in this conversation's private code sandbox: Linux with Python 3.11, numpy and pandas;
    no network and no keys. The folder and its files persist between calls in this conversation: create files once,
    not before every command. Use read_file, search_files, patch and write_file instead of cat/head/tail,
    grep/find/ls, sed/awk and echo/heredoc. Output over 50 KB shows its head and tail. Every process the command starts
    ends when the call returns: nothing keeps running in the background."""
    raise RuntimeError('terminal runs only through the trusted execution binding')


async def execute_code(action, context):
    """Run Python in the code sandbox that calls this agent's tools programmatically. Use when you need 3+ tool calls
    with logic between them: filtering or reducing large outputs before they enter context, branching, or loops. Use
    normal tool calls for single calls and for results you must reason over in full.

    Call a tool with `from sandbox_tools import call` and `call('tool_name', arg=value)`; a refused or failed call
    raises `sandbox_tools.ToolError`. Only this agent's read tools are reachable; anything that changes something
    outside the sandbox is refused. Limits: 5-minute timeout, max 50 tool calls per call. Stdout over 50 KB shows
    head/tail. Each call starts a fresh interpreter in this conversation's folder: files persist, variables do not."""
    raise RuntimeError('execute_code runs only through the trusted execution binding')


async def write_file(action, context):
    """Write content to a file in the sandbox folder, completely replacing existing content. Use this instead of
    echo/cat heredoc in terminal. Creates parent directories automatically. OVERWRITES the entire file: use 'patch'
    for targeted edits."""
    raise RuntimeError('write_file runs only through the trusted execution binding')


async def patch(action, context):
    """Targeted find-and-replace edits in a file in the sandbox folder. Use this instead of sed/awk in terminal. Finds a
    unique string and replaces it (or every occurrence with replace_all). Returns a unified diff."""
    raise RuntimeError('patch runs only through the trusted execution binding')


def make_tools(port):
    """The six tools. `port` is the host's (hosts/code_sandbox.CodeSandboxPort): the conversation's resource key and
    the two reads. Without one (a check, a test), the reads refuse and the EXECUTE tools stay declarations."""

    def resource(args, context):
        if port is None:
            raise GuardViolation('the code sandbox requires its trusted host binding')
        return port.resource()

    async def read_file(action, context):
        """Read a text file from the sandbox folder with line numbers and pagination. Use this instead of
        cat/head/tail in terminal. Output format: 'LINE_NUM|CONTENT'. Use offset and limit for large files; a read
        over ~100K characters stops at a line and returns next_offset: continue with offset to read the rest. The
        agent's skills are readable under /skills. Cannot read binary files."""
        if port is None:
            raise GuardViolation('the code sandbox requires its trusted host binding')
        return await port.read('read_file', action.prepared.args)

    async def search_files(action, context):
        """Search file contents or find files by name in the sandbox folder. Use this instead of grep/find/ls in
        terminal. Content search (target='content'): a regular expression; results are 'path:line:text'. File search
        (target='files'): a glob pattern such as '*.py' over file names. Page with limit and offset."""
        if port is None:
            raise GuardViolation('the code sandbox requires its trusted host binding')
        return await port.read('search_files', action.prepared.args)

    async def offer_file(action, context):
        """Offer a file you made in the sandbox folder to the person as a download. Returns a link the chat shows; only the
        person in this conversation can open it. Use it for the finished result (a report, a converted file, a chart),
        not for scratch files. The file must exist, be a regular file and be at most 8 MiB. The conversation's own files
        (attachments, pasted files and the person's messages) are in uploads/."""
        if port is None:
            raise GuardViolation('the code sandbox requires its trusted host binding')
        return await port.offer(action.prepared.args['path'])

    bound = {'terminal': (Terminal, terminal, TERMINAL_MAX_TIMEOUT_S + GRACE_S),
             'execute_code': (ExecuteCode, execute_code, CODE_TIMEOUT_S + GRACE_S),
             'write_file': (WriteFile, write_file, FILE_TOOL_S + GRACE_S),
             'patch': (Patch, patch, FILE_TOOL_S + GRACE_S),
             'read_file': (ReadFile, read_file, FILE_TOOL_S + GRACE_S),
             'search_files': (SearchFiles, search_files, FILE_TOOL_S + GRACE_S),
             'offer_file': (OfferFile, offer_file, FILE_TOOL_S + GRACE_S)}
    tools = []
    for name, (model, body, bound_s) in bound.items():
        executes = name in EXECUTE_TOOLS
        spec = ToolSpec(name=name, version='1', input_model=model,
                        effect=EffectClass.EXECUTE if executes else EffectClass.READ,
                        scopes=frozenset({'tools.execute'}), approval=ApprovalNever(),
                        resolve_resource=resource if executes else None,
                        timeout_s=float(bound_s), untrusted=True)
        tools.append(ToolBinding(spec=spec, fn=body))
    return tuple(tools)

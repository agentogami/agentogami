"""The files of a conversation, put into its code sandbox's `uploads/` before the run's first sandbox call.

An agent that must analyse a file of the conversation (a table the person attached or pasted) used to have only one way to hand it
to the sandbox: write every row into its tool call. That is slow and costly (one reply: 52 s and 2,132 output tokens, against
3.5 s and 23 tokens for the same step with the file passed by reference). Now the host puts the conversation's files in the
folder of THIS conversation, so the code reads them by path, and the agent's guidance says where they are
(capabilities/guidance.py).

What is put there is what dispatch's resolver of the conversation's files knows (`ConversationFiles.all_files`, the set a designed
tool's `File` argument names), under the name the model sees:

| Source | Staged as |
|---|---|
| an upload of the conversation | `uploads/<its name>`; a PDF or Word file as its converted text, `uploads/<its name>.txt`, so the name of the original stays free for the bytes a person may upload there |
| a pasted `[File: name]` block | `uploads/<name>` |
| the person's own messages | `uploads/message.txt` (the latest, or the table it holds among words), `uploads/message-1.txt` the one before, ... |

It happens inside an admitted sandbox call (hosts/code_sandbox.py), under that call's run authority: the files come from dispatch's
resolver under this run's person, client, tenant and session, and they go to the folder whose key is this run's own
(`conversation_key`), through the sidecar's own `put`, the one the files routes use (hosts/sandbox_files.py). Another
conversation's file is never in the list, so it is never in the folder. The first call of a run stages; the next calls of the run
find them there (a call at the same moment waits for the one staging); the next run stages its own set again, so a corrected
export replaces the old one. A file name is one plain name inside `uploads/`: a folder part, a leading dot and control characters
are dropped, never followed. Staging is best effort: when it fails, the call it came with goes on and reports what is wrong by
itself, and the run's next call tries again.
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections import OrderedDict
from pathlib import PurePath

from agentogami.adapters.code_sandbox import client as wire_client
from agentogami.adapters.code_sandbox.server import TRANSFER_MAX_BYTES
from agentogami.capabilities.code_sandbox.tools import FILE_TOOL_S
from agentogami.hosts.sandbox_files import FilesRefused, safe_name, send_file

__all__ = ['STAGED_BYTES', 'STAGED_FILES', 'Staged', 'plan', 'staged_name']

# NET-NEW (docs/REFERENCE-PARAMETERS.md): the files one run's sandbox is given, = the 20 names a refused file reference lists.
STAGED_FILES = 20
# The text of all of them together: one upload's own limit (the sidecar's `put`, TRANSFER_MAX_BYTES), also each file's.
STAGED_BYTES = TRANSFER_MAX_BYTES
# NET-NEW: the runs whose staging this process remembers (a run that is forgotten stages once more, which does no harm).
REMEMBERED_RUNS = 512
NAME_CHARS = 120
FALLBACK_NAME = 'file.txt'
# What an upload's converted text is, the file itself: its name stays. Any other format (PDF, Word) is staged as `<name>.txt`.
_AS_IS = frozenset({'txt', 'md', 'csv', 'json'})
_CONTROL = re.compile(r'[\x00-\x1f\x7f]')
_log = logging.getLogger(__name__)


def staged_name(name: str, source: str) -> str:
    """The one plain file name inside `uploads/` that a file called `name` (of `source`: 'attachment', 'pasted' or 'message') is
    staged under. Only its last segment counts (`../x`, `/etc/x` and `a\\x` are `x`); control characters and leading dots go, and
    a name with nothing left is `file.txt`."""
    if source == 'message':
        name += '.txt'
    plain = _CONTROL.sub('', str(name).replace('\\', '/').rsplit('/', 1)[-1]).strip().lstrip('.').strip()
    if source == 'attachment' and plain and PurePath(plain).suffix.lower().lstrip('.') not in _AS_IS:
        plain += '.txt'
    if len(plain) > NAME_CHARS:   # shortened in its stem, the suffix kept
        stem, dot, suffix = plain.rpartition('.')
        plain = (stem[:NAME_CHARS - len(suffix) - 1] + '.' + suffix) if dot and stem and 0 < len(suffix) <= 10 else plain[:NAME_CHARS]
        plain = plain.strip()
    try:
        return safe_name(plain)
    except FilesRefused:
        return FALLBACK_NAME


def plan(files) -> list[tuple[str, bytes]]:
    """(staged name, bytes) of each file, in the order given (newest first within each kind): when two files come to one name,
    the earlier one wins, as the newest of a name wins when a tool names it."""
    chosen: dict[str, bytes] = {}
    for item in files:
        chosen.setdefault(staged_name(item.name, item.source), item.text.encode('utf-8'))
    return list(chosen.items())


async def _stage(files, deps, connector, key: str) -> None:
    async def send(args):
        await wire_client.request(connector, 'put', key, args, timeout=FILE_TOOL_S)
    for name, data in plan(await files.all_files(deps, max_files=STAGED_FILES, max_bytes=STAGED_BYTES)):
        await send_file(send, name, data)


class Staged:
    """Which runs have had their files put into the sandbox, so a run stages once however many calls it makes."""

    def __init__(self, remembered: int = REMEMBERED_RUNS):
        self._runs: OrderedDict[str, list] = OrderedDict()   # run id -> [lock, done]
        self._remembered = remembered

    async def __call__(self, files, deps, connector, key: str) -> None:
        """Put the run's conversation's files in the folder `key`, unless this run has done so. Never raises (the module docstring)."""
        run = deps.identity.run_id
        entry = self._runs.get(run)
        if entry is None:
            entry = self._runs[run] = [asyncio.Lock(), False]
            while len(self._runs) > self._remembered:
                self._runs.popitem(last=False)
        async with entry[0]:
            if entry[1]:
                return
            try:
                await _stage(files, deps, connector, key)
            except Exception as error:   # noqa: BLE001 - the call goes on and says what is wrong itself; the next call tries again
                _log.warning('the conversation files were not staged in the code sandbox: %s', type(error).__name__)
            else:
                entry[1] = True

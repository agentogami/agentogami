"""Why a served agent would not start, in one line the client reads and the brain can act on.

The served host prints one line for what stops it (`hosts/refusals.py`, prefixed `agentogami: cannot start: `); for a refused spec it
names only the spec paths (`the spec is refused at <paths>: run agentogami check for the reasons`), never a value. Go live showed
"dependency failed to start: ... is unhealthy" instead, and the line was lost with the container.

Two writers say the same thing in the same words, so there is one reader:

* Go live's precheck (`golive.GoLive._ensure`, after the export and before anything is sealed or deployed): the export's own
  `agentogami check` refused the spec the served host would refuse (`packaged_refusal`);
* the deployer (`golive_deployer`), when `compose up` fails: the app container's own refusal line (`served_refusal`), read from
  the end of its log before the failed version is taken down.

Both give a sentence holding `REFUSED_AT` and the paths; `refusal_of` reads (code, paths) back from a Go live reason, so Studio shows
the sentence, and the brain's Next move, the status line and the attempts log get the stable code `SPEC_REFUSED` and the paths.
A path is matched by a strict pattern (letters, digits, `_ . -`), so no value can pass through it; no other line of the container is ever
kept, but for the name of the error the app ended with, in the deployer's own log (`ended_with`).
"""
from __future__ import annotations

import re

from agentogami.kernel.events.redact import redact_text

SPEC_REFUSED = 'spec_refused'                 # the stable code
REFUSED_AT = 'its spec is refused at '
FIX = 'The Brain can fix this and build again.'
# What a client reads when a version did not go live, in plain words: what Docker, the load or the provider said goes to the deployer's
# log only. Studio translates each one as a whole (ui/src/components/hostPhrases.ts), so a sentence is never put together from parts.
NOT_STARTED = 'This version did not start.'
PAGE_NOT_STARTED = 'The chat page did not start with this version.'
NOT_STOPPED = 'The agent could not be stopped.'
KNOWLEDGE_NOT_LOADED = "The documents could not be read into the agent's knowledge."
KNOWLEDGE_LATER = 'Your documents could not be loaded right now. Try again later.'
KNOWLEDGE_LIMIT = "Loading your documents would go over this agent's spending limit. Ask the Brain to raise the limit, then try again."
# A document the agent carries whole (`hosts/golive_documents.py`). The page names the document beside each one.
DOCUMENT_CHANGED = 'A document that is always in front of the agent was replaced. Start again to use the new file.'
DOCUMENT_TOO_LONG = ('A document that is always in front of the agent is now too long for that. Make it shorter, or ask the Brain to build '
                     'the agent again so that it searches the document.')
DOCUMENT_NOT_USABLE = 'The agent could not take the new text of a document that is always in front of it.'
LOG_LINES = 200                               # NET-NEW: the app log lines read after a failed start (the refusal is the last)
_PATH = r'[A-Za-z0-9_][A-Za-z0-9_.\-]{0,127}'
_PATHS = re.compile(rf'{_PATH}(?:, {_PATH}){{0,7}}')
_SERVED = re.compile(rf'agentogami: cannot start: the spec is refused at ({_PATHS.pattern}): run agentogami check for the reasons')
_USERINFO = re.compile(r'(://)[^/\s"\']+@')
_READ = re.compile(rf'{re.escape(REFUSED_AT)}({_PATHS.pattern})(?= \(|\.(?: |$))')


# The last line of a Python traceback: an exception's name, dotted or not, then `: ` and its message, or nothing. Compose puts the
# service's name and a bar before each line.
_ENDED = re.compile(r'(?:[\w.-]+\s*\|\s)?(?:[A-Za-z_]\w*\.)*([A-Z]\w{0,99}(?:Error|Exception))(?::\s(.*))?')
_NO_MODULE = re.compile(r"No module named '[A-Za-z_][\w.]{0,99}'")


def ended_with(log_text: str) -> str | None:
    """The error a served app that did not start ended with, for the deployer's log: the exception's name from the last such line,
    or None. Its message stays out, because it can hold a value (a header or an address an HTTP or database client refuses is quoted
    in full), but for a missing module's, which is a module's name and nothing else."""
    found = None
    for line in (log_text or '').splitlines()[-LOG_LINES:]:
        match = _ENDED.fullmatch(line.strip())
        if match is not None:
            name, message = match.groups()
            found = f'{name}: {message}' if message is not None and _NO_MODULE.fullmatch(message.strip()) else name
    return None if found is None else found.strip()


def _sentence(paths: str, why: str | None = None) -> str:
    return f'the agent would not start: {REFUSED_AT}{paths}' + (f' ({why})' if why else '') + '. ' + FIX


def served_refusal(log_text: str) -> str | None:
    """The reason of a served app's refused start, from its log's last refusal line, or None when it printed none."""
    found = None
    for line in (log_text or '').splitlines()[-LOG_LINES:]:
        match = _SERVED.search(line)
        if match is not None:
            found = match.group(1)
    return None if found is None else _sentence(found)


def precheck_refusal(refusals) -> str:
    """The reason of an export whose own check refuses its spec: the paths, and the first refusal's message (validate's, which
    names a rule and never a value). `refusals`: the report's records, as dicts {rule, where, message, hint}."""
    places = [item.get('where') for item in refusals if isinstance(item, dict)]
    paths = ', '.join(dict.fromkeys(where for where in places if isinstance(where, str) and _PATHS.fullmatch(where)))[:400] or 'spec'
    first = next((item for item in refusals if isinstance(item, dict)), None)
    return _sentence(paths, None if first is None else ' '.join(str(first.get('message') or '').split())[:300] or None)


def packaged_refusal(data: bytes) -> str | None:
    """Go live's precheck: the reason the served host would refuse this package, from the export's own `agentogami check`
    (`export-report.json` `check.validation`: the same `validate` with the catalog the served host starts on), or None when that
    check refused nothing. A package without the report is not this check's to judge (the deployer refuses it by name)."""
    import io
    import json
    import zipfile
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            report = json.loads(archive.read('export-report.json'))
        refusals = ((report.get('check') or {}).get('validation') or {}).get('refusals') or []
    except (KeyError, ValueError, TypeError, AttributeError, zipfile.BadZipFile):
        return None
    return precheck_refusal(refusals) if isinstance(refusals, list) and refusals else None


def for_model(reason: str) -> str:
    """A recorded Go live reason as one line a model may read. The card shows the person the reason as recorded (it can quote
    Docker's or an export's line), so here anything secret-shaped, and the user and password of an address, are hidden."""
    return ' '.join(_USERINFO.sub(r'\1[REDACTED]@', redact_text(reason)).split())


def refusal_of(reason: str | None) -> tuple[str, str] | None:
    """(SPEC_REFUSED, the paths) of a Go live reason that says the spec was refused, else None."""
    match = _READ.search(reason or '')
    return None if match is None else (SPEC_REFUSED, match.group(1))

"""04.45 / brain-growth4.1; L9: task workspace over scoped ports.

Logical paths never become host blob names. Bytes precede one atomic current
manifest/history commit; a failed metadata write leaves a collectable orphan.
No SQL, raw identity, kernel artifact writes, or deployment service discovery.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from agentogami.contracts import (
    ApprovalNever, ArtifactMissing, ArtifactStore, BlobRef, CapabilityStore, EffectClass, GuardViolation,
    Scope, ToolBinding, ToolOutcome, ToolSpec,
    _JWT_RE, _PRIVATE_KEY_RE, _SECRET_PREFIX_RE, _holds_credential, _should_redact_assignment,
)
from agentogami.capabilities.tasks.fixture import TaskLostResponseFixture

# OBSERVED: hermes-agent@0a374d167 hermes_cli/kanban_db.py:132,
# KANBAN_ATTACHMENT_MAX_BYTES. Apply before encoding can reach any byte writer.
MAX_FILE_BYTES = 25 * 1024 * 1024
# NET-NEW: cap the complete current index's serialized bytes at the same byte
# ceiling, so one exact-key read is bounded without silently dropping file100+.
MAX_MANIFEST_BYTES = MAX_FILE_BYTES
# One ws_write of several files (`files`). NET-NEW: at most the number of file calls one run_code script may make
# (hosts/run_code `seq` 1..50), and together at most what one file may hold, so one call never stores more than the single form.
MAX_WRITE_FILES = 50
MAX_WRITE_BYTES = MAX_FILE_BYTES
_REFUSED = "Workspace request refused; check the path, content and current file hash."
# Ported from hermes-agent@0a374d167 agent/redact.py:_CONTROL_CHARS_RE.
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u2028-\u202f\u2060\ufeff]")
_DEVICE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)",re.IGNORECASE)
# Ported from hermes-agent@0a374d167 agent/redact.py:_redact_assignments
# (_CFG_DOTTED_RE/_YAML_ASSIGN_RE/_JSON_FIELD_RE and Python repr), with changes:
# detection only, one linear Python3.10 token pattern, shared copied key/value
# gates; no possessive quantifiers, replacement text or registry.
_ASSIGNMENT = re.compile(r'''(?<![A-Za-z0-9_.-])['"]?([A-Za-z_][A-Za-z0-9_.-]*)['"]?\s*[:=]\s*['"]?([^\s'"&;,}\]]+)''')
# Ported from hermes-agent@0a374d167 agent/redact.py:_ZHIPU_API_KEY_RE.
_ZHIPU_API_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])([0-9a-f]{32}\.[A-Za-z0-9]{16,})(?![A-Za-z0-9_.-])"
)


_NOT_OPENED = ("There is no task with that id yet, so it holds no files. A design conversation's workbench (the id its status "
               "line names) is made by its first ws_write or run_code; any other task's id is the one its creation returned.")


class WorkspaceRefused(ValueError):
    """The fixed refusal. B2-02: a refusal the model can fix carries a `model_reason` (dispatch shows it in place of
    "This call could not be authorized.", capability.py:_named_reason); it never holds the refused text."""
    def __init__(self, reason=None):
        super().__init__(_REFUSED)
        if reason is not None:
            self.model_reason = reason


_BAD_PATH = ("path must be a relative path with / separators, for example src/app.py: no drive letter, no leading / or ~, "
             "no .. or empty parts, no backslash, and none of < > : \" | ? *.")


def _path(value):
    # Adapt compose.resolve_path / sandbox.resolve_within's lexical guards.
    # There is no physical workspace directory to resolve or follow symlinks:
    # the canonical logical path is an index key; only random BlobRefs reach I/O.
    if type(value) is not str or not value or unicodedata.normalize("NFC",value) != value:
        raise WorkspaceRefused(_BAD_PATH)
    win=PureWindowsPath(value)
    parts=value.split("/")
    if (win.drive or win.root or value.startswith("~") or "\\" in value
            or any(c in value for c in '<>:"|?*') or _CONTROL.search(value)
            or any(not p or p in {".",".."} or p.endswith(("."," ")) or _DEVICE.match(p) for p in parts)
            or PurePosixPath(value).as_posix() != value):
        raise WorkspaceRefused(_BAD_PATH)
    return value


def logical_path(value):
    """The public spelling of the workspace's path check for another component (same guards, same refusal): the canonical logical
    path of `value`. hosts/run_code compares a child call's path with it."""
    return _path(value)


def _credential(text):
    # Existing contracts already port Hermes's provider prefixes, JWT/PEM,
    # assignment/header/DSN guards. Run forced, including control-split tokens,
    # with no plugin/environment/global secret registry.
    stripped=_CONTROL.sub("",text)
    return bool(_SECRET_PREFIX_RE.search(stripped) or _JWT_RE.search(stripped)
                or _ZHIPU_API_KEY_RE.search(text)
                or _PRIVATE_KEY_RE.search(text) or _holds_credential(text,prose=False)
                or any(_should_redact_assignment(m[1],m[2],check_keyword=True)
                       for m in _ASSIGNMENT.finditer(stripped)))


_WITHHELD_LINE = "[line withheld: it looked like a credential]"
_WITHHELD_TEXT = "[output withheld: it looked like it held a credential]"


def _withheld(text):
    """True when `text` would be refused as it is stored: the older guard (`_credential`) or the workspace's own literal-value
    guard (`_content`) dislikes it. Promotion stores through `_content`, which knows more shapes than `_credential` (a password
    in an `ssh://`, `smtp://` or `git+ssh://` URL, an authorization header), so the mask tests both."""
    return _credential(text) or _literal_credential_line(text) is not None


def mask_credentials(text):
    """`text` as the workspace will accept it: each line the guards dislike becomes a placeholder (P1-02).

    For the output of code that has already run, where a refusal would make its whole operation unknown. A model's own
    `ws_write` text is still refused whole (`_content`), because the model can fix it. A private-key block, or anything
    the guards still dislike after the lines and the neighbouring pairs are masked, withholds the whole text; so what this
    returns is never refused by `_content`.
    Ported in idea from hermes-agent@0a374d167 tools/code_execution_tool.py:_clean_output (mask, never refuse the run)."""
    if not _withheld(text):
        return text
    if _PRIVATE_KEY_RE.search(text):
        return _WITHHELD_TEXT
    lines = text.split("\n")
    hit = [_withheld(line) for line in lines]
    # The guard strips newlines, so two harmless neighbours can join into one credential shape ("expected token: a1"
    # then "actual token: a2"): mask the pairs that do, not the whole output. (`_content` reads each line alone.)
    for i in range(len(lines) - 1):
        if not hit[i] and not hit[i + 1] and _credential(lines[i] + "\n" + lines[i + 1]):
            hit[i] = hit[i + 1] = True
    masked = "\n".join(_WITHHELD_LINE if flagged else line for flagged, line in zip(hit, lines))
    return _WITHHELD_TEXT if _withheld(masked) else masked


# B2-02: what the task workspace refuses is a literal credential VALUE. The checks that find one: a provider key,
# JWT or private key; a DSN or URL with userinfo; a credential-named key (assignment, JSON or YAML field, HTTP header) whose
# value is a string literal that looks opaque. A variable, a call, `${VAR}`, a ref name or a sentence is not a value.
# Ported from hermes-agent@0a374d167 agent/redact.py:_redact_assignments, _redact_url_credentials and
# _looks_like_opaque_credential (copied below, so this module needs no new private name of agentogami.contracts), with
# changes: it refuses where Hermes masks, per line (the reason names the line), and only for a literal, which Hermes's
# key-name-only gate does not tell from a variable.
_VALUE = re.compile(r'''(?<![A-Za-z0-9_.-])['"]?([A-Za-z_][A-Za-z0-9_.-]*)['"]?\s*[:=]\s*(['"]?)([^\s'"&;,}\]]+)''')
_HEADER_VALUE = re.compile(
    r'''(?i)\b(?:(?:proxy-)?authorization|x-api-key|x-goog-api-key|api-key|apikey|x-api-token|x-auth-token|x-access-token)'''
    r'''['"]?\s*[:=]\s*['"]?(?:[A-Za-z][\w.+-]*\s+)?([^\s"']+)''')
# scheme://user:PASSWORD@host. The scheme is the run of scheme characters before `://` (a lookbehind), not a pattern that starts
# at every letter and reads on: that cost time in proportion to a line's length squared (one 5 MB line of sandbox output hung).
_USERINFO = re.compile(r"(?<=[A-Za-z0-9+.-])://[^/\s:@]+:([^/\s@]+)@")
_BARE_TOKEN = re.compile(r"(?:https?|wss?|git|ssh|ftp|ftps|sftp)://([^\s:@/]{8,})@")   # scheme://TOKEN@host
_TELEGRAM = re.compile(r"(?<!\d)(?:bot)?\d{8,}:[-A-Za-z0-9_]{30,}")
_TOKEN_CHARS = re.compile(r"[A-Za-z0-9_./+=-]+")
# a name or attribute chain (`settings.api_key`, `self.config.token`), not a value: digits only as a short suffix (`v2`).
# NET-NEW: at most two digits; a longer or inner run of digits among letters reads as a token, not a name.
_NAME_PATH = re.compile(r"[A-Za-z_][A-Za-z_]*[0-9]{0,2}(?:\.[A-Za-z_][A-Za-z_]*[0-9]{0,2})*")
_DATA_KEYS = frozenset({"sort_key", "cache_key", "partition_key", "primary_key", "group_key"})   # keys that are not credentials
_REASON = "looks like a credential value; read it from a credential ref instead"


def _opaque(value):
    # Ported from hermes-agent@0a374d167 agent/redact.py:_looks_like_opaque_credential (the numbers are Hermes's: OBSERVED)
    if len(value) >= 16 and re.fullmatch(r"[A-Fa-f0-9]+", value):
        return True
    if len(value) >= 20 and _TOKEN_CHARS.fullmatch(value):
        return True
    if len(value) < 12:
        return False
    return sum(bool(re.search(pattern, value)) for pattern in (r"[a-z]", r"[A-Z]", r"[0-9]")) >= 2


def _reference(value):
    """A value that points at the credential (an environment or template reference), not one."""
    return value[:1] in ("$", "{", "%", "<")


def _literal(value, quoted):
    """A string literal that looks like a secret, or, unquoted, a data-file scalar made of token characters that is not a
    name or attribute chain (an unquoted `httpx.BasicAuth(user` or `settings.api_key` is code, not a value)."""
    return (not _reference(value) and _opaque(value)
            and (quoted or (_TOKEN_CHARS.fullmatch(value) is not None and _NAME_PATH.fullmatch(value) is None)))


def _holds_value(line, raw):
    if (_SECRET_PREFIX_RE.search(line) or _JWT_RE.search(line) or _ZHIPU_API_KEY_RE.search(raw)
            or _PRIVATE_KEY_RE.search(line) or _TELEGRAM.search(line)):
        return True
    return (any(not _reference(password) for password in _USERINFO.findall(line))
            or any(_literal(token, True) for token in _BARE_TOKEN.findall(line))
            or any(_literal(m[1], False) for m in _HEADER_VALUE.finditer(line))
            or any(_literal(m[3], bool(m[2])) and m[1].rsplit(".", 1)[-1].lower() not in _DATA_KEYS
                   and _should_redact_assignment(m[1], m[3], check_keyword=True) for m in _VALUE.finditer(line)))


def _literal_credential_line(text):
    """The 1-based number of the first line of `text` that holds a literal credential value, else None. Each line is
    read alone with its control and zero-width characters removed, so a key split by one is still found."""
    for number, raw in enumerate(text.split("\n"), 1):
        if _holds_value(_CONTROL.sub("", raw), raw):
            return number
    return None


def _content(value, *, strict=False, where=""):
    """UTF-8 bytes of a file's text, or `WorkspaceRefused`. The task workspace refuses a literal credential value and
    names its line (B2-02). `strict` is the older guard, any credential-named key (`_credential`), kept for memory notes."""
    if type(value) is not str:
        raise WorkspaceRefused()
    if strict:
        if _credential(value):
            raise WorkspaceRefused()
    elif (line := _literal_credential_line(value)) is not None:
        raise WorkspaceRefused(f"line {line}{where} {_REASON}")
    try:
        data=value.encode("utf-8")
    except UnicodeError:
        raise WorkspaceRefused() from None
    if len(data) > MAX_FILE_BYTES:
        raise WorkspaceRefused(f"the text is {len(data):,} bytes; a file holds at most {MAX_FILE_BYTES:,}.")
    return data


_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,40}")


def fields_refusal(value, allowed, required, tool):
    """The cause of a call whose fields are wrong, by field name (a name that is not a plain identifier is not repeated),
    or None. No refusal of the file tools is bare."""
    if not isinstance(value,Mapping):
        return f"{tool} takes an object with the fields {', '.join(required)}."
    unknown=sorted(str(key) for key in value if key not in allowed)
    if unknown:
        named=[key if _FIELD.fullmatch(key) else "(a field with an unusual name)" for key in unknown]
        return f"{tool} has no field {', '.join(named)}; it takes {', '.join(allowed)}."
    missing=[key for key in required if key not in value]
    if missing:
        return f"{tool} needs {', '.join(missing)}" + (" (the task id create_task returned; list_tasks shows yours)."
                                                     if "task" in missing else ".")
    return None


# What the file tools say about `task`, which they take by default (Hermes's file tools get the task from their environment,
# never from the model: hermes-agent@0a374d16 tools/file_tools.py:_handle_read_file)
TASK_FIELD = ("Leave it out to use this conversation's task: your workbench in a design conversation, or the one open task "
              "linked to this conversation. Send it to name another task of yours.")


def task_refusal(task):
    """The cause of a `task` value the file tools cannot use, or None. Left out (None) means this conversation's task."""
    if task is not None and (type(task) is not str or not task.strip() or _CONTROL.search(task) or _credential(task)):
        return "task is the task id create_task returned (list_tasks shows yours), or leave it out for this conversation's task."
    return None


_WRITE_FIELDS=("task","path","content","base_hash","files")


def _base_refusal(base):
    if base is not None and (type(base) is not str or re.fullmatch(r"[0-9a-f]{64}",base) is None):
        return "base_hash, when you send it, is the file's sha256: 64 lowercase hex characters."
    return None


def several_refused(problems,count):
    """The refusal of a call of several files: nothing was written, and each refused file with its cause (Hermes's
    "Patch validation failed (no files were modified)" with one bullet per file, hermes-agent@0a374d16
    tools/patch_parser.py:apply_v4a_operations)."""
    return (f"ws_write: nothing was written; {len(problems)} of the {count} files "
            + ("was" if len(problems)==1 else "were") + " refused. Fix " + ("it" if len(problems)==1 else "them")
            + " and send the call again:\n" + "\n".join(f"- {problem}" for problem in problems))


def _files_input(value):
    """The checks of the files form: every file is checked as the single form checks one, and one refused file refuses
    the call (nothing is written); a refused path is named by its place in the list, never repeated."""
    reason=fields_refusal(value,_WRITE_FIELDS,(),"ws_write") or task_refusal(value.get("task"))
    if reason is not None:
        raise WorkspaceRefused(reason)
    if any(value.get(key) is not None for key in ("path","content","base_hash")):
        raise WorkspaceRefused("Send either path and content (one file), or files (several), not both.")
    items=value["files"]
    if not isinstance(items,list) or not items:
        raise WorkspaceRefused("files is a list of {path, content}, at least one.")
    if len(items)>MAX_WRITE_FILES:
        raise WorkspaceRefused(f"files holds {len(items)} files; one call writes at most {MAX_WRITE_FILES}: send the rest in "
                               "another call.")
    problems,seen,total=[],{},0
    for number,item in enumerate(items,1):
        if not isinstance(item,Mapping) or not {"path","content"}<=set(item) or set(item)-{"path","content","base_hash"}:
            problems.append(f"file {number}: send path and content, and optionally base_hash.")
            continue
        try:
            path=_path(item["path"])
        except WorkspaceRefused as refused:
            problems.append(f"file {number}: {refused.model_reason}")
            continue
        try:
            if type(item["content"]) is not str:
                raise WorkspaceRefused("content is the file's whole text, a string.")
            total+=len(_content(item["content"]))
            reason=_base_refusal(item.get("base_hash"))
            if reason is not None:
                raise WorkspaceRefused(reason)
            if path.casefold() in seen:
                raise WorkspaceRefused(f"the same file appears twice in this call (also file {seen[path.casefold()]}).")
        except WorkspaceRefused as refused:
            problems.append(f"{path}: {getattr(refused,'model_reason',_REFUSED)}")
        seen.setdefault(path.casefold(),number)
    if problems:
        raise WorkspaceRefused(several_refused(problems,len(items)))
    if total>MAX_WRITE_BYTES:
        raise WorkspaceRefused(f"the files hold {total:,} bytes together; one call writes at most {MAX_WRITE_BYTES:,}: send them "
                               "in two calls.")


def _write_input(value):
    if isinstance(value,Mapping) and value.get("files") is not None:   # Several files in one call
        _files_input(value)
        return
    if isinstance(value,Mapping) and ("path" not in value or "content" not in value) and not set(value)-set(_WRITE_FIELDS):
        missing=" and ".join(key for key in ("path","content") if key not in value)
        raise WorkspaceRefused(f"ws_write needs {missing} (one file), or files: a list of {{path, content}} (several).")
    reason=fields_refusal(value,_WRITE_FIELDS,("path","content"),"ws_write")
    if reason is not None:
        raise WorkspaceRefused(reason)
    reason=task_refusal(value.get("task"))
    if reason is not None:
        raise WorkspaceRefused(reason)
    _path(value["path"])
    if type(value["content"]) is not str:
        raise WorkspaceRefused("content is the file's whole text, a string.")
    _content(value["content"])
    reason=_base_refusal(value.get("base_hash"))
    if reason is not None:
        raise WorkspaceRefused(reason)


class WriteFile(BaseModel):
    """One file of a ws_write of several."""
    model_config = ConfigDict(strict=True,extra="forbid")
    path: str
    content: str
    base_hash: str | None = None


class _WriteInput(BaseModel):
    model_config = ConfigDict(strict=True,extra="forbid")
    task: str | None = Field(default=None,description=TASK_FIELD)
    path: str | None = None
    content: str | None = None
    base_hash: str | None = None
    files: list[WriteFile] | None = Field(default=None,description=(
        "Several files in one call, instead of path and content: a list of {path, content}, written together or not at all."))

    @model_validator(mode="before")
    @classmethod
    def _fixed_refusal(cls,value):
        try:
            _write_input(value)
        except WorkspaceRefused as refused:
            # A normal validator ValueError embeds the WHOLE original input.
            # Preserve the SDK's recoverable ValidationError path, with no input
            # in its JSON/errors/RetryPromptPart, including malformed arguments.
            # B2-02: the reason (a line number, never the text) is what the model can fix.
            raise ValidationError.from_exception_data("WorkspaceWrite",[{
                "type":"value_error","loc":(),"input":None,
                "ctx":{"error":ValueError(getattr(refused,"model_reason",_REFUSED))}
            }]) from None
        return value


def _copy(value):
    if isinstance(value,Mapping):
        return {k:_copy(v) for k,v in value.items()}
    if isinstance(value,(list,tuple)):
        return [_copy(v) for v in value]
    return value


def _file_id(task,key,path):
    return hashlib.sha256(json.dumps([task,key,path],ensure_ascii=False).encode("utf-8")).hexdigest()


def _fingerprint(task,changes):
    entries=[[path,hashlib.sha256(data).hexdigest(),base] for path,(data,base) in sorted(changes.items())]
    return hashlib.sha256(json.dumps([task,entries],ensure_ascii=False).encode("utf-8")).hexdigest()


def _metadata(row):
    return {key:row[key] for key in ("path","sha256","size","files_revision")}


class Workspace:
    def __init__(self,store: CapabilityStore,*,artifacts: ArtifactStore):
        self._store,self._artifacts=store,artifacts

    async def _state(self,tx,task):
        if await tx.get("tasks",task) is None:
            raise WorkspaceRefused("There is no task with that id. Use the task id create_task returned (list_tasks shows yours).")
        return await tx.get("workspaces",task)

    async def _file(self,tx,task,state,path):
        if state is None or path not in state["manifest"]:
            return None
        row=await tx.get("files",state["manifest"][path])
        if row is None or row["task_id"] != task or row["path"] != path or row["deleted"]:
            raise WorkspaceRefused()
        return row

    async def _readable(self,tx,task):
        """`_state` for a read tool. RF-19 review I2: a workbench is read only from a conversation the host linked to it, and the
        host links only a design conversation of the workbench's own workspace, proved from trusted state (hosts/workbench.py;
        attach_task refuses a workbench), so another agent's design conversation or the home conversation cannot read it."""
        row=await tx.get("tasks",task)
        if row is None:
            # A read of the workbench before its first write (the host makes it then): true words, and no tool name a
            # design conversation may not hold
            raise WorkspaceRefused(_NOT_OPENED)
        if row is not None:
            from .adapter import fingerprint, plain
            from .workbench import is_workbench
            if is_workbench(plain(row)) and await tx.get(
                    "links",fingerprint([task,"conversation",self._store.current.session_id])) is None:
                raise WorkspaceRefused("This workbench belongs to another agent's design conversations, or this conversation "
                                       "has not used it yet: its first run_code or ws_write here opens it. Use the workbench "
                                       "task this conversation's status line names.")
        return await self._state(tx,task)

    async def list(self,task):
        try:
            async with self._store.transaction() as tx:
                state=await self._readable(tx,task)
                if state is None:
                    return ()
                result=[]
                for path in sorted(state["manifest"]):
                    result.append(_metadata(await self._file(tx,task,state,path)))
                return tuple(result)
        except WorkspaceRefused as refused:
            # The design conversation's own workbench is there from its first call: before the first write (the host
            # makes it then) it holds no files, so ws_list, ws_glob and ws_grep find none (the host's artifact guard decides)
            unopened=getattr(self._artifacts,"unopened_workbench",None)
            if getattr(refused,"model_reason",None) is not _NOT_OPENED or unopened is None or not await unopened(task):
                raise
            return ()

    async def read(self,task,path):
        path=_path(path)
        async with self._store.transaction() as tx:
            row=await self._file(tx,task,await self._readable(tx,task),path)
            if row is None:
                raise WorkspaceRefused()
            ref=BlobRef(name=row["blob_name"],sha256=row["sha256"],size=row["size"])
        data=await self._artifacts.open(ref)
        try:
            content=data.decode("utf-8")
        except UnicodeError:
            raise WorkspaceRefused() from None
        return {**_metadata(row),"content":content}

    async def _before(self,tx,task,changes,key,fingerprint):
        state=await self._state(tx,task)
        # Only existence of a matching operation is needed here, not an entire
        # manifest/history enumeration; its immutable row holds the full receipt.
        prior=await tx.list("files",equal={"task_id":task,"write_key":key},limit=1)
        if prior:
            if prior[0]["write_fingerprint"] != fingerprint:
                raise WorkspaceRefused()
            return state,_copy(prior[0]["receipt"])
        manifest={} if state is None else dict(state["manifest"])
        folded={p.casefold():p for p in manifest}
        for path,(_,base) in changes.items():
            current=await self._file(tx,task,state,path)
            if (current is None and base is not None) or (current is not None and (base is None or current["sha256"] != base)):
                raise WorkspaceRefused(f"{path} changed while this call was being made, so nothing was written; repeat the call.")
            if path.casefold() in folded and folded[path.casefold()] != path:
                raise WorkspaceRefused(f"{folded[path.casefold()]} already exists with other capital letters; use that name.")
            folded[path.casefold()]=path
            manifest[path]=_file_id(task,key,path)
        if len(json.dumps(manifest,ensure_ascii=False,separators=(",",":")).encode("utf-8")) > MAX_MANIFEST_BYTES:
            raise WorkspaceRefused("the task holds as many files as its list can name, so no new file can be added.")
        return state,None

    async def write(self,task,path,content,*,base_hash=None,write_key):
        result=await self.write_many(task,{path:{"content":content,"base_hash":base_hash}},write_key=write_key)
        return result["files"][0]

    async def write_many(self,task,changes,*,write_key):
        """One independent files revision for an atomic set of path changes."""
        if type(write_key) is not str or not write_key:
            raise WorkspaceRefused()
        if not isinstance(changes,Mapping) or not changes:
            raise WorkspaceRefused()
        prepared={}
        for path,change in changes.items():
            if not isinstance(change,Mapping) or set(change)-{"content","base_hash"} or "content" not in change:
                raise WorkspaceRefused()
            _write_input({"task":task,"path":path,**change})
            prepared[path]=(_content(change["content"]),change.get("base_hash"))
        fingerprint=_fingerprint(task,prepared)
        async with self._store.transaction() as tx:
            _,prior=await self._before(tx,task,prepared,write_key,fingerprint)
            if prior is not None:
                return prior
        principal=self._store.current.principal
        scope=Scope(client_id=principal.client_id,tenant_id=principal.tenant_id)
        refs={}
        for path,(data,_) in sorted(prepared.items()):
            refs[path]=await self._artifacts.put(scope,data,"text/plain; charset=utf-8")
        # Re-read both authority and state after I/O; the manifest CAS/root lock
        # guards the precondition and all metadata until the same UoW COMMIT.
        _=self._store.current
        async with self._store.transaction() as tx:
            state,prior=await self._before(tx,task,prepared,write_key,fingerprint)
            if prior is not None:
                return prior
            revision=1 if state is None else state["files_revision"]+1
            manifest={} if state is None else dict(state["manifest"])
            manifest.update({path:_file_id(task,write_key,path) for path in prepared})
            values={"files_revision":revision,"manifest":manifest}
            if state is None:
                await tx.insert("workspaces",{"task_id":task,**values})
            elif await tx.compare_and_set("workspaces",task,expected_revision=state["revision"],values=values) is None:
                raise WorkspaceRefused()
            receipt={"files_revision":revision,"files":[{"path":path,"sha256":ref.sha256,"size":ref.size,
                     "files_revision":revision} for path,ref in sorted(refs.items())]}
            for path,ref in sorted(refs.items()):
                await tx.insert("files",{"file_id":_file_id(task,write_key,path),"task_id":task,"path":path,"blob_name":ref.name,
                    "sha256":ref.sha256,"size":ref.size,"files_revision":revision,"deleted":False,
                    "write_key":write_key,"write_fingerprint":fingerprint,"receipt":receipt})
        return receipt


class _ReadInput(BaseModel):
    model_config = ConfigDict(strict=True,extra="forbid")
    task: str
    path: str


class _ListInput(BaseModel):
    model_config = ConfigDict(strict=True,extra="forbid")
    task: str | None = Field(default=None,description=TASK_FIELD)


def _resource(args,context):
    _write_input(args.model_dump())  # fixed refusal BEFORE operation args persist
    return f"tasks:file:{quote(args.task,safe='')}/{quote(_path(args.path).casefold(),safe='/')}"


_resource._agentogami_resource_template = "tasks:file:{task}/{path}"


def _domain(args):
    _write_input(args.model_dump())
    # Path/content identify the write; bind its base as well so restoring older
    # content after a later edit is a distinct conditional operation.
    return _fingerprint(args.task,{args.path:(_content(args.content),args.base_hash)})


def make_tools(store,*,artifacts,idempotency_window_s):
    """Private exact-shipped-descriptor seam; every service is constructor bound.

    The window comes unchanged from reviewed TasksConfig, with no new default.
    Descriptor/host wiring and the actual native fixture are coordinated by04.41.
    """
    workspace=Workspace(store,artifacts=artifacts)

    async def write(action,context):
        """Save UTF-8 task content atomically; existing files require their current base_hash."""
        try:
            args=_WriteInput.model_validate(dict(action.prepared.args))
            result=await workspace.write(args.task,args.path,args.content,base_hash=args.base_hash,
                                         write_key=action.idempotency_key)
        except (WorkspaceRefused,GuardViolation):
            # This invocation refused after namespace rollback. A retry refusal
            # says nothing about an earlier committed effect: shared dispatch
            # retains its prior uncertainty. Unknown COMMIT, lost reply, OSError
            # and cancellation remain uncaught for governed recovery.
            return ToolOutcome.no_effect_failure(model_result=_REFUSED)
        return ToolOutcome.success(model_result=result,receipt=result)

    async def read(action,context):
        """Read a task file completely with its content hash and file revision."""
        try:
            result=await workspace.read(**dict(action.prepared.args))
        except (WorkspaceRefused,GuardViolation):
            return ToolOutcome.no_effect_failure(model_result=_REFUSED)
        except ArtifactMissing:
            return ToolOutcome.no_effect_failure(model_result="Workspace bytes are unavailable; repair the stored file reference.")
        return ToolOutcome.success(model_result=result)

    async def listing(action,context):
        """List every current task workspace file with its content hash and revision."""
        try:
            result=await workspace.list(**dict(action.prepared.args))
        except (WorkspaceRefused,GuardViolation):
            return ToolOutcome.no_effect_failure(model_result=_REFUSED)
        return ToolOutcome.success(model_result={"files":list(result)})

    write_spec=ToolSpec(name="ws_write",version="1",input_model=_WriteInput,
            effect=EffectClass.WRITE_IDEMPOTENT,scopes=("tasks.write",),approval=ApprovalNever(),
            resolve_resource=_resource,resolve_preconditions=lambda args,ctx:{"base_hash":args.base_hash},
            domain_key=_domain,idempotency_window_s=idempotency_window_s)
    return (
        ToolBinding(spec=write_spec,fn=write,
            fixtures=(TaskLostResponseFixture(write_spec,write,store,workspace),)),
        ToolBinding(spec=ToolSpec(name="ws_read",version="1",input_model=_ReadInput,
            effect=EffectClass.READ,scopes=("tasks.read",),approval=ApprovalNever(),untrusted=True),fn=read),
        ToolBinding(spec=ToolSpec(name="ws_list",version="1",input_model=_ListInput,
            effect=EffectClass.READ,scopes=("tasks.read",),approval=ApprovalNever()),fn=listing),
    )

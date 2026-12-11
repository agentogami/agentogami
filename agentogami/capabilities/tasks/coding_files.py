"""04.48 / brain-growth4.8,D088: coding tools over the guarded lazy workspace."""
from difflib import get_close_matches
import asyncio
import json
from collections.abc import Mapping
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from agentogami.contracts import (ApprovalNever, ApprovalWhen, ArtifactMissing, BlobRef, EffectClass,
    GuardViolation, ToolBinding, ToolOutcome, ToolSpec)
from agentogami.kernel.state.advisory import LockBusy
from agentogami.capabilities.tasks.fixture import TaskLostResponseFixture
from .adapter import plain
from .workspace import (Workspace, WorkspaceRefused, fields_refusal, _path, _credential, _content, _write_input,
    _WriteInput, _ListInput, _REFUSED, TASK_FIELD)
from .file_text import (EMPTY_OLD, SAME_TEXT, check_syntax, MAX_READ_LINES, MAX_READ_BYTES, MAX_SEARCH_RESULTS, READ_PAGE_BYTES,
    READ_RESULT_TOKENS, text_page)
from .file_search import glob_match, pattern_path, visible_paths


# Ported/adapted from hermes-agent@0a374d167 agent/file_safety.py:
# _BLOCKED_PROJECT_ENV_BASENAMES/_CREDENTIAL_FILE_NAMES and protected credential
# paths (182-196,332-345). Here reads ask through ordinary dispatch approval.
_CREDENTIAL_NAMES=frozenset({".env", ".env.local", ".env.development", ".env.production", ".env.test",
    ".env.staging", ".envrc", "auth.json", "auth.lock", ".anthropic_oauth.json", "webhook_subscriptions.json",
    "google_oauth.json", "bws_cache.json", ".netrc", ".pgpass", ".npmrc", ".pypirc", ".git-credentials",
    "id_rsa", "id_ed25519", "credentials"})


def sensitive_path(path):
    return path.rsplit("/",1)[-1].casefold() in _CREDENTIAL_NAMES


def text_result(task,path,row,content,*,offset=1,limit=MAX_READ_LINES,budget=None):
    return {"kind":"text","task":task,"path":path,"file_id":row["file_id"],"sha256":row["sha256"],
            "files_revision":row["files_revision"],"size":row["size"],
            **text_page(content,offset=offset,limit=limit,budget=budget)}


class ReadInput(BaseModel):
    model_config=ConfigDict(strict=True,extra="forbid")
    task: str | None = Field(default=None,description=TASK_FIELD)
    path: str
    offset: int = Field(default=1,ge=1)
    limit: int = Field(default=MAX_READ_LINES,ge=1,le=MAX_READ_LINES)


class EditPair(BaseModel):
    model_config=ConfigDict(strict=True,extra="forbid")
    old: str = Field(description="Exact existing text to replace.")
    new: str = Field(description="Text to put in its place.")
    replace_all: bool = Field(default=False, description="Replace every match, not just a unique one.")


def _edit_refusal(reason):
    # Reuse45's SDK recoverable error with no original input in retries.
    # B2-02: a credential refusal carries its reason (a line number, never the text).
    return ValidationError.from_exception_data("WorkspaceEdit",[{
        "type":"value_error","loc":(),"input":None,"ctx":{"error":ValueError(reason)}}])


class EditInput(BaseModel):
    model_config=ConfigDict(strict=True,extra="forbid")
    task: str | None = Field(default=None,description=TASK_FIELD)
    path: str
    old: str | None = Field(default=None, description="Exact existing text to replace (with new). Or send edits.")
    new: str | None = Field(default=None, description="Text to put in its place (with old).")
    replace_all: bool = False
    edits: list[EditPair] | None = Field(default=None, min_length=1, description=(
        "Several edits in one call, instead of old and new: applied in order, each to the result of the one before, "
        "all or nothing."))

    @model_validator(mode="before")
    @classmethod
    def _fixed_refusal(cls,value):
        try:
            reason=fields_refusal(value,("task","path","old","new","replace_all","edits"),("path",),"ws_edit")
            if reason is not None:
                raise WorkspaceRefused(reason)
            _write_input({**({"task":value["task"]} if "task" in value else {}),"path":value["path"],"content":""})
            edits=value.get("edits")
            if edits is not None:
                if "old" in value or "new" in value or "replace_all" in value:
                    raise WorkspaceRefused("Send either old and new, or edits, not both.")
                if not isinstance(edits,list) or not edits:
                    raise WorkspaceRefused("edits must be a non-empty list of {old, new} pairs.")
                pairs=[(f"edit {number}",item) for number,item in enumerate(edits,1)]
            elif "old" in value and "new" in value:
                pairs=[("",{key:value[key] for key in ("old","new","replace_all") if key in value})]
            else:
                raise WorkspaceRefused("Send old and new, or edits (a list of {old, new} pairs).")
            for label,item in pairs:
                if not isinstance(item,Mapping) or not {"old","new"}<=set(item) or set(item)-{"old","new","replace_all"}:
                    raise WorkspaceRefused(f"{label or 'the edit'}: send old and new" + (" and optionally replace_all." if label else "."))
                where_old,where_new=(f" of {label}'s old text",f" of {label}'s new text") if label else (" of the old text"," of the new text")
                _content(item["old"],where=where_old)
                _content(item["new"],where=where_new)
                try:
                    if not item["old"].strip():
                        raise WorkspaceRefused(EMPTY_OLD)
                    if item["old"]==item["new"]:
                        raise WorkspaceRefused(SAME_TEXT)
                    if type(item.get("replace_all",False)) is not bool:
                        raise WorkspaceRefused("replace_all is true or false.")
                except WorkspaceRefused as refused:
                    if label and hasattr(refused,"model_reason"):
                        raise WorkspaceRefused(f"{label[0].upper()+label[1:]}: {refused.model_reason}") from None
                    raise
        except WorkspaceRefused as refused:
            raise _edit_refusal(getattr(refused,"model_reason",_REFUSED)) from None
        return value


class GlobInput(BaseModel):
    model_config=ConfigDict(strict=True,extra="forbid")
    task: str | None = Field(default=None,description=TASK_FIELD)
    pattern: str = Field(description="Relative glob pattern; ** crosses logical folders.")


class GrepInput(BaseModel):
    model_config=ConfigDict(strict=True,extra="forbid")
    task: str | None = Field(default=None,description=TASK_FIELD)
    pattern: str = Field(description="Literal substring to find; regular expressions are not interpreted.")
    glob: str = "**/*"


def _conditions(args,context):
    # A call that leaves `task` out runs on the task the host's preparation resolved (this conversation's), which the
    # preconditions name and the operation's digest binds
    facts=getattr(context,"_task_facts",None)
    # A call of several files is prepared file by file, in the order sent; the preconditions hold each one
    if facts is None:
        raise GuardViolation("workspace requires trusted file preparation")
    several=getattr(args,"files",None)
    paths=[item.get("path") for item in facts.get("files") or ()] if several else facts.get("path")
    asked=[item.path for item in several] if several else args.path
    if (args.task is not None and facts.get("task_id")!=args.task or paths!=asked
            or not isinstance(facts.get("task_id"),str)):
        raise GuardViolation("workspace requires trusted file preparation")
    return plain(facts)


def _resource(args,context):
    task=args.task
    if task is None:   # The task the host's preparation resolved for this conversation
        facts=getattr(context,"_task_facts",None)
        task=None if facts is None else facts.get("task_id")
        if not isinstance(task,str):
            raise GuardViolation("workspace requires trusted file preparation")
    if getattr(args,"files",None):
        # The key names every path of the call (sorted, each quoted, so the comma between them is never part of one)
        paths=",".join(sorted(quote(_path(item.path).casefold(),safe='/') for item in args.files))
        return f"tasks:file:{quote(task,safe='')}/{paths}"
    return f"tasks:file:{quote(task,safe='')}/{quote(_path(args.path).casefold(),safe='/')}"


_resource._agentogami_resource_template="tasks:file:{task}/{path}"


def _sensitive(prepared):
    return sensitive_path(prepared.args["path"])


class CodingFiles:
    def __init__(self,store,*,artifacts):
        self.workspace=Workspace(store,artifacts=artifacts)

    async def raw(self,task,path):
        path=_path(path)
        async with self.workspace._store.transaction() as tx:
            row=await self.workspace._file(tx,task,await self.workspace._readable(tx,task),path)
            if row is None:
                return None,None
            ref=BlobRef(name=row["blob_name"],sha256=row["sha256"],size=row["size"])
        return row,await self.workspace._artifacts.open(ref)

    async def read(self,task,path,*,offset=1,limit=MAX_READ_LINES):
        row,data=await self.raw(task,path)
        if row is None:
            names=[item["path"] for item in await self.workspace.list(task) if not sensitive_path(item["path"])]
            return {"kind":"missing","suggestions":get_close_matches(path,names)}
        metadata={"task":task,"path":path,"file_id":row["file_id"],"sha256":row["sha256"],
                  "files_revision":row["files_revision"],"size":row["size"]}
        media=("image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else
               "image/jpeg" if data.startswith(b"\xff\xd8\xff") else
               "image/gif" if data.startswith((b"GIF87a",b"GIF89a")) else
               "image/webp" if data.startswith(b"RIFF") and data[8:12]==b"WEBP" else None)
        if media:
            from pydantic_ai import BinaryContent
            return {"kind":"image",**metadata,"image":BinaryContent(data=data,media_type=media)}
        try:
            if b"\x00" in data:
                raise UnicodeError()
            content=data.decode("utf-8")
        except UnicodeError:
            return {"kind":"binary",**metadata,"content":None}
        return text_result(task,path,row,content,offset=offset,limit=limit,budget=READ_PAGE_BYTES)   # Never spilled

    async def _visible(self,task):
        entries=await self.workspace.list(task)
        sources=[]
        for item in entries:
            if item["path"].rsplit("/",1)[-1]==".gitignore":
                result=await self.workspace.read(task,item["path"])
                sources.append((item["path"].rpartition("/")[0],result["content"]))
        return tuple(path for path in visible_paths((item["path"] for item in entries),sources)
                     if not sensitive_path(path))

    async def glob(self,task,pattern):
        pattern=pattern_path(pattern)
        matches=[path for path in await self._visible(task) if glob_match(path,pattern)]
        if len(matches)<=MAX_SEARCH_RESULTS:
            return {"paths":matches,"truncated":False}
        left=len(matches)-MAX_SEARCH_RESULTS
        return {"paths":matches[:MAX_SEARCH_RESULTS],"truncated":True,"total":len(matches),
                "note":f"Showing the first {MAX_SEARCH_RESULTS} of {len(matches)} paths ({left} more not shown). "
                       "Narrow the pattern (a folder, or a file type like src/**/*.py) to see the rest."}

    async def grep(self,task,pattern,*,glob="**/*"):
        if type(pattern) is not str or not pattern or _credential(pattern):
            raise WorkspaceRefused()
        glob=pattern_path(glob)
        matches=[]
        size=0
        for path in await self._visible(task):
            if not glob_match(path,glob):
                continue
            row,data=await self.raw(task,path)
            if row is None or b"\x00" in data:
                continue
            try:
                content=data.decode("utf-8")
            except UnicodeError:
                continue
            for number,line in enumerate(content.splitlines(),1):
                if pattern not in line:
                    continue
                # OBSERVED Pi grep.ts/truncate.ts:500 chars per match,50KiB total.
                shown="[credential content omitted]" if _credential(line) else line[:500]
                match={"path":path,"line":number,"content":shown}
                addition=len(json.dumps(match,ensure_ascii=False).encode("utf-8"))
                if len(matches)>=MAX_SEARCH_RESULTS or size+addition>MAX_READ_BYTES:
                    return {"matches":matches,"truncated":True,
                            "note":f"Showing the first {len(matches)} matches; more were left out. Narrow the pattern, "
                                   "or set glob to a folder or file type (like src/**/*.py) to see the rest."}
                matches.append(match)
                size+=addition
        return {"matches":matches,"truncated":False}


# Re-look M-1: the content blob may already be stored when the files transaction is refused, so the text says
# what is true for the task: no file of it changed.
_BUSY="busy: another change holds this task; nothing was saved to the task files. Try again shortly."


async def _with_syntax(result,facts):
    """W8: a saved .py or .json file that does not parse says so, with its line. The write has happened; the
    note is part of the receipt (computed from the saved text, so a replay says the same), and a clean file adds nothing."""
    error=await asyncio.to_thread(check_syntax,facts["path"],facts["result_content"])
    if error is None:
        return result
    return {**plain(result),"syntax_error":f"{error}. The file was saved; fix it with ws_edit."}


def make_tools(store,*,artifacts,idempotency_window_s):
    coding=CodingFiles(store,artifacts=artifacts)
    workspace=coding.workspace  # exact production Workspace retained by native fixtures

    async def task_of(tool,args):
        """(the arguments with the task the read runs on, whether it was left out): the one the call names, or this
        conversation's, resolved by the host for the live call (its task artifact guard: `conversation_task`), never guessed here."""
        if args.get("task") is not None:
            return args,False
        resolve=getattr(artifacts,"conversation_task",None)
        if resolve is None:
            raise WorkspaceRefused(f"{tool} needs task (the task id create_task returned; list_tasks shows yours).")
        return {**args,"task":await resolve()},True

    async def write(action,context):
        """Create or overwrite UTF-8 files in the task workspace, atomically. One file: path and content. Several files:
        files, a list of {path, content}, written together or not at all, so a whole folder (an agent's agent.yaml,
        instructions.md, tools and their tests) is one call. Writing an existing file replaces it (the result says how many
        lines it had); base_hash, when you send it, must be the file's current sha256. Prefer ws_edit for a small change.
        Text that holds a literal credential value is refused with its line number: read secrets from a credential ref
        instead. Path is relative, like src/app.py; on your workbench task it goes under work/."""
        try:
            facts=plain(action.prepared.preconditions)
            if "files" in facts:   # One files revision for every file of the call
                return await _write_several(facts,action.idempotency_key)
            result=await workspace.write(facts["task_id"],facts["path"],facts["result_content"],
                base_hash=None if facts["base"] is None else facts["base"]["sha256"],write_key=action.idempotency_key)
        except LockBusy:
            # A bounded lock wait ran out in a namespace transaction, before its COMMIT: no files revision was published (reference
            # run 9), so a retryable no-effect failure, never an uncertain write (design 7.6).
            return ToolOutcome.no_effect_failure(model_result=_BUSY)
        except (WorkspaceRefused,GuardViolation) as refused:
            return ToolOutcome.no_effect_failure(model_result=getattr(refused,"model_reason",_REFUSED))
        result=await _with_syntax(result,facts)
        if facts.get("replaced_lines") is not None:   # A write over an existing file says what it replaced
            result={**plain(result),"replaced":f"an existing file of {facts['replaced_lines']} lines"}
        return ToolOutcome.success(model_result=result,receipt=result)

    async def _write_several(facts,key):
        receipt=await workspace.write_many(facts["task_id"],{item["path"]:{"content":item["result_content"],
            "base_hash":None if item["base"] is None else item["base"]["sha256"]} for item in facts["files"]},write_key=key)
        written={item["path"]:item for item in receipt["files"]}
        shown=[]
        for item in facts["files"]:   # in the order sent, each as the single form reports one
            one=await _with_syntax(written[item["path"]],item)
            if item.get("replaced_lines") is not None:
                one={**plain(one),"replaced":f"an existing file of {item['replaced_lines']} lines"}
            shown.append(one)
        result={"files_revision":receipt["files_revision"],"files":shown}
        return ToolOutcome.success(model_result=result,receipt=result)

    async def edit(action,context):
        """Change an existing file by replacing exact text; it needs no ws_read first, because old must be found as it is.
        Send old and new (old must match exactly one place: add surrounding lines, or set replace_all), or edits: a list of {old, new} pairs applied in order, all or nothing. A saved .py or .json file with
        a syntax error is reported with its line. Keeps BOM and line endings."""
        try:
            facts=plain(action.prepared.preconditions)
            # Use the immutable PREPARED result on resend, never reapply old→new.
            result=await workspace.write(facts["task_id"],facts["path"],facts["result_content"],
                base_hash=facts["base"]["sha256"],write_key=action.idempotency_key)
        except LockBusy:
            # A bounded lock wait ran out in a namespace transaction, before its COMMIT: no files revision was published (reference
            # run 9), so a retryable no-effect failure, never an uncertain write (design 7.6).
            return ToolOutcome.no_effect_failure(model_result=_BUSY)
        except (WorkspaceRefused,GuardViolation) as refused:
            return ToolOutcome.no_effect_failure(model_result=getattr(refused,"model_reason",_REFUSED))
        result=await _with_syntax(result,facts)
        return ToolOutcome.success(model_result=result,receipt=result)

    async def read(action,context):
        """Read a task file as text: up to 2000 lines or about 23 KB per call, long lines cut at 2000 characters; when
        next_offset is not null, call again with offset=next_offset for the rest. Images come back as images; a binary file is
        only identified. A missing file returns close names."""
        try:
            args,_=await task_of("ws_read",plain(action.prepared.args))
            result=await coding.read(**args)
            if result["kind"]=="image":
                image=result.pop("image")
                result=[json.dumps(result,ensure_ascii=False),image]
        except (WorkspaceRefused,GuardViolation) as refused:
            return ToolOutcome.no_effect_failure(model_result=getattr(refused,"model_reason",_REFUSED))
        except ArtifactMissing:
            return ToolOutcome.no_effect_failure(model_result="Workspace bytes are unavailable; repair the stored file reference.")
        return ToolOutcome.success(model_result=result)

    async def listing(action,context):
        """List every file in the task workspace with its sha256 and revision. Use it to see what exists before reading,
        writing or grepping."""
        try:
            args,named=await task_of("ws_list",plain(action.prepared.args))
            result=await workspace.list(**args)
        except (WorkspaceRefused,GuardViolation) as refused:
            return ToolOutcome.no_effect_failure(model_result=getattr(refused,"model_reason",_REFUSED))
        # On the workbench, the client's uploads a run sees read-only under work/inputs/ (the host's task artifact
        # guard reads them for the caller; None everywhere else)
        inputs=getattr(artifacts,"workbench_inputs",None)
        shown=None if inputs is None else await inputs(args["task"])
        return ToolOutcome.success(model_result={**({"task":args["task"]} if named else {}),"files":list(result),
                                                 **({} if shown is None else {"inputs":shown})})

    async def grep(action,context):
        """Find a literal substring (not a regular expression) in the task files, respecting .gitignore: at most 100
        matches, each with path, line number and the line (cut at 500 characters). glob narrows the files, like **/*.py."""
        try:
            args,named=await task_of("ws_grep",plain(action.prepared.args))
            result=await coding.grep(**args)
            result={"task":args["task"],**result} if named else result
        except (WorkspaceRefused,GuardViolation,ArtifactMissing) as refused:
            return ToolOutcome.no_effect_failure(model_result=getattr(refused,"model_reason",_REFUSED))
        return ToolOutcome.success(model_result=result)

    async def globbing(action,context):
        """Find task file paths by glob pattern (** crosses folders, like **/*.py), respecting .gitignore: at most 100
        paths. Use it to locate a file; use ws_grep to find text inside files."""
        try:
            args,named=await task_of("ws_glob",plain(action.prepared.args))
            result=await coding.glob(**args)
            result={"task":args["task"],**result} if named else result
        except (WorkspaceRefused,GuardViolation,ArtifactMissing) as refused:
            return ToolOutcome.no_effect_failure(model_result=getattr(refused,"model_reason",_REFUSED))
        return ToolOutcome.success(model_result=result)

    result=[]
    for name,model,callback in (("ws_write",_WriteInput,write),("ws_edit",EditInput,edit)):
        # A response holding a write runs its calls in order, so a read beside it sees it (dispatch/native.py)
        callback._agentogami_ordered_writer=True
        spec=ToolSpec(name=name,version="1",input_model=model,effect=EffectClass.WRITE_IDEMPOTENT,
            scopes=("tasks.write",),approval=ApprovalNever(),resolve_resource=_resource,
            resolve_preconditions=_conditions,idempotency_window_s=idempotency_window_s)
        result.append(ToolBinding(spec=spec,fn=callback,fixtures=(TaskLostResponseFixture(spec,callback,store,workspace),)))
    for name,model,callback,approval in (("ws_read",ReadInput,read,ApprovalWhen(predicate=_sensitive)),
            ("ws_list",_ListInput,listing,ApprovalNever()),("ws_grep",GrepInput,grep,ApprovalNever()),
            ("ws_glob",GlobInput,globbing,ApprovalNever())):
        result.append(ToolBinding(spec=ToolSpec(name=name,version="1",input_model=model,effect=EffectClass.READ,
            scopes=("tasks.read",),approval=approval,untrusted=name in {"ws_read","ws_grep"},
            # A ws_read page fits its own result bound, so it is never saved as an artifact
            **({"max_result_tokens":READ_RESULT_TOKENS} if name=="ws_read" else {})),fn=callback))
    return tuple(result)

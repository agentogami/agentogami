"""04.48: trusted persisted evidence of what the run last saw of a file, and immutable edit preparation.

Hermes file_tools_read_tracking/_stale_overwrite_blocker, adapted to immutable
workspace rows. No model-provided hash or claimed read is an authority source.
No read is required before a write or an edit (an edit's exact `old` match, and a
write's optional base_hash, are their own guards, as Hermes' patch and Claude Code's edit
of an unread file are); what stays is the refusal of a file that changed since this run
last read or wrote it, which only another writer (a task member, run_code) can cause.
"""
import hashlib
import json

from sqlalchemy import or_, select

from agentogami.capabilities.tasks.adapter import TaskRefused
from agentogami.contracts import BlobRef, GuardViolation
from agentogami.hosts.task_schema import tasks, workspaces, files
from agentogami.kernel.dispatch.spill import PERSISTED_OUTPUT_TAG
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope


def _hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(",",":"))
                          .encode("utf-8")).hexdigest()


def _base(row):
    return None if row is None else {key:row[key] for key in ("file_id","files_revision","sha256")}


OPEN_STATES = ("open", "active", "verifying")   # the task states the tasks capability's sandbox and file work run in


def chosen_task(candidates):
    """The one task a file tool takes when the call leaves `task` out: `candidates` are this conversation's open tasks as
    (task id, objective). Exactly one is it; none or several is refused with the cause, the several named."""
    if len(candidates) == 1:
        return candidates[0][0]
    if not candidates:
        raise TaskRefused("No task is open in this conversation, so there is no task to take by default: send task (the id "
                          "create_task returned; list_tasks shows yours).")
    named = "; ".join(f"{task_id} ({' '.join(str(objective or '').split())[:80]})" for task_id, objective in candidates[:5])
    more = f" and {len(candidates) - 5} more" if len(candidates) > 5 else ""
    raise TaskRefused(f"{len(candidates)} tasks are open in this conversation, so send task with the one you mean: {named}{more}.")


async def conversation_task(uow, run):
    """The task a file tool takes when the call leaves `task` out, from trusted state only: in a design conversation its
    workbench (the id its status line names; the host makes it at the first write, hosts/workbench.ensure_workbench), else the one
    open task of this person linked to this conversation (or whose own session this is). Ported in idea from hermes-agent@0a374d16
    tools/file_tools.py:_handle_read_file (the file tools take the task from their environment), with changes: a task is named by
    the call when it is not this conversation's only one."""
    from agentogami.hosts.task_schema import links
    from agentogami.hosts.workbench import designer_workspace, workbench_id_for
    workspace_id = await designer_workspace(uow, run)
    if workspace_id is not None:
        return workbench_id_for(run, workspace_id)
    linked = select(links.c.task_id).where(*in_scope(links, uow.scope), links.c.kind == "conversation",
                                           links.c.target == run.session_id)
    rows = (await uow.session.execute(select(tasks.c.task_id, tasks.c.objective).where(
        *in_scope(tasks, uow.scope), tasks.c.state.in_(OPEN_STATES),
        or_(tasks.c.task_id.in_(linked), tasks.c.task_session_id == run.session_id),
        or_(tasks.c.owner_subject_id == run.principal.subject_id, tasks.c.members.contains([run.principal.subject_id])))
        .order_by(tasks.c.task_id).limit(20))).all()
    return chosen_task([(row[0], row[1]) for row in rows])


def changed_since_seen(seen, now):
    """The one refusal of the file tools' preparation: the file changed since this run last read or wrote it."""
    return TaskRefused(f"The file changed since you last read or wrote it in this conversation (you saw files revision {seen}; "
                       f"it is now files revision {now}, written another way: run_code or another member of the task), so "
                       "this call was not applied. Read it again with ws_read and repeat the call.")


def changed_since_read():
    """The refusal when the file moved between the read and the write (B2-03)."""
    return TaskRefused("The file changed after your last full ws_read, so this call was not applied. Read it again with "
                       "ws_read and repeat the call.")


def _calls_without_task(rows):
    """Whether the run's stored messages hold a file-tool call that left `task` out (it ran on the conversation's task)."""
    for stored in rows:
        payload=stored["payload"]
        for part in payload.get("parts",[]):
            if (payload.get("kind")=="response" and part.get("part_kind")=="tool-call"
                    and part.get("tool_name") in ("ws_read","ws_write","ws_edit")):
                args=part.get("args")
                try:
                    args=json.loads(args) if isinstance(args,str) else args
                except ValueError:
                    continue
                if isinstance(args,dict) and args.get("task") is None:
                    return True
    return False


class TaskFilePreflight:
    def __init__(self, artifacts, *, authority=None):
        self.artifacts=artifacts
        # The deployment's current authority, for the workbench's staff check (RF-19 review I5); TaskPreflight fills it when
        # the caller built this preflight without it. No authority: a workbench write is refused (fails closed).
        self.authority=authority

    async def current(self,uow,run,task,path,*,locked=False):
        stmt=select(tasks).where(*in_scope(tasks,uow.scope),tasks.c.task_id==task,
            or_(tasks.c.owner_subject_id==run.principal.subject_id,
                tasks.c.members.contains([run.principal.subject_id])))
        if locked:
            stmt=stmt.with_for_update()
        if (await uow.session.execute(stmt)).first() is None:
            raise TaskRefused("There is no task with that id that you own. Use the task id create_task returned "
                              "(list_tasks shows yours).")
        state=(await uow.session.execute(select(workspaces).where(*in_scope(workspaces,uow.scope),
            workspaces.c.task_id==task))).mappings().first()
        if state is None or path not in state["manifest"]:
            return None
        row=(await uow.session.execute(select(files).where(*in_scope(files,uow.scope),
            files.c.file_id==state["manifest"][path],files.c.task_id==task,
            files.c.path==path,files.c.deleted.is_(False)))).mappings().first()
        if row is None:
            raise GuardViolation("workspace file is unavailable")
        return row

    async def messages(self,uow,run):
        return (await uow.session.execute(select(tables.messages.c.idx,tables.messages.c.payload).where(
            *in_scope(tables.messages,uow.scope),tables.messages.c.run_id==run.run_id)
            .order_by(tables.messages.c.idx))).mappings().all()

    def last_seen(self,rows,task,path,row,*,default=None):
        """The evidence of the version of `path` this run last saw: the host's own result of its latest ws_read,
        ws_write or ws_edit of the file (paired with the call, which names the task). [] when the run never saw the file, which
        needs no read now; its rows' hashes when the run saw the current version (`check` holds them unchanged); refused when
        the run saw another version, as Hermes refuses a write after an external edit
        (hermes-agent@0a374d16 tools/file_tools_write_guards.py:_stale_overwrite_blocker, _read_mtime_drifted). a call that
        left `task` out ran on this conversation's task, `default`."""
        from agentogami.capabilities.tasks.workspace import _path
        calls={}
        seen=None
        for stored in rows:
            payload=stored["payload"]
            for part in payload.get("parts",[]):
                key=part.get("tool_call_id")
                if (payload.get("kind")=="response" and part.get("part_kind")=="tool-call"
                        and part.get("tool_name") in ("ws_read","ws_write","ws_edit")):
                    args=part.get("args")
                    try:
                        args=json.loads(args) if isinstance(args,str) else args
                    except ValueError:
                        continue
                    if isinstance(args,dict) and (args.get("task") if args.get("task") is not None else default)==task:
                        calls[key]=(part["tool_name"],stored,args.get("path"))
                elif (payload.get("kind")=="request" and part.get("part_kind")=="tool-return" and key in calls
                        and part.get("tool_name")==calls[key][0]):
                    tool,call,asked=calls.pop(key)
                    result=part.get("content")
                    if tool=="ws_read" and isinstance(result,str) and result.startswith(PERSISTED_OUTPUT_TAG):
                        try:
                            if _path(asked)==path:
                                seen=None   # a read saved as an artifact names no version: no staleness is claimed after it
                        except (TypeError,ValueError):
                            pass
                        continue
                    # A write of several files is this run's own write of each of them (its result lists each one)
                    entries=(result["files"] if tool=="ws_write" and isinstance(result,dict) and "path" not in result
                             and isinstance(result.get("files"),list) else [result])
                    for entry in entries:
                        # only the host's own result counts (a spilled, refused or missing-file result names no version)
                        if not (isinstance(entry,dict) and isinstance(entry.get("path"),str)
                                and isinstance(entry.get("sha256"),str)):
                            continue
                        try:
                            if _path(entry["path"])!=path:
                                continue
                        except ValueError:
                            continue
                        seen=(entry["sha256"],entry.get("files_revision"),call,stored)
        if seen is None:
            return []
        if (seen[0],seen[1])!=(row["sha256"],row["files_revision"]):
            raise changed_since_seen(seen[1],row["files_revision"])
        return [{"idx":source["idx"],"hash":_hash(source["payload"])}
                for source in sorted((seen[2],seen[3]),key=lambda item:item["idx"])]

    async def workbench_path(self,uow,run,task,path,tool,authority):
        """RF-19: on the designer's workbench a file is written only from a design conversation of its own workspace (review
        I2: hosts/workbench.check_bound), only under work/, and never under a credential file's name (that would ask a card,
        and the workbench has none). Every other task keeps its own rules."""
        from agentogami.capabilities.tasks.coding_files import sensitive_path
        from agentogami.capabilities.tasks.workbench import WORK_DIR_REFUSAL, in_work_dir, is_workbench
        row=(await uow.session.execute(select(tasks).where(*in_scope(tasks,uow.scope),
            tasks.c.task_id==task))).mappings().first()
        if row is None or not is_workbench(dict(row)):
            return False
        from agentogami.hosts.workbench import check_bound
        await check_bound(uow,run,dict(row),tool,authority=authority)
        if not in_work_dir(path):
            raise TaskRefused(WORK_DIR_REFUSAL)
        from agentogami.hosts.workbench_inputs import INPUTS_REFUSAL, in_inputs
        if in_inputs(path):
            raise TaskRefused(INPUTS_REFUSAL)   # The client's uploads, read-only; never written or replaced from here
        from agentogami.hosts.try_files import TRIES_REFUSAL, in_tries
        if in_tries(path):
            raise TaskRefused(TRIES_REFUSAL)    # The host's try transcripts, read-only; never written or replaced from here
        if sensitive_path(path):
            raise TaskRefused("On the workbench a file is never written under a credential file's name (.env, auth.json, "
                              "credentials and the like): name it for what it holds, for example work/settings-example.txt.")
        return True

    async def prepare(self,uow,run,args,tool):
        from agentogami.capabilities.tasks.coding_files import sensitive_path
        from agentogami.capabilities.tasks.workspace import WorkspaceRefused, _path, several_refused
        if args.get("task") is None:   # This conversation's task, from trusted state; the preconditions name it
            args={**args,"task":await conversation_task(uow,run)}
        task=args["task"]
        seen={}
        if tool=="ws_write" and args.get("files") is not None:
            # Every file is prepared as the single form prepares one; one refused file refuses the call, and the refusal
            # names each refused file and its cause (nothing is written: the write is one files revision, after these checks)
            entries,problems,bench=[],[],False
            for item in args["files"]:
                path=_path(item["path"])
                try:
                    entry,bench=await self._one(uow,run,task,path,item,tool,seen)
                except (TaskRefused,WorkspaceRefused) as refused:
                    problems.append(f"{path}: {getattr(refused,'model_reason',str(refused))}")
                    continue
                if "rpc_read_sources" in entry:
                    raise GuardViolation("run_code's file bridge writes one file per call")
                entries.append(entry)
            if problems:
                raise TaskRefused(several_refused(problems,len(args["files"])))
            if bench:
                from agentogami.hosts.workbench import check_room
                await check_room(uow,task,tool,replacing=[entry["path"] for entry in entries],
                                 adding=sum(len(entry["result_content"].encode("utf-8")) for entry in entries))
            return {"task_id":task,"files":entries,"requires_approval":any(sensitive_path(entry["path"]) for entry in entries)}
        path=_path(args["path"])
        entry,bench=await self._one(uow,run,task,path,args,tool,seen)
        if bench:
            from agentogami.hosts.workbench import check_room
            await check_room(uow,task,tool,replacing=path,adding=len(entry["result_content"].encode("utf-8")))   # RF-19 review I3
        return {"task_id":task,**entry,"requires_approval":sensitive_path(path)}

    async def _one(self,uow,run,task,path,args,tool,seen):
        """(the prepared facts of one file of a ws_write or ws_edit, whether the task is the designer's workbench). `seen` keeps the
        run's stored messages once for every file of a call."""
        from agentogami.capabilities.tasks.file_text import apply_edits_async
        from agentogami.capabilities.tasks.workspace import _content
        bench=await self.workbench_path(uow,run,task,path,tool,self.authority)
        row=await self.current(uow,run,task,path)
        sources=[]
        rpc_sources=None
        if row is not None:
            ref=BlobRef(name=row["blob_name"],sha256=row["sha256"],size=row["size"])
            raw=await self.artifacts.open(ref)
            if b"\0" in raw:
                raise TaskRefused("That file is binary, not text: ws_read can only identify it, and ws_edit and ws_write "
                                  "work on text files.")
            content=raw.decode("utf-8")
            from agentogami.kernel.dispatch.code_bridge import workspace_reads
            rpc_sources=await workspace_reads(uow,run,task,path,row,content)
            if rpc_sources is None:
                if "rows" not in seen:
                    seen["rows"]=await self.messages(uow,run)
                    seen["default"]=None
                    if _calls_without_task(seen["rows"]):
                        try:
                            seen["default"]=await conversation_task(uow,run)
                        except TaskRefused:
                            pass   # no single task now: what an earlier call without task saw cannot be placed
                sources=self.last_seen(seen["rows"],task,path,row,default=seen["default"])
        elif tool=="ws_edit":
            raise TaskRefused("ws_edit: that file does not exist in the task workspace. Check the path with ws_list, or "
                              "create the file with ws_write.")
        if tool=="ws_edit":
            # W8: one old/new pair, or several in order, all or nothing (`edits`).
            edits=[(item["old"],item["new"],item.get("replace_all",False)) for item in args["edits"]] if args.get("edits") else [
                (args["old"],args["new"],args.get("replace_all",False))]
            result=await apply_edits_async(content,edits)
        else:
            # Writing an existing file replaces it (the result says what it replaced); base_hash is the caller's own
            # optional check
            base_hash=args.get("base_hash")
            if base_hash is not None and base_hash!=(None if row is None else row["sha256"]):
                raise TaskRefused("ws_write: base_hash is not the file's current sha256, so nothing was written. "
                                  + (f"Its current sha256 is {row['sha256']}; or leave base_hash out to replace the file."
                                     if row is not None else "The file does not exist yet: leave base_hash out."))
            result=args["content"]
        data=_content(result)  # refuse secrets formed by otherwise safe fragments BEFORE admission
        replaced=({"replaced_lines":len(content.splitlines())} if tool=="ws_write" and row is not None else {})
        return {"path":path,"base":_base(row),"read_sources":sources,**replaced,
            **({} if rpc_sources is None else {'rpc_read_sources':rpc_sources}),
            "result_content":result,"result_sha256":hashlib.sha256(data).hexdigest()},bench

    async def check(self,uow,run,prepared,key):
        from agentogami.capabilities.tasks.adapter import plain
        from agentogami.capabilities.tasks.workspace import _fingerprint, _content
        facts=plain(prepared.preconditions)
        task=facts["task_id"]
        entries=facts["files"] if "files" in facts else [facts]   # Every file of a call of several, else the one
        paths=[entry["path"] for entry in entries]
        for path in paths:
            bench=await self.workbench_path(uow,run,task,path,prepared.tool,self.authority)
        # This ownership root lock is held until this SAME UoW metadata COMMIT.
        # Include per-file immutable identity/revision to reject A→B→A races.
        rows={path:await self.current(uow,run,task,path,locked=True) for path in paths}
        data={}
        for entry in entries:
            data[entry["path"]]=_content(entry["result_content"])
            if hashlib.sha256(data[entry["path"]]).hexdigest()!=entry["result_sha256"]:
                raise GuardViolation("workspace prepared result changed")
        prior=(await uow.session.execute(select(files).where(*in_scope(files,uow.scope),
            files.c.task_id==task,files.c.path==paths[0],files.c.write_key==key))).mappings().first()
        bases={entry["path"]:None if entry["base"] is None else entry["base"]["sha256"] for entry in entries}
        if prior is not None:
            if prior["write_fingerprint"]!=_fingerprint(task,{path:(data[path],bases[path]) for path in paths}):
                raise GuardViolation("workspace receipt binding changed")
            return
        # Completion owns this same task lock through COMMIT. Recheck after
        # waiting, while retaining immutable receipt replay above and all reads.
        state=(await uow.session.execute(select(tasks.c.state).where(*in_scope(tasks,uow.scope),
            tasks.c.task_id==task))).scalar_one()
        if state=="done":
            raise GuardViolation("completed task workspace is immutable")
        if bench:   # RF-19 review I3: again under the task lock (a lost-response replay returned above, before this)
            from agentogami.hosts.workbench import check_room
            await check_room(uow,task,prepared.tool,replacing=paths if "files" in facts else paths[0],
                             adding=sum(len(value) for value in data.values()))
        if any(_base(rows[entry["path"]])!=entry["base"] for entry in entries):
            raise changed_since_read()
        if 'rpc_read_sources' in facts:
            row,path=rows[paths[0]],paths[0]
            from agentogami.kernel.dispatch.code_bridge import workspace_reads
            raw=await self.artifacts.open(BlobRef(name=row['blob_name'],sha256=row['sha256'],size=row['size']))
            actual=await workspace_reads(uow,run,task,path,row,raw.decode('utf-8'))
            # [] is the script never having seen the file, which needs no read ('s rule for the bridge)
            if actual is None or actual!=facts['rpc_read_sources'] or facts['read_sources']:
                raise GuardViolation('workspace RPC read evidence changed')
            return
        # An existing file may be written by a run that never saw it; what the run did see stays as it was
        sources={source["idx"]:source["hash"] for entry in entries for source in entry["read_sources"]}
        actual={entry["idx"]:_hash(entry["payload"]) for entry in await self.messages(uow,run)
                if entry["idx"] in sources}
        if actual!=sources:
            raise GuardViolation("workspace read evidence changed")

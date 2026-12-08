"""The agent folder `load_agent` reads from the designer's own workbench, read only.

The folder (`work/agent/`: agent.yaml, instructions.md, tools/*.py, access.yaml) is the brain's working copy of the agent. It is
never a platform fact here: `load_agent` hands its text to the designer's destination, where it becomes the typed draft only through
the batch path every design change takes (the client's-words checks, `apply_ops`, the deployment's validation), and the draft is
built only on the client's build card. This module reads the same rows `project_files.work_files` lists (the workbench task the
host derives for this person and workspace, owned by them), and the blobs through the artifact store; it writes nothing.
"""
from __future__ import annotations

# NET-NEW (docs/REFERENCE-PARAMETERS.md): what load_agent reads of one folder. Only the files the format names are read, so a
# large tests/ folder or an upload under work/ costs nothing here; 64 files and 1 MiB hold a folder of tools at the scaffold's own
# limit of 64 KiB a file several times over.
FOLDER_FILES = 64
FOLDER_BYTES = 1_048_576


def work_folder(units, kernel_of, identity, workspace_id, *, wanted):
    """An async reader: (path) -> {'task': the workbench id, 'files': {path under `path`: text} or None when none is there,
    'skipped': [(path, why)]}. `wanted(relative path)` says which files the folder format names."""
    async def read(path):
        from sqlalchemy import select
        from agentogami.capabilities.tasks.workbench import workbench_task_id
        from agentogami.contracts import BlobRef, GuardViolation
        from agentogami.hosts.task_schema import files, tasks, workspaces
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.state.repositories import in_scope
        principal = identity.principal
        task_id = workbench_task_id(principal.client_id, principal.tenant_id, principal.subject_id, workspace_id)
        prefix = path.rstrip('/') + '/'
        async with units(scope_of(principal)) as uow:
            held = (await uow.session.execute(select(tasks.c.task_id).where(*in_scope(tasks, uow.scope),
                tasks.c.task_id == task_id, tasks.c.owner_subject_id == principal.subject_id))).scalar_one_or_none()
            manifest = {} if held is None else (await uow.session.execute(select(workspaces.c.manifest).where(
                *in_scope(workspaces, uow.scope), workspaces.c.task_id == task_id))).scalar_one_or_none() or {}
            chosen = {file_id: name[len(prefix):] for name, file_id in manifest.items()
                      if isinstance(name, str) and name.startswith(prefix) and wanted(name[len(prefix):])}
            rows = [] if not chosen else (await uow.session.execute(select(files.c.file_id, files.c.blob_name, files.c.sha256,
                files.c.size).where(*in_scope(files, uow.scope), files.c.task_id == task_id,
                files.c.file_id.in_(sorted(chosen)), files.c.deleted.is_(False)))).all()
        kernel = kernel_of() if callable(kernel_of) else None
        if rows and kernel is None:
            raise GuardViolation('the agent folder cannot be read on this host')
        found, skipped, total = {}, [], 0
        for row in sorted(rows, key=lambda item: chosen[item.file_id]):
            relative = chosen[row.file_id]
            if len(found) >= FOLDER_FILES or total + int(row.size) > FOLDER_BYTES:
                skipped.append((relative, f'the folder is read up to {FOLDER_FILES} files and {FOLDER_BYTES:,} bytes'))
                continue
            data = await kernel.host.artifacts.open(BlobRef(name=row.blob_name, sha256=row.sha256, size=row.size))
            try:
                found[relative] = data.decode('utf-8')
                total += int(row.size)
            except UnicodeError:
                skipped.append((relative, 'it is not UTF-8 text'))
        return {'task': task_id, 'files': found or None, 'skipped': skipped}
    return read


async def workbench_digest(units, principal, workspace_id) -> str:
    """What the designer's workbench holds now, as 16 hex characters of the sorted (path, sha256) of its current
    files; '' when it holds none. The brain guard keys the exact call of a tool whose result depends on the workbench's content
    (load_agent, try_agent, run_exam) on it, so an edit lifts a repeat refusal and an unchanged retry is still caught. A file
    written again with the same bytes does not move it. Read only, the person's own workbench, as `work_folder` reads it."""
    import hashlib
    import json
    from sqlalchemy import select
    from agentogami.capabilities.tasks.workbench import workbench_task_id
    from agentogami.hosts.task_schema import files, tasks, workspaces
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state.repositories import in_scope
    task_id = workbench_task_id(principal.client_id, principal.tenant_id, principal.subject_id, workspace_id)
    async with units(scope_of(principal)) as uow:
        held = (await uow.session.execute(select(tasks.c.task_id).where(*in_scope(tasks, uow.scope), tasks.c.task_id == task_id,
            tasks.c.owner_subject_id == principal.subject_id))).scalar_one_or_none()
        manifest = {} if held is None else (await uow.session.execute(select(workspaces.c.manifest).where(
            *in_scope(workspaces, uow.scope), workspaces.c.task_id == task_id))).scalar_one_or_none() or {}
        ids = sorted(file_id for file_id in manifest.values() if isinstance(file_id, str))
        rows = [] if not ids else (await uow.session.execute(select(files.c.path, files.c.sha256).where(
            *in_scope(files, uow.scope), files.c.task_id == task_id, files.c.file_id.in_(ids),
            files.c.deleted.is_(False)))).all()
    if not rows:
        return ''
    pairs = sorted([str(row.path), str(row.sha256)] for row in rows)
    return hashlib.sha256(json.dumps(pairs, separators=(',', ':')).encode('utf-8')).hexdigest()[:16]

"""04.95: register owned quality tables through the existing 04.40 port."""
from agentogami.capabilities.quality.tables import drafts, versions, workspaces
from agentogami.kernel.state.namespaces import StoreTable


def quality_tables():
    return {
        'workspaces':StoreTable(workspaces,'workspace_id',owner='owner_subject_id'),
        'drafts':StoreTable(drafts,'draft_key',root='workspaces',root_key='workspace_id',immutable=('draft_id',)),
        'versions':StoreTable(versions,'version_key',root='workspaces',root_key='workspace_id',
            immutable=('version_id','kind','payload','sha256','approval_id','op_id')),
    }

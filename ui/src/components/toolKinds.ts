import { BookOpen, Database, FileText, FlaskConical, Globe, GitPullRequest, ListChecks, PenLine, PencilRuler, Search, SquareTerminal, Users, Wrench, type LucideIcon } from 'lucide-react';

// brand.md §15.5 (Studio addition): what KIND of work a step is, one icon each, drawn inside the step's round mark in RunActivity.
// Every tool with a `tool.<name>.doing` message must map to a kind other than 'other'; ui/scripts/tool-kinds.test.mjs enforces it,
// so a new tool picks its kind when it gets its words. Anything else (MCP tools included) is 'other'.
export type Kind = 'search' | 'web' | 'read' | 'write' | 'code' | 'data' | 'knowledge' | 'test' | 'design' | 'task' | 'delegate' | 'ship' | 'other';

export const KINDS: readonly Kind[] = ['search', 'web', 'read', 'write', 'code', 'data', 'knowledge', 'test', 'design', 'task', 'delegate', 'ship', 'other'];

export const KIND_ICONS: Record<Kind, LucideIcon> = {
  search: Search, web: Globe, read: FileText, write: PenLine, code: SquareTerminal, data: Database, knowledge: BookOpen,
  test: FlaskConical, design: PencilRuler, task: ListChecks, delegate: Users, ship: GitPullRequest, other: Wrench,
};

const BY_NAME: Record<string, Kind> = {
  // search
  research_search: 'search', session_search: 'search', skill_search: 'search', web_search: 'search',
  search_artifact: 'search', search_attachments: 'search', search_files: 'search', search_knowledge: 'search', search_sessions: 'search',
  find_mentions: 'search',
  // web
  browser_navigate: 'web', web_extract: 'web', learn_business_from_website: 'web', get_page_selection: 'web', suggest_pages: 'web',
  // read
  context_read: 'read', fetch_passage: 'read', get_outline: 'read', list_knowledge: 'read', read_around: 'read', read_pages: 'read', read_section: 'read', reference_document: 'read', skill_view: 'read', skills_list: 'read', todo_list: 'read', list_tasks: 'read',
  read_artifact: 'read', read_attachment: 'read', read_file: 'read', ws_list: 'read', ws_read: 'read',
  // write
  edit_candidate: 'write', patch: 'write', skill_manage: 'write', todo_write: 'write', update_briefing: 'write', update_knowledge_map: 'write', update_lessons: 'write', write_adr: 'write', write_file: 'write', ws_write: 'write',
  // code
  execute_code: 'code', install_packages: 'code', run_code: 'code', run_in_sandbox: 'code', terminal: 'code',
  // data
  introspect_database: 'data', propose_named_query: 'data', sql_explore: 'data',
  // knowledge
  get_sample_world: 'knowledge', ingest_document: 'knowledge', ingest_pages: 'knowledge', memory: 'knowledge',
  // test (quality-set tools included)
  approve_quality_set: 'test', stage_quality_set: 'test', transition_quality_case: 'test', ask_critic: 'test', check_spec: 'test', eval_run: 'test',
  review_feedback: 'test', run_agent_test: 'test', test_connection: 'test', test_scaffold: 'test', verify_task: 'test',
  // design
  approve_scaffold_tool: 'design', build_agent: 'design', design_decision: 'design', improvement_step: 'design', record_connection_need: 'design', record_needs: 'design',
  // task
  attach_task: 'task', create_task: 'task', list_schedules: 'task', read_task: 'task', record_weekly_check: 'task', revise_task: 'task', set_auto_resume: 'task', set_task_state: 'task', update_checklist: 'task',
  // delegate, ship
  delegate_task: 'delegate', invoke_skill: 'delegate', open_pr: 'ship',
};

// Prefix rules come after the exact names, so `propose_named_query` stays data and `read_task` stays a task step.
const BY_PREFIX: readonly (readonly [string, Kind])[] = [['propose_', 'design'], ['search_', 'search'], ['read_', 'read'], ['list_', 'read'], ['write_', 'write']];

export function toolKind(name: string): Kind {
  const exact = Object.hasOwn(BY_NAME, name) ? BY_NAME[name] : undefined;
  if (exact) return exact;
  return BY_PREFIX.find(([prefix]) => name.startsWith(prefix))?.[1] ?? 'other';
}

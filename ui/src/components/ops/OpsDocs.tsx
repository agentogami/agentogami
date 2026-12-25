import { FileText, PenLine, ShieldCheck } from 'lucide-react';
import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { ApiFixError, subscribe } from "../../api/client";
import type { ProjectView } from "../../api/generated";
import { workspaceFilesClient } from "../../api/workspaceFilesClient";
import { lineDiff } from "../lineDiff";
import { StreamingMarkdown } from "../ui/StreamingMarkdown";
import { Button, SegmentedControl } from "../ui/primitives";
import { ErrBox, Group } from "./common";

/** 05.27 Files tab (Advanced). The documents below are shown rendered, as source, and, once one has
 * changed while this page is open (the brain wrote it, or an edit was saved), as a line diff against the copy this page
 * showed before. The copy the page last showed is kept per document for the life of the page; nothing is stored.
 *
 * Documents on the stage (Design C3 plate 09; PLATFORM-CONTRACTS §2):
 * the workspace files, always current, opened here — never a modal. Editing
 * one IS a requirement change: the engine cascades dirty flags and your
 * designer shows the design impact before anything applies. */

const DOCS: { path: string; title: string; sub: string; editable: boolean }[] = [
  // RF-22: the project record comes first. It is derived by the host on every read and is never edited here.
  {
    path: "PROJECT.md",
    title: "PROJECT.md",
    sub: "the project record: what the platform recorded, and the Brain's plan and reasons",
    editable: false,
  },
  {
    path: "needs/user-needs.md",
    title: "user-needs.md",
    sub: "your requirements — the live design traces to this file",
    editable: true,
  },
  {
    path: "design/system-prompt.md",
    title: "system-prompt.md",
    sub: "the agent's instructions, in full",
    editable: true,
  },
  {
    path: "decision-log.md",
    title: "decision-log.md",
    sub: "every design decision, with its why, in order",
    editable: false,
  },
  {
    path: "design/proposed-spec.json",
    title: "design-spec.json",
    sub: "what runs, exactly",
    editable: false,
  },
];

/** The Brain sometimes writes a need's own label again into its text ("- [S1] S1: ..."), and the note already carries [S1]: the
 * rendered view says it once, by the host's rule (brain/records.py `_LABEL`). Source and the editor keep the file as it is. */
const labelledOnce = (text: string) => text.replace(/^(\s*-\s*\[S\d+\]\s*)S\d+\s*[:：.)\-–—]\s*(?=\S)/gim, "$1");

/** One read per document, shared by the list and the page that shows it (one key). */
const fileQuery = (wsId: string, path: string) => ({ queryKey: ["file", wsId, path], queryFn: () => workspaceFilesClient.read(wsId, path), retry: false });

const history = new Map<string, { last: string; before: string | null }>();

export function OpsDocs({ wsId }: { wsId: string }) {
  const qc = useQueryClient();
  const [open, setOpen] = useState(DOCS[0].path);
  // A file the brain (or another tab) writes arrives as a file_changed event: read it again so a change shows. RF-22: a build or
  // a restore (spec_current_changed), a decision that sets a gate (gate_update) and a legacy stored report (eval_report) change
  // PROJECT.md's platform part, so they refresh it too. A Deliver click and a kernel self-test that finishes send no workspace
  // event: the panel shows them on the next of these events or when the tab is opened again.
  useEffect(() => subscribe(`/api/workspaces/${encodeURIComponent(wsId)}/events`,
    ["file_changed", "spec_current_changed", "gate_update", "eval_report"],
    () => { void qc.invalidateQueries({ queryKey: ["file", wsId] }); }), [wsId, qc]);
  // An agent designed in the conversation keeps no copy of its instructions or design as files, so the list names only the files that
  // are there. One that could not be read stays: its page says so.
  const files = useQueries({ queries: DOCS.slice(1).map((d) => fileQuery(wsId, d.path)) });
  const listed = DOCS.filter((_, index) => index === 0 || (files[index - 1].isFetched && files[index - 1].data?.content !== null));
  const doc = listed.find((d) => d.path === open) ?? DOCS[0];
  return (
    <div className="ops-stack">
      <div className="ops-row">
        {listed.map((d) => (
          <button
            key={d.path}
            aria-pressed={doc.path === d.path}
            onClick={() => setOpen(d.path)}
            className="ops-doc-pick"
          >
            <span className="mono ops-doc-pick-title"><FileText aria-hidden="true" /> {d.title}</span>
            <span className="ops-doc-pick-sub">{d.sub}</span>
          </button>
        ))}
      </div>
      {doc.path === "PROJECT.md" ? <ProjectRecord wsId={wsId} /> : <DocViewer key={doc.path} wsId={wsId} doc={doc} />}
    </div>
  );
}

function DocViewer({
  wsId,
  doc,
}: {
  wsId: string;
  doc: (typeof DOCS)[number];
}) {
  const qc = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);

  const file = useQuery(fileQuery(wsId, doc.path));
  const save = useMutation({
    mutationFn: () => workspaceFilesClient.write(wsId, doc.path, draft),
    onSuccess: () => {
      setEditing(false);
      setSaved(true);
      setError("");
      qc.invalidateQueries({ queryKey: ["file", wsId, doc.path] });
      qc.invalidateQueries({ queryKey: ["ws-status", wsId] }); // dirty flags
    },
    onError: (e) => setError(e instanceof ApiFixError ? e.message : String(e)),
  });

  const key = `${wsId}:${doc.path}`;
  const markdown = doc.path.endsWith(".md");
  const [view, setView] = useState<"rendered" | "source" | "changes">(markdown ? "rendered" : "source");
  const [before, setBefore] = useState<string | null>(() => history.get(key)?.before ?? null);
  const content = file.data?.content ?? undefined;
  useEffect(() => {
    if (content === undefined) return;
    const known = history.get(key);
    if (!known) history.set(key, { last: content, before: null });
    else if (known.last !== content) { history.set(key, { last: content, before: known.last }); setBefore(known.last); }
  }, [content, key]);

  return (
    <Group
      title={doc.title}
      right={
        doc.editable && content !== undefined && !editing ? (
          <Button
            variant="quiet"
            onClick={() => {
              setDraft(content);
              setEditing(true);
              setSaved(false);
            }}
          >
            edit — an edit is a requirement change
          </Button>
        ) : undefined
      }
    >
      {file.error && <ErrBox text={`${doc.title} could not be read: ${file.error instanceof ApiFixError ? file.error.message : String(file.error)}. Reload the page to try again.`} />}
      {content !== undefined && !editing && (
        <SegmentedControl label="How to show this document" value={view} onChange={setView}
          options={(["rendered", "source", "changes"] as const).filter((choice) => choice !== "changes" || before !== null)
            .filter((choice) => choice !== "rendered" || markdown)
            .map((choice) => ({ value: choice, label: choice === "rendered" ? "Rendered" : choice === "source" ? "Source" : "Changes" }))} />
      )}
      {content !== undefined && !editing && view === "rendered" && markdown && (
        <div aria-label={`${doc.title} rendered`} className="ops-pre ops-pre--tall">
          <StreamingMarkdown text={doc.path === "needs/user-needs.md" ? labelledOnce(content) : content} />
        </div>
      )}
      {content !== undefined && !editing && view === "changes" && before !== null && (
        <DocChanges before={before} after={content} />
      )}
      {content !== undefined && !editing && view === "source" && (
        <pre className="mono ops-pre ops-pre--tall">
          {content}
        </pre>
      )}
      {editing && (
        <>
          <textarea
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            aria-label={`Edit ${doc.title}`}
            className="mono ops-textarea"
          />
          <div className="ops-row">
            <Button variant="primary" onClick={() => save.mutate()} disabled={save.isPending}>
              Save my edit
            </Button>
            <Button onClick={() => setEditing(false)}>
              Discard
            </Button>
            <span className="ops-note">
              Nothing applies on save — the Brain shows the design impact
              first, and only your confirmation builds.
            </span>
          </div>
        </>
      )}
      {saved && (
        <div className="ops-callout">
          Saved — this is a requirement change. Ask the Brain to
          re-resolve the design; you'll see the version-to-version impact
          before anything applies.{" "}
          <Link to={`/workspaces/${wsId}/studio`} className="ops-link">
            Open the Studio →
          </Link>
        </div>
      )}
      <ErrBox text={error} />
    </Group>
  );
}

/** What changed since this page last showed the document: added lines marked +, removed lines marked -. */
function DocChanges({ before, after }: { before: string; after: string }) {
  const lines = lineDiff(before, after);
  if (lines === null) return <p className="ops-sm">This document is too large to compare here.</p>;
  return (
    <pre aria-label="Changes since this page last showed the document"
      className="mono ops-pre ops-pre--tall">
      {lines.map((line, index) => (
        <span key={index} data-diff={line.kind}
          className={`block ${line.kind === "added" ? "ops-diff-added" : line.kind === "removed" ? "ops-diff-removed" : ""}`}>
          {line.kind === "added" ? "+ " : line.kind === "removed" ? "- " : "  "}{line.text}
        </span>
      ))}
    </pre>
  );
}

/** RF-22 (review finding B8): PROJECT.md drawn as its two parts. The platform's part comes from the host's engine records; the
 * designer's part is the brain's own notes (update_project) and the earlier note files, labelled as not checked. The record is
 * read-only here: a correction goes through the conversation. The designer's text keeps its own direction (dir="auto"), so a
 * Persian note reads right to left inside this English Advanced tab. */
function ProjectRecord({ wsId }: { wsId: string }) {
  const record = useQuery({
    queryKey: ["file", wsId, "PROJECT.md"],
    queryFn: () => workspaceFilesClient.project(wsId),
    retry: false,
  });
  const [view, setView] = useState<"parts" | "source">("parts");
  return (
    <Group title="PROJECT.md">
      {record.isPending && <p className="ops-empty" role="status">Reading the project record…</p>}
      {record.error && <ErrBox text={`The project record could not be read: ${record.error instanceof ApiFixError ? record.error.message : String(record.error)}. Reload the page to try again.`} />}
      {record.data && (
        <>
          <SegmentedControl label="How to show the project record" value={view} onChange={setView}
            options={[{ value: "parts", label: "Parts" }, { value: "source", label: "Source" }]} />
          {view === "source"
            ? <pre aria-label="PROJECT.md source" dir="auto" className="mono ops-pre ops-pre--tall">{record.data.markdown}</pre>
            : <ProjectParts data={record.data} />}
        </>
      )}
    </Group>
  );
}

function ProjectParts({ data }: { data: ProjectView }) {
  const { platform, designer } = data;
  const facts: [string, string][] = [
    // RF-22 review finding 2: S1 is the Brain's (or the client's) wording; the fact is only its confirmation.
    ["Purpose (S1, as the Brain recorded it)", platform.purpose ? `“${platform.purpose}” · ${platform.purpose_confirmed_at
      ? `confirmed by the client ${platform.purpose_confirmed_at.slice(0, 10)}` : "not yet confirmed by the client"}` : "not recorded yet"],
    ["Current build", platform.build === null ? "none yet"
      : `v${platform.build}${platform.build_approved_at ? ` (approved ${platform.build_approved_at.slice(0, 10)})` : ""}`],
    ["Self-test", platform.self_test ?? "none of the current build yet"],
    ["Live", platform.live],
  ];
  const earlier: [string, string | null][] = [["Earlier decisions (decision-log.md)", designer.earlier_decisions],
    ["Earlier briefing (progress-briefing.md)", designer.earlier_briefing]];
  return (
    <div className="ops-project">
      <section aria-label="Recorded by the platform" className="ops-project-part ops-project-part--platform">
        <header className="ops-project-head">
          <ShieldCheck aria-hidden="true" strokeWidth={1.75} />
          <span className="ops-project-title">Recorded by the platform</span>
          <span className="ops-note">From its own records. The Brain cannot edit this part.</span>
        </header>
        <dl className="ops-project-facts">
          {facts.map(([label, value]) => (
            <div key={label} className="ops-project-fact"><dt>{label}</dt><dd dir="auto">{value}</dd></div>
          ))}
        </dl>
        <h4 className="ops-project-sub">Timeline</h4>
        {platform.timeline.length === 0
          ? <p className="ops-note">Nothing recorded yet.</p>
          : (
            <ol aria-label="Platform timeline" className="ops-project-timeline">
              {platform.timeline_hidden > 0 && <li className="ops-note">{platform.timeline_hidden} earlier events are on the Activity tab.</li>}
              {platform.timeline.map((fact) => (
                <li key={`${fact.kind}:${fact.ref}:${fact.at}`}>
                  <time dateTime={fact.at} className="mono nums ops-xs">{fact.at.slice(0, 16).replace("T", " ")}</time>
                  <span>{fact.text}</span>
                  <span className="mono ops-ref">{fact.ref}</span>
                </li>
              ))}
            </ol>
          )}
      </section>
      <section aria-label="Written by the Brain" className="ops-project-part ops-project-part--designer">
        <header className="ops-project-head">
          <PenLine aria-hidden="true" strokeWidth={1.75} />
          <span className="ops-project-title ops-project-title--designer">Written by the Brain</span>
          <span className="ops-note">Reasoning and plans, not checked by the platform.</span>
        </header>
        {designer.unreadable && <p className="ops-note">The Brain's notes could not be read, so they are not shown.</p>}
        <h4 className="ops-project-sub">Now and next</h4>
        {designer.now
          ? <div dir="auto" className="ops-project-text"><StreamingMarkdown text={designer.now} /></div>
          : <p className="ops-note">Nothing written yet.</p>}
        <h4 className="ops-project-sub">Why</h4>
        {designer.why.length === 0
          ? <p className="ops-note">No decisions written yet.</p>
          : (
            <ul aria-label="Brain decisions" className="ops-project-why">
              {designer.why.map((entry) => (
                <li key={entry.id}>
                  <span className="mono ops-xs">{entry.id}</span>{" "}
                  <span className="ops-project-kind">{entry.kind === "you-said" ? "you said" : "Brain added"}{entry.traces_to ? ` · ${entry.traces_to}` : ""}</span>{" "}
                  <span dir="auto">{entry.text}</span>
                </li>
              ))}
            </ul>
          )}
        {earlier.filter(([, text]) => text && text.trim()).map(([label, text]) => (
          <details key={label} className="ops-project-earlier">
            <summary>{label}</summary>
            <pre dir="auto" className="mono ops-pre ops-pre--tall">{text}</pre>
          </details>
        ))}
      </section>
    </div>
  );
}

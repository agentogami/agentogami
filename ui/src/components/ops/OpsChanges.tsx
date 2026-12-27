import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api, ApiFixError, requestJson } from "../../api/client";
import type { LiveView } from "../../api/goLiveClient";
import { useApiAuthRevision } from "../../hooks/useApiAuthRevision";
import type { CurrentSpec, SpecDiff, SpecDiffIds } from "../../api/generated";
import { readImprovementHistory, type ImprovementHistory } from "../../api/improvementClient";
import { Button } from "../ui/primitives";
import { useLiveView } from "../LivePanel";
import { LiveReason } from "../LiveReason";
import { SwitchNote } from "../SwitchNote";
import { useAgentNext } from "../StatusStrip";
import { saidWith, testCount } from "../nextStep";
import { Chip, ErrBox, Group } from "./common";
import { ClampedText } from "../ClampedText";
import { useText, type MessageKey } from "../../i18n";
import { withParts } from "../ui/withParts";
import { useHostText, useNumber } from "../hostPhrases";
import "../../chat/bidi.css";

/** HE fix plan F12 (pack b14 persistence_recovery R3): what a rollback leaves as it is
 * now, in words. The conversation has its own line. */
const NOT_RESTORED = ["workspace_files", "memory", "knowledge_base", "outside_effects"];

/** Whether the current version is the one that is live: the status line's own rule (a newer or a returned-to version may be current while
 * another one serves, and a stand-in model is a test). A server that starts no agents answers `live` only for the current version. */
const isVersionLive = (view: LiveView) => (view.status === "live" || view.again === true) && !view.local && (view.current || !view.configured);

/** Where the current version stands, for the words around a return: it is live, the server is putting it live, another version serves, the
 * agent is stopped, or nothing serves. Null when this server cannot say (it starts no agents, or a stand-in model answers). */
function placeOf(view: LiveView): "live" | "starting" | "other" | "stopped" | "notLive" | null {
  if (!view.configured || view.local) return null;
  if (isVersionLive(view)) return "live";
  if (view.current && (view.status === "starting" || view.status === "waiting")) return "starting";
  if (view.status === "live" || view.still_serving) return "other";
  return view.status === "stopped" || view.status === "stopping" ? "stopped" : "notLive";
}

/** Sprint-5 production-change flow (PLATFORM-CONTRACTS §6; Design C2 plate 05
 * grammar: LIVE → DRAFT chips, what-changes groups, "one-click return").
 * Diffs are engine-written artifacts (§6.4) rendered verbatim.
 *
 * Rollback makes v{N} the current design again; it serves at once only when the agent is live and v{N} was live
 * before (hosts/golive.py `after_restore`), a stopped agent stays stopped: the engine verifies (card-graph drift, tools, vault,
 * busy run), records the authorizing user event, rebuilds from the frozen
 * version, and retires the superseded agent (its transcript stays readable).
 * The guided flow is still two-step here — arm, then a consequence-explicit
 * confirm — per the red-team ruling that "one-click return" is a promise
 * about the flow, not about skipping the safety machinery. */
export function OpsChanges({ wsId, onAsk }: { wsId: string; onAsk?: (request: string) => void }) {
  const t = useText();
  const num = useNumber();
  const host = useHostText();
  const qc = useQueryClient();
  const revision = useApiAuthRevision();
  const [error, setError] = useState("");
  const [rolled, setRolled] = useState<{
    to: number;
    agentId: string;
    oldAgentId?: string | null;
    notRestored: string[];
    conversation?: string;
    atOnce: string[];
  } | null>(null);
  /** the version the checks refused to return to: the advice in the refusal then has its button */
  const [refused, setRefused] = useState<number | null>(null);
  const [armed, setArmed] = useState<number | null>(null);
  // one request key per armed target: a network retry replays the SAME id
  // (the ledger dedupes); a new target arms a new id
  const requestId = useRef<{ to: number | null; id: string }>({
    to: null,
    id: "",
  });

  const current = useQuery({
    queryKey: ["spec-current", wsId],
    queryFn: () => requestJson<CurrentSpec>(
      `/api/workspaces/${encodeURIComponent(wsId)}/spec/current`,
    ),
  });
  const diffs = useQuery({
    queryKey: ["spec-diffs", wsId],
    queryFn: () => requestJson<SpecDiffIds>(
      `/api/workspaces/${encodeURIComponent(wsId)}/spec-diffs`,
    ),
  });
  // 05.60 / why each change was made, read-only; a host without the route shows nothing
  const why = useQuery({
    queryKey: ["improvement-history", wsId],
    queryFn: ({ signal }) => readImprovementHistory(wsId, signal),
    retry: false,
  });
  const reread = () => Promise.all([
    qc.invalidateQueries({ queryKey: ["spec-current", wsId] }),
    qc.invalidateQueries({ queryKey: ["golive", revision, wsId] }),
    qc.invalidateQueries({ queryKey: ["agent-next", revision, wsId] }),
  ]);
  const rollback = useMutation({
    mutationFn: (to: number) => api.rollback(wsId, to, requestId.current.id),
    onSuccess: async (out) => {
      // What the return did to the live agent is the live view's to say, so it is read again before anything is said of it
      await reread();
      setRolled({
        to: out.rolled_back_to,
        agentId: out.agent_id,
        oldAgentId: out.superseded_agent_id,
        notRestored: out.not_restored ?? [],
        conversation: out.conversation,
        atOnce: out.at_once ?? [],
      });
      setArmed(null);
      setError("");
      setRefused(null);
    },
    onSettled: (_out, failed) => {
      // failed gates emit no SSE (verified server behavior) — refetch is
      // the honest signal after any failable action
      if (failed) void reread();
      qc.invalidateQueries({ queryKey: ["ws-status", wsId] });
      qc.invalidateQueries({ queryKey: ["agents"] });
    },
    onError: (e, to) => {
      setError(e instanceof ApiFixError ? e.message : String(e));
      setRefused(e instanceof ApiFixError && e.status === 400 ? to : null);
    },
  });

  const version = current.data?.version ?? null;
  // "live" is said only while the agent is live: before the first Go live, or after a Stop, the design is built (or stopped), not live
  const liveView = useLiveView(wsId);
  // after a failed read the page knows nothing about what serves now, so it says the version's number and nothing more
  const live = liveView.isError ? undefined : liveView.data;
  const isLive = live !== undefined && isVersionLive(live);
  const chip = version === null ? "" : live === undefined ? t("version.number", { n: num(version) })
    : t(isLive ? "versions.liveChip" : live.status === "stopped" ? (live.current ? "versions.stoppedChip" : "versions.builtStoppedChip") : "versions.builtChip", { version: num(version) });
  const place = live !== undefined ? placeOf(live) : null;
  const before = place === "live" || place === "other" ? "live" : place === "stopped" || place === "notLive" ? place : null;
  const cards = current.data?.resolved?.enabled_cards ?? [];
  // the returned version's own last self-test, from the read the header is drawn from; nothing is said while there is none
  const built = useAgentNext(wsId).data?.built ?? null;
  const tested = rolled && built?.version === rolled.to && built.test?.of ? testCount({ ...built.test, passed: built.test.passed ?? null, of: built.test.of }) : null;
  // versions that appear on either side of any diff artifact
  const versions = Array.from(
    new Set(
      (diffs.data?.diffs ?? []).flatMap((d) =>
        d.split("-").map((v) => parseInt(v.slice(1), 10)),
      ),
    ),
  ).sort((a, b) => a - b);

  return (
    <div className="ops-stack">
      <Group
        title={t(isLive ? "versions.liveDesign" : "versions.currentDesign")}
        right={version != null ? undefined : t("versions.noBuild")}
      >
        {version == null ? (
          <p className="ops-empty">{t("versions.nothingBuilt")}</p>
        ) : (
          <div className="ops-row ops-sm">
            {!liveView.isPending && !rollback.isPending && <Chip tone={isLive ? "ok" : "dim"}>{chip}</Chip>}
            {/* the extra abilities by name, when there are any; an agent with only the standard set says nothing more */}
            {cards.length > 0 && <span dir="auto" className="bidi-auto ops-muted">{cards.join(" · ")}</span>}
          </div>
        )}
        {/* a version that did not go live, or is on its way, while another answers: said here as on the agent's other pages */}
        <SwitchNote view={live} built={version} failure className="ops-sm" />
        {live?.status === "failed" && (live.still_serving || live.again) && !live.refusal_code && <LiveReason view={live} className="ops-note" />}
        <p className="ops-note">{t("versions.changeHow")}</p>
      </Group>

      {rolled != null && (
        <div className="ops-callout">
          <b>{t("versions.rolled.current", { to: num(rolled.to) })}</b>
          {place && ` ${t(`versions.rolled.at.${place}` as MessageKey)}`}
          {rolled.conversation === "carried_over" && ` ${t("versions.rolled.carried")}`}
          {rolled.conversation === "left_behind" && ` ${t("versions.rolled.newConv")}`}
          {tested && ` ${t("versions.rolled.tested", { result: saidWith((key, vars) => t(key as MessageKey, vars), tested) })}`}
          {rolled.atOnce.length > 0 && <div dir="auto" className="bidi-auto">{t("versions.rolled.atOnce", { list: rolled.atOnce.join(", ") })}</div>}
          {rolled.notRestored.some((k) => k !== "conversation") && (
            <div>
              {t("versions.rolled.onlyDesign", { list: rolled.notRestored
                .filter((k) => k !== "conversation")
                .map((k) => NOT_RESTORED.includes(k) ? t(`versions.notRestored.${k}` as MessageKey) : k)
                .join(", ") })}
            </div>
          )}
          {rolled.oldAgentId && (
            <div>
              {withParts(t("versions.rolled.previous"), { link: (
                <Link
                  to={`/agents/${rolled.oldAgentId}`}
                  className="ops-link"
                >
                  {t("versions.rolled.transcript")}
                </Link>) })}
            </div>
          )}
        </div>
      )}

      {(why.data?.versions ?? []).length > 0 && <WhyGroup history={why.data as ImprovementHistory} />}

      {(diffs.data?.diffs ?? []).length === 0 && (
        <Group title={t("versions.history.title")}>
          <p className="ops-empty">{t("versions.history.one")}</p>
        </Group>
      )}
      {(diffs.data?.diffs ?? [])
        .slice()
        .reverse()
        .map((id) => (
          <DiffCard key={id} wsId={wsId} id={id} />
        ))}

      {versions.length > 0 && version != null && (
        <Group title={t("versions.return.title")}>
          <div className="ops-row">
            {versions
              .filter((v) => v !== version)
              .map((v) => (
                <Button
                  key={v}
                  aria-expanded={armed === v}
                  disabled={rollback.isPending}
                  onClick={() => {
                    setArmed(v);
                    setError("");
                    setRefused(null);
                    requestId.current = { to: v, id: crypto.randomUUID() };
                  }}
                >
                  {t("versions.return.arm", { v: num(v) })}
                </Button>
              ))}
          </div>
          {/* what it does, read before the button that does it, and the way out beside it */}
          {armed != null && (
            <div className="ops-callout ops-arm" role="group" aria-label={t("versions.return.confirm", { v: num(armed) })}>
              <p>{t("versions.return.explain", { v: num(armed) })}</p>
              {built?.changed && <p>{t("versions.return.setAside")}</p>}
              {before && <p>{t(`versions.return.when.${before}` as MessageKey, { v: num(armed) })}</p>}
              <div className="ops-row">
                <Button variant="danger" onClick={() => rollback.mutate(armed)} disabled={rollback.isPending} aria-busy={rollback.isPending || undefined}>
                  {rollback.isPending ? t("versions.return.restoring") : t("versions.return.confirm", { v: num(armed) })}
                </Button>
                <Button disabled={rollback.isPending} onClick={() => { setArmed(null); setError(""); setRefused(null); }}>{t("ui.cancel")}</Button>
              </div>
            </div>
          )}
          <p className="ops-note">{t("versions.return.verified")}</p>
          <ErrBox text={host.phrase(error)} />
          {refused != null && onAsk && (
            <div className="ops-row">
              <Button variant="ai" onClick={() => onAsk(t("versions.return.rebuildRequest", { v: num(refused) }))}>{t("versions.return.rebuild")}</Button>
            </div>
          )}
        </Group>
      )}
    </div>
  );
}

/** 05.60 /  (b): the improvement history, per version: what changed, why, the test question it fixed and whether the earlier
 * fixes still pass. The platform writes it from the accepted changes (nothing here edits it). The client's and the designer's
 * own words are shown as written (never translated). */
function WhyGroup({ history }: { history: ImprovementHistory }) {
  const t = useText();
  const num = useNumber();
  const host = useHostText();
  // P99: the basis line whole ("You asked: ...", "From new material: ...", or the case, then its result). The clamp holds a long one.
  const basisLine = (change: ImprovementHistory["versions"][number]["changes"][number]) => {
    const basis = change.basis === "case"
      ? (change.case_name ? t("versions.why.case", { name: change.case_name }) : t("versions.why.caseUnnamed"))
      : change.basis === "client"
        ? t(change.not_exact ? "versions.why.clientNotExact" : "versions.why.client", { words: change.evidence ?? "" })
        : t("versions.why.page", { words: change.evidence ?? "" });
    return change.result ? `${basis} · ${t(`versions.why.result.${change.result}` as MessageKey)}` : basis;
  };
  return (
    <Group title={t("versions.why.title")} id="improvement-history">
      <p className="ops-note">{t("versions.why.help")}</p>
      {history.versions.map((block) => (
        <div
          key={block.version ?? "pending"}
          data-testid="why-version"
          className="ops-row--divided"
        >
          <div className="ops-sm font-semibold">
            {block.version == null ? t("versions.why.pending") : t("versions.why.version", { v: num(block.version) })}
          </div>
          {block.changes.map((change, index) => (
            <div key={index} data-testid="why-change" className="flex flex-col gap-0.5 py-1 ops-sm">
              <div className="ops-row">
                <Chip tone="dim">{t(`versions.why.part.${change.part}` as MessageKey)}</Chip>
                <span dir="auto" className="bidi-auto">{host.change(change.what)}</span>
              </div>
              <span dir="auto" className="bidi-auto">{change.why}</span>
              <div className="ops-note">
                <ClampedText text={basisLine(change)} />
              </div>
            </div>
          ))}
          {block.autopilot_rounds != null && block.autopilot_rounds > 0 && (
            <p className="ops-note">{t("versions.why.autopilot", { n: num(block.autopilot_rounds) })}</p>
          )}
          {block.keeps != null && (
            <p className="ops-note">
              {t("versions.why.keeps", { n: num(block.keeps.length), m: num(block.keeps.length + (block.lost?.length ?? 0)) })}
              {(block.lost?.length ?? 0) > 0 && (
                <span className="ops-bad" dir="auto">
                  {" "}{t("versions.why.lost", { list: (block.lost ?? []).join("; ") })}
                </span>
              )}
            </p>
          )}
        </div>
      ))}
    </Group>
  );
}

function DiffCard({ wsId, id }: { wsId: string; id: string }) {
  const t = useText();
  const num = useNumber();
  const diff = useQuery({
    queryKey: ["spec-diff", wsId, id],
    queryFn: () => requestJson<SpecDiff>(
      `/api/workspaces/${encodeURIComponent(wsId)}/spec-diffs/${encodeURIComponent(id)}`,
    ),
  });
  const d = diff.data;
  if (!d)
    return (
      <Group title={t("versions.diff.loadingTitle", { id })}>
        <p className="ops-note">{t("versions.diff.loading")}</p>
      </Group>
    );
  // A first version has nothing before it to compare with: say so, not "Change v1 → v1, no changes".
  if (d.from === d.to) return <Group title={t("versions.diff.first")}><p className="ops-note">{t("versions.diff.firstNote")}</p></Group>;
  // The agent's own instructions changing is a change too: the heading must not say "no changes" beside it.
  const changed =
    d.cards.added.length + d.cards.removed.length + d.dials.changed.length + (d.system_prompt_changed ? 1 : 0);
  return (
    <Group
      title={t("versions.diff.title", { from: num(d.from), to: num(d.to) })}
      right={changed === 0 ? t("versions.diff.none") : changed === 1 ? t("versions.diff.one") : t("versions.diff.other", { n: num(changed) })}
    >
      {d.cards.added.map((c) => (
        <div key={c} className="ops-diff-line">
          <span className="ops-diff-mark ops-ok">＋</span>
          <span dir="auto" className="bidi-auto">{c}</span>
        </div>
      ))}
      {d.cards.removed.map((c) => (
        <div key={c} className="ops-diff-line">
          <span className="ops-diff-mark ops-bad">−</span>
          <span dir="auto" className="bidi-auto ops-removed">{c}</span>
        </div>
      ))}
      {d.dials.changed.map((ch) => (
        <div key={ch.key} className="ops-diff-line">
          <span className="ops-diff-mark ops-warn">～</span>
          <span className="mono ops-xs" dir="ltr">
            {ch.key}: {String(ch.from)} → {String(ch.to)}
          </span>
        </div>
      ))}
      {d.system_prompt_changed && (
        <div className="ops-diff-line">
          <span className="ops-diff-mark ops-warn">～</span>
          <span>{t("versions.diff.instructions")}</span>
        </div>
      )}
      {changed === 0 && (
        <p className="ops-note">{t("versions.diff.same")}</p>
      )}
      {Boolean(d.evidence.driven_by) && (
        <p className="mono ops-xs ops-muted">{t("versions.diff.driven")}</p>
      )}
    </Group>
  );
}

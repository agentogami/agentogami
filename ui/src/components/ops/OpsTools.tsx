import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../../api/client";
import type { ScaffoldedTool } from "../../api/generated";
import { Button } from "../ui/primitives";
import { Chip, Group, Pre } from "./common";
import { ScaffoldTestAction } from './ScaffoldTestAction';
import { useText } from "../../i18n";
import "../../chat/bidi.css";

/** Sprint-4 tool-approval flow (SCAFFOLD-SAFETY §5/§6): the capability card.
 * The user reviews EXACTLY what the server hashed — manifest, code, tests,
 * served together with their approval_hash in one snapshot. The decision is
 * not made here (05.10): registering a scaffolded tool is a kernel approval
 * that lands in the Inbox as a card bound to that content (hard-rule 2), and
 * the ENGINE registers on it (§6); the brain cannot (hard-rule 1). */
export function OpsTools({ wsId }: { wsId: string }) {
  const t = useText();
  const tools = useQuery({
    queryKey: ["tools", wsId],
    queryFn: () => api.tools(wsId),
  });

  return (
    <div className="ops-stack">
      {tools.data?.tools.length === 0 && (
        <Group title={t("tools.proposed")}>
          <p className="ops-empty">{t("tools.none")}</p>
        </Group>
      )}
      {tools.data?.tools.map((tool) => (
        <ToolCard key={`${tool.name}-v${tool.version}`} wsId={wsId} tool={tool} />
      ))}
    </div>
  );
}

function ToolCard({ wsId, tool }: { wsId: string; tool: ScaffoldedTool }) {
  const t = useText();
  const [showCode, setShowCode] = useState(false);

  const m = tool.manifest;
  return (
    <Group
      title={t("tools.toolTitle", { name: tool.name })}
      right={
        <span>
          {tool.registered ? (
            <Chip tone="ok">{t("tools.chip.registered")}</Chip>
          ) : tool.approved ? (
            <Chip tone="warn">{t("tools.chip.approvedNotRegistered")}</Chip>
          ) : tool.tests_passed ? (
            <Chip tone="warn">{t("tools.chip.awaitingApproval")}</Chip>
          ) : (
            <Chip tone="dim">{t("tools.chip.awaitingTests")}</Chip>
          )}
        </span>
      }
    >
      <div className="ops-row ops-sm">
        <b className="mono" dir="ltr">{tool.name}</b>
        <span className="mono ops-xs ops-muted">
          v{tool.version}
        </span>
        <span dir="auto" className="bidi-auto ops-muted">{m.purpose}</span>
      </div>

      {/* the capability surface — the manifest IS the permission set (§2) */}
      <div className="ops-row">
        <Chip tone={m.side_effects ? "warn" : "ok"}>
          {m.side_effects
            ? t("tools.sideEffects")
            : t("tools.readOnly")}
        </Chip>
        <Chip tone="dim">
          {m.egress.length ? t("tools.network", { hosts: m.egress.join(", ") }) : t("tools.noNetwork")}
        </Chip>
        <Chip tone="dim">
          {m.dependencies.length
            ? t("tools.deps", { deps: m.dependencies.join(", ") })
            : t("tools.stdlib")}
        </Chip>
        {m.secret_refs.map((r) => (
          <Chip key={r} tone="acc">{r}</Chip>
        ))}
        {m.traces_to.map((s) => (
          <Chip key={s} tone="acc">{t("tools.tracesTo", { source: s })}</Chip>
        ))}
      </div>

      {/* the review lane, in order (§1) — each step earned, none substituted */}
      <div className="ops-row ops-sm ops-muted">
        <Chip tone="ok">{t("tools.staticChecks")}</Chip>
        <span>{t("tools.arrow")}</span>
        {tool.tests_passed ? (
          <Chip tone="ok">{t("tools.sandboxTests")}</Chip>
        ) : (
          <ScaffoldTestAction wsId={wsId} name={tool.name} version={tool.version} hash={tool.approval_hash} />
        )}
        <span>{t("tools.arrow")}</span>
        <span>{t("tools.yourApproval")}</span>
        <span>{t("tools.arrow")}</span>
        <span>{t("tools.engineRegisters")}</span>
      </div>
      {tool.sandbox_report && (
        // §4 'transcript attached': the persisted test RESULTS, not just a bit
        <details>
          <summary className={`cursor-pointer ops-sm font-semibold ${tool.sandbox_report.ok ? "ops-ok" : "ops-bad"}`}>
            {t("tools.sandboxResults", { state: tool.sandbox_report.ok ? t("tools.passed") : t("tools.failed") })}
          </summary>
          <Pre
            label={t("tools.output")}
            text={
              (tool.sandbox_report.stdout || "") +
              (tool.sandbox_report.stderr ? "\n" + tool.sandbox_report.stderr : "")
            }
          />
        </details>
      )}

      <div>
        <Button onClick={() => setShowCode((s) => !s)}>
          {showCode ? t("tools.hideCode") : t("tools.showCode")}
        </Button>
      </div>
      {showCode && (
        <>
          {tool.code_diff && (
            // §5: on a re-scaffold the card shows the code DIFF — the engine
            // computed it; rendered verbatim (its header names the versions)
            <Pre label={t("tools.diffLabel")} text={tool.code_diff} />
          )}
          <Pre label={t("tools.codeLabel")} text={tool.code} />
          <Pre label="test_tool.py" text={tool.tests} />
        </>
      )}

      {!tool.registered && (
        <div className="ops-row">
          {tool.tests_passed ? (
            <Link to="/inbox" className="ui-button ui-button--primary">
              {t("tools.openInbox")}
            </Link>
          ) : (
            <span className="ops-sm ops-muted font-semibold">
              {t("tools.testsFirst")}
            </span>
          )}
          <span className="ops-note">{t("tools.approvalNote")}</span>
        </div>
      )}
      {tool.registered && (
        <p className="ops-sm ops-ok">{t("tools.registered")}</p>
      )}
    </Group>
  );
}

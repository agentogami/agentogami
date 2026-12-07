import { useRouteError } from "react-router-dom";
import { useScopeAttributes, useText } from "../i18n";
import { Button } from "./ui/primitives";
import "./ErrorScreen.css";

/** Route-level error boundary (the router's errorElement). Any render/effect
 * crash lands here instead of a dead white page: the error is shown verbatim
 * (the fix-is-in-the-text rule applies to our own failures too) with one-click
 * recovery. A full reload also heals the stale-module state a dev-server
 * re-optimization can leave in an open tab (founder-hit 2026-07-12). */
/** The stashed forensics from main.tsx's console.error/window.error hooks —
 * React's "The above error occurred in the <X> component" line names the
 * culprit; showing it here means one screenshot carries the full diagnosis. */
function ForensicDetail() {
  const t = useText();
  let componentStack = "";
  let rawError = "";
  try {
    componentStack = sessionStorage.getItem("agentogami_last_component_stack") ?? "";
    rawError = sessionStorage.getItem("agentogami_last_error") ?? "";
  } catch {
    /* ignore */
  }
  if (!componentStack && !rawError) return null;
  return (
    <details className="my-2" open>
      <summary className="error-screen-summary">
        {t("ui.error.diagnostic")}
      </summary>
      {/* The stack and the raw error are English technical text: they read left to right in any language. */}
      <pre dir="ltr" className="mono error-screen-pre error-screen-pre--tall">
        {componentStack}
        {componentStack && rawError ? "\n\n" : ""}
        {rawError}
      </pre>
    </details>
  );
}

export function ErrorScreen() {
  const t = useText();
  const scope = useScopeAttributes();
  const error = useRouteError() as Error | { statusText?: string } | undefined;
  const message =
    error instanceof Error
      ? error.message
      : (error as { statusText?: string })?.statusText || t("ui.error.unknown");

  return (
    <div className="error-screen" {...scope}>
      <div className="error-screen-card">
        <div className="error-screen-title">{t("ui.error.title")}</div>
        <p>{t("ui.error.text")}</p>
        <pre dir="ltr" className="mono error-screen-pre">
          {message}
        </pre>
        <ForensicDetail />
        <div className="error-screen-actions">
          <Button variant="primary" onClick={() => window.location.reload()}>
            {t("ui.error.reload")}
          </Button>
          <Button
            onClick={() => {
              window.location.href = "/";
            }}
          >
            {t("ui.error.back")}
          </Button>
        </div>
      </div>
    </div>
  );
}

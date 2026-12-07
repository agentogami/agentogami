import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, ApiFixError } from "../../api/client";
import type { VaultSecret } from "../../api/generated";
import { Button, Field } from "../ui/primitives";
import { Chip, ErrBox, Group } from "./common";
import { useText } from "../../i18n";
import { useNumber } from "../hostPhrases";
import { withParts } from "../ui/withParts";
import "../../chat/bidi.css";

/** Sprint-4 connection UI (VAULT-AND-CONNECTORS §2/§6/§7): the ONE place a
 * secret value crosses HTTP — this form → the vault. Never chat, never the
 * brain. Everything rendered afterwards is metadata + the ref; responses
 * never echo a value and neither does this panel. */
/** The host's refusal when its vault has no master key (HTTP 400, "vault not configured on this host: ..."). */
export const vaultNotConfigured = (error: ApiFixError) => error.status === 400 && /^vault not configured/i.test(error.message);

export function OpsVault({ wsId }: { wsId: string }) {
  const t = useText();
  const num = useNumber();
  const qc = useQueryClient();
  const secrets = useQuery({
    queryKey: ["vault", wsId],
    queryFn: () => api.vaultSecrets(wsId),
    retry: false,
  });
  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["vault", wsId] });
    qc.invalidateQueries({ queryKey: ["ws-status", wsId] });
  };

  if (secrets.error instanceof ApiFixError) {
    // The host says "vault not configured on this host: configure its master key..." (an operator's fix). A client gets a plain
    // sentence; the host's own words stay in a details area for whoever sets the server up (U2, bakery F4).
    if (vaultNotConfigured(secrets.error))
      return <div role="alert" className="ops-err">
        <p>{t("knowledge.vault.notConfigured")}</p>
        <details>
          <summary className="cursor-pointer ops-muted">{t("knowledge.vault.details")}</summary>
          <p dir="ltr" className="mono break-words ops-muted">{secrets.error.message}</p>
        </details>
      </div>;
    return <ErrBox text={secrets.error.message} />;
  }

  return (
    <div className="ops-stack">
      <Group
        title={t("knowledge.vault.title")}
        right={num(secrets.data?.secrets.length ?? 0)}
      >
        {secrets.data?.secrets.length === 0 && (
          <p className="ops-empty">{t("knowledge.vault.none")}</p>
        )}
        {secrets.data?.secrets.map((s) => (
          <SecretRow key={s.name} wsId={wsId} s={s} onChange={invalidate} />
        ))}
      </Group>
      <AddSecret wsId={wsId} onAdded={invalidate} />
    </div>
  );
}

function SecretRow({
  wsId,
  s,
  onChange,
}: {
  wsId: string;
  s: VaultSecret;
  onChange: () => void;
}) {
  const t = useText();
  const [rotating, setRotating] = useState(false);
  const [newValue, setNewValue] = useState("");
  const [error, setError] = useState("");
  const [shape, setShape] = useState("");

  const test = useMutation({
    mutationFn: () => api.connectionTest(wsId, { name: s.name }),
    onSettled: onChange,
    onError: (e) => setError(e instanceof ApiFixError ? e.message : String(e)),
  });
  const revoke = useMutation({
    mutationFn: () => api.vaultRevoke(wsId, s.name),
    onSettled: onChange,
    onError: (e) => setError(e instanceof ApiFixError ? e.message : String(e)),
  });
  const rotate = useMutation({
    mutationFn: () => api.vaultRotate(wsId, s.name, newValue),
    onSuccess: () => {
      setNewValue(""); // the value leaves the DOM the moment it is stored
      setRotating(false);
    },
    onSettled: onChange,
    onError: (e) => setError(e instanceof ApiFixError ? e.message : String(e)),
  });
  const introspect = useMutation({
    mutationFn: () => api.connectionIntrospect(wsId, s.name),
    onSuccess: (out) => setShape(JSON.stringify(out.schemas, null, 2)),
    onError: (e) => setError(e instanceof ApiFixError ? e.message : String(e)),
  });

  return (
    <div className="ops-row--divided ops-secret">
      <div className="ops-row">
        <b className="mono" dir="ltr">{s.name}</b>
        <Chip tone="dim">{s.kind}</Chip>
        {s.scopes.map((sc) => (
          <Chip key={sc} tone="acc">{sc}</Chip>
        ))}
        {s.revoked ? (
          <Chip tone="bad">{t("knowledge.chip.revoked")}</Chip>
        ) : s.last_test ? (
          s.last_test.ok ? (
            <Chip tone="ok">{t("knowledge.chip.tested")}</Chip>
          ) : (
            <Chip tone="bad">{t("knowledge.chip.failed")}</Chip>
          )
        ) : (
          <Chip tone="warn">{t("knowledge.chip.never")}</Chip>
        )}
        <span className="mono ops-ref" dir="ltr">
          {s.ref}
        </span>
      </div>
      {s.destination && (
        // G2-sbx-C2: the one URL the connection test may reach
        <p className="mono ops-xs ops-muted">
          {t("knowledge.testsAgainst", { destination: s.destination })}
        </p>
      )}
      {s.last_test && !s.last_test.ok && s.last_test.error && (
        // sanitized server-side (§4); rendered verbatim — the fix is in it
        <p className="ops-sm ops-bad" dir="auto">
          {s.last_test.error}
        </p>
      )}
      {!s.revoked && (
        <div className="ops-row">
          <Button
            variant="quiet"
            onClick={() => test.mutate()}
            disabled={test.isPending}
          >
            {test.isPending ? t("knowledge.testing") : t("knowledge.test")}
          </Button>
          {s.kind === "db_dsn" && s.last_test?.ok && (
            <Button
              onClick={() => introspect.mutate()}
              disabled={introspect.isPending}
            >
              {t("knowledge.shape")}
            </Button>
          )}
          <Button onClick={() => setRotating((r) => !r)}>
            {t("knowledge.rotateOpen")}
          </Button>
          <Button variant="danger" onClick={() => revoke.mutate()}>
            {t("knowledge.revoke")}
          </Button>
        </div>
      )}
      {rotating && (
        <form
          className="ops-form"
          onSubmit={(e) => {
            e.preventDefault();
            if (newValue) rotate.mutate();
          }}
        >
          <Field label={t("knowledge.newValueLabel", { name: s.name })} hint={t("knowledge.newValue")}>{(id, hint) =>
            <input
              id={id}
              aria-describedby={hint}
              type="password"
              value={newValue}
              onChange={(e) => setNewValue(e.target.value)}
              autoComplete="off"
            />}</Field>
          <Button type="submit" variant="primary" disabled={!newValue || rotate.isPending}>
            {t("knowledge.rotate")}
          </Button>
        </form>
      )}
      {test.data && !test.data.ok && test.data.error && (
        <ErrBox text={test.data.error} />
      )}
      {!s.revoked && test.data?.ok && (
        <p className="ops-sm ops-ok">{t("knowledge.passed")}</p>
      )}
      {shape && (
        <pre dir="ltr" className="mono ops-pre">
          {shape}
        </pre>
      )}
      <ErrBox text={error} />
    </div>
  );
}

function AddSecret({ wsId, onAdded }: { wsId: string; onAdded: () => void }) {
  const t = useText();
  const [name, setName] = useState("");
  const [kind, setKind] = useState("api_key");
  const [value, setValue] = useState("");
  const [scopes, setScopes] = useState("");
  const [destination, setDestination] = useState("");
  const [error, setError] = useState("");
  const [storedRef, setStoredRef] = useState("");

  const store = useMutation({
    mutationFn: () =>
      api.vaultStore(wsId, {
        name,
        value,
        kind,
        scopes: scopes
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        // G2-sbx-C2: declared here by the person; the test probes only this
        ...(kind !== "db_dsn" && destination.trim()
          ? { destination: destination.trim() }
          : {}),
      }),
    onSuccess: (out) => {
      // §6: the value's ONLY crossing is the POST above — clear it from the
      // DOM immediately; from here on it exists as the ref alone
      setValue("");
      setStoredRef(out.ref);
      setName("");
      setScopes("");
      setDestination("");
      setError("");
      onAdded();
    },
    onError: (e) => setError(e instanceof ApiFixError ? e.message : String(e)),
  });

  return (
    <Group title={t("knowledge.add.title")}>
      <p className="ops-note">
        {withParts(t("knowledge.add.note"), { name: <i>{t("knowledge.add.nameWord")}</i> })}
      </p>
      <form
        className="ops-form"
        onSubmit={(e) => {
          e.preventDefault();
          if (name && value) store.mutate();
        }}
      >
        <Field label={t("knowledge.add.nameLabel")} hint={t("knowledge.add.nameHint")}>{(id, hint) =>
          <input id={id} aria-describedby={hint} value={name} onChange={(e) => setName(e.target.value)} />}</Field>
        <Field label={t("knowledge.add.kindLabel")}>{(id) =>
          <select id={id} value={kind} onChange={(e) => setKind(e.target.value)}>
            <option value="api_key">api_key</option>
            <option value="db_dsn">db_dsn</option>
            <option value="token">token</option>
            <option value="webhook_url">webhook_url</option>
          </select>}</Field>
        <Field label={t("knowledge.add.valueLabel")} hint={t("knowledge.add.valueHint")}>{(id, hint) =>
          <input id={id} aria-describedby={hint} type="password" value={value} onChange={(e) => setValue(e.target.value)} autoComplete="off" />}</Field>
        <Field label={t("knowledge.add.scopesLabel")} hint={t("knowledge.add.scopesHint")}>{(id, hint) =>
          <input id={id} aria-describedby={hint} value={scopes} onChange={(e) => setScopes(e.target.value)} />}</Field>
        {kind !== "db_dsn" && (
          <Field label={t("knowledge.add.urlLabel")} hint={t("knowledge.add.urlHint")}>{(id, hint) =>
            <input id={id} aria-describedby={hint} value={destination} onChange={(e) => setDestination(e.target.value)} />}</Field>
        )}
        <Button type="submit" variant="primary" disabled={!name || !value || store.isPending}>
          {t("knowledge.add.store")}
        </Button>
      </form>
      {storedRef && (
        <p className="mono ops-sm ops-ok">
          {t("knowledge.add.stored", { ref: storedRef })}
        </p>
      )}
      <ErrBox text={error} />
    </Group>
  );
}

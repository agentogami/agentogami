"""HE fix plan F7 (2026-10-05; pack b14 `51999a6618cdbbb2`, topic `stopping` R1: one typed
outcome per exit, shown to the person): the Studio shows how a design turn ended.

Found: the Studio appended only ``final_text`` for a design turn, so a turn that stopped on
a budget, was interrupted or failed read as an ordinary reply, and a failed save
(``committed`` False) was never shown. ``client.ts`` built its error from ``body.error ??``,
so an empty error string ("" from a bare exception) rendered nothing, and a reply that was
not JSON surfaced as a parse error.

Now: a designer message carries the Run console's own stop label (``STOP_BANNER``, exported)
when the turn did not finish normally, "Partial answer" when it finished partial, and a
save-failed note (``saveFailed``, exported). ``req`` falls back to "HTTP <status>" when the
error is empty or missing or the body is not JSON. On a 5xx (504 included, F6) the Studio
adds a retry hint and puts the message back in the box. The browser half was
``ui/e2e/studio.spec.ts`` ("F7: ..."); since 05.22 it is the native twins named in the last test.

Attack-asserting: a stopped turn never reads as a finished one, and an error is never blank.
"""

from __future__ import annotations

from pathlib import Path
import json
import re
import shutil
import subprocess

import pytest

_UI = Path(__file__).resolve().parent.parent / "ui"
_TYPESCRIPT = _UI / "node_modules" / "typescript"


def _src(rel: str) -> str:
    return (_UI / rel).read_text(encoding="utf-8")


def test_the_studio_uses_the_same_labels() -> None:
    src = _src("src/screens/Studio.tsx")
    # 05.16/edb975ca: DesignerTurn presents the canonical native result.
    # The executable status/partial/Saved matrix is test_run_outcome_display.py.
    assert re.search(r"import\s*\{\s*runOutcome\s*\}\s*from\s*['\"]\.\./runOutcome['\"]", src)
    assert re.search(r"runOutcome\(data\.status,\s*\{\s*output:\s*data\.output,\s*partial:\s*data\.partial", src)
    # 75f4c7f2 (e2e-b M-series): the words come through statusWords(t, ...) so the run chrome is translated.
    # a run whose card expired says so, in place of the limit it stopped on
    assert "statusWords(t, data.status, expired ? 'card_expired' : data.limit_reason, outcome.text)" in src
    assert "outcome.saved &&" in src
    assert "source: 'result_get'" in src


@pytest.mark.skipif(shutil.which("node") is None or not _TYPESCRIPT.is_dir(),
                    reason="executes the real client.ts: needs node and ui/node_modules (npm ci in ui/)")
def test_an_empty_error_falls_back_to_the_status() -> None:
    # 05.36/1f9f1565 also accepts the host's detail string. Execute the real
    # client with an offline fetch; syntax/quote spelling is not the contract.
    script = f"""
const ts = require({json.dumps(str(_UI / 'node_modules/typescript'))});
const fs = require('node:fs');
const source = fs.readFileSync({json.dumps(str(_UI / 'src/api/client.ts'))}, 'utf8');
const config = ts.readConfigFile({json.dumps(str(_UI / 'tsconfig.json'))}, ts.sys.readFile);
const options = ts.convertCompilerOptionsFromJson(config.config.compilerOptions, {json.dumps(str(_UI))});
const compiled = ts.transpileModule(source, {{compilerOptions: options.options}}).outputText;
(async () => {{
  global.localStorage = {{getItem: () => null}};
  const client = await import('data:text/javascript;base64,' + Buffer.from(compiled).toString('base64'));
  const found = [];
  for (const [status, body] of [[500, '{{"error":""}}'], [503, '{{}}'],
      [502, 'not JSON'], [422, '{{"detail":"Check the attachment type"}}'],
      [500, '{{"detail":""}}'], [500, '{{"error":"","detail":""}}']]) {{
    global.fetch = async () => new Response(body, {{status}});
    try {{ await client.requestJson('/offline-fixture'); throw new Error('request unexpectedly succeeded'); }}
    catch (error) {{ found.push([error instanceof client.ApiFixError, error.status, error.message]); }}
  }}
  console.log(JSON.stringify(found));
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(["node", "-e", script], cwd=_UI, capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == [
        [True, 500, "HTTP 500"], [True, 503, "HTTP 503"], [True, 502, "HTTP 502"],
        [True, 422, "Check the attachment type"],
        [True, 500, "HTTP 500"], [True, 500, "HTTP 500"],
    ]


def test_a_server_failure_carries_a_retry_hint() -> None:
    src = _src("src/screens/Studio.tsx")
    # 05.16/edb975ca: native-studio.spec.ts's uncertain-admission and changed-
    # conversation journeys prove exact body/path retry and an editable draft.
    # 75f4c7f2 moved the words to run.en.json (t('studio.retryCheck'), t('studio.retrySend')); the contract is the
    # same sentence and button label, reached through the keys.
    words = json.loads(_src("src/i18n/messages/run.en.json"))
    assert words["studio.retryCheck"] == "Retry sending the same message to check its saved admission."
    assert words["studio.retrySend"] == "Retry sending"
    assert "t('studio.retryCheck')" in src
    assert re.search(r"if\s*\(attempt\.current\)\s*\{\s*void transmit\(attempt\.current\);\s*return;", src)
    assert re.search(r'<textarea\b[^>]*\bvalue=\{text\}[^>]*\bonChange=', src)
    assert re.search(r"onClick=\{\(\) => void send\(\)\}>\{t\('studio\.retrySend'\)\}</Button>", src)


def test_the_browser_half_exists() -> None:
    # 05.22 (de0868cc) retired the two "F7:" tests of studio.spec.ts: they mocked the v1 brain/messages route,
    # which is gone with the /v1 serving layer. Their native twins run against the one real host: a stopped turn
    # says "Stopped by you" (native-studio-host.spec) and a failed send keeps the text with "Retry sending"
    # (native-fresh-mode.spec). The empty-error fallback to the status is executed above.
    host = _src("e2e/native-studio-host.spec.ts")
    assert "name: 'Stop', exact: true" in host
    assert "getByText('Stopped by you', { exact: true })" in host
    retry = _src("e2e/native-fresh-mode.spec.ts")
    assert "name: 'Retry sending', exact: true" in retry

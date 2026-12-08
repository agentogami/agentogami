import { test, expect, Page } from "@playwright/test";

// Ring 3 — real-browser reality, on the ONE host with a scripted model (tests_e2e/serve_offline.py, 05.22).
// §2.3: a page error or console.error FAILS the run even if the flow "worked". The first flow is the regression
// for the crash the founder hit when opening the designer (destroy is not a function).
//
// Moved with the Home of 05.24: a new agent starts from the description box (there is no "New agent" link), and the
// designer is the Design tab of the Agent page. Retired with the /v1 serving layer, which has no host to talk to:
// the brain-model dropdown (no route and no picker on the host) and the two F7 stop-state tests, which mocked
// POST /v1/workspaces/*/brain/messages (a route that is gone; the designer turn is one native run, covered by
// native-studio.spec.ts).

const REPLY = /Noted your needs/;

function captureErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(`[pageerror] ${e.message}`));
  page.on("console", (m) => {
    // Chrome logs every non-2xx fetch as a console error. The host answers some reads of a new agent with a 4xx
    // on purpose (not an operator: 404; not staff: 403; no proposed spec or built agent yet: 400, the empty
    // state), so only that auto-log is filtered; real console.error and every 5xx stay fatal.
    if (m.type() === "error" && !m.text().startsWith("Failed to load resource"))
      errors.push(`[console.error] ${m.text()}`);
  });
  page.on("response", (r) => {
    if (r.status() >= 500) errors.push(`[http ${r.status()}] ${r.request().method()} ${r.url()}`);
  });
  return errors;
}

async function describe(page: Page, text: string): Promise<void> {
  // Slice 7: Home is one box; the brain's start_build card (the offline host offers one for a Home message) makes the agent
  // and opens Talk with the brief as the first message.
  await page.goto("/");
  await page.getByRole("textbox", { name: "Talk to your designer" }).fill(text);
  await page.getByRole("button", { name: "Ask the brain", exact: true }).click();
  await page.getByRole("button", { name: "Build this agent", exact: true }).click({ timeout: 15_000 });
  await page.waitForURL(/\/workspaces\/.*\/agent\/design/, { timeout: 15_000 });
}

test("agents home renders", async ({ page }) => {
  const errors = captureErrors(page);
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "What should we do today?", level: 1 })).toBeVisible();
  // Slice 7: "/" is Home, one box; the old build address lands there.
  await expect(
    page.getByRole("textbox", { name: "Talk to your designer" }),
  ).toBeVisible();
  await page.goto("/new");
  await expect(page).toHaveURL(/\/$/);
  await expect(
    page.getByRole("textbox", { name: "Talk to your designer" }),
  ).toBeVisible();
  expect(errors, errors.join("\n")).toEqual([]);
});

test("describing a need opens the designer without a crash (founder repro)", async ({
  page,
}) => {
  const errors = captureErrors(page);
  await describe(page, "I run a small shop; answer my emails");
  // proof the designer actually mounted (not the router error boundary)
  await expect(page.getByRole("textbox", { name: "Message your designer" })).toBeVisible();
  await expect(page.getByText(/Unexpected Application Error/)).toHaveCount(0);
  expect(errors, `browser errors:\n${errors.join("\n")}`).toEqual([]);
});

test("the designer survives a patched scrollIntoView (founder's browser, 2026-07-12)", async ({
  page,
}) => {
  // Real-world repro: extensions/polyfills (smooth-scroll etc.) patch
  // Element.prototype.scrollIntoView to RETURN a value (often a Promise).
  // Studio's msgs effect used the concise-arrow form, so that return value
  // became the effect CLEANUP -> "destroy is not a function" on unmount,
  // Studio dead on arrival in any patched browser while headless stayed
  // green. This test bakes the hostile environment in BEFORE app load.
  await page.addInitScript(() => {
    const orig = Element.prototype.scrollIntoView;
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    (Element.prototype as any).scrollIntoView = function (...args: unknown[]) {
      orig.apply(this, args as never);
      return Promise.resolve("patched-return-value"); // the poison
    };
  });
  const errors = captureErrors(page);
  await describe(page, "hello");
  await expect(page.getByText(REPLY)).toBeVisible({ timeout: 15_000 });
  // send a second message so the msgs effect actually fires with the patched API
  const box = page.getByRole("textbox", { name: "Message your designer" });
  await box.fill("and I also take phone orders");
  await box.press("Enter");
  await expect(page.getByText("and I also take phone orders")).toBeVisible();
  await expect(page.getByText(REPLY)).toHaveCount(2, { timeout: 15_000 });
  await expect(page.getByText(/Something broke in the page/)).toHaveCount(0);
  await expect(page.getByText(/Unexpected Application Error/)).toHaveCount(0);
  expect(errors, `browser errors:\n${errors.join("\n")}`).toEqual([]);
});

test("a new agent creates exactly ONE workspace (no StrictMode double)", async ({
  page,
}) => {
  const creates: string[] = [];
  page.on("request", (r) => {
    if (r.method() === "POST" && new URL(r.url()).pathname === "/api/workspaces")
      creates.push(r.url());
  });
  await describe(page, "I run a small shop; answer my emails");
  await page.waitForTimeout(500); // let any stray StrictMode double land
  expect(creates.length, `workspace creates: ${creates.length}`).toBe(1);
});

test("the designer turn renders on the seat (scripted model)", async ({ page }) => {
  const errors = captureErrors(page);
  await describe(page, "I run a small shop; answer my emails");
  // the scripted model replies; the seat shows our turn + its reply
  await expect(
    page.getByText("I run a small shop; answer my emails"),
  ).toBeVisible();
  await expect(page.getByText(REPLY)).toBeVisible({ timeout: 15_000 });
  expect(errors, `browser errors:\n${errors.join("\n")}`).toEqual([]);
});

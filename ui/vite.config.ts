import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

// Dev proxy: the SPA talks to the agentogami host (`python -m agentogami.hosts`,
// default port 8000) with same-origin /api paths, as the packaged chat page does
// (`agentogami package`: nginx proxies /api to the app). AGENTOGAMI_API_URL points the proxy elsewhere: the Ring-3
// run (playwright.config.ts) points it at tests_e2e/serve_offline.py, the same host with a scripted model.
// The retired /v1 serving layer (ext/server.py) has no proxy: nothing in src/ calls it any more.
// Node runs this file; the project ships no @types/node, so declare the one global it reads.
declare const process: { env: Record<string, string | undefined> };
const api = process.env.AGENTOGAMI_API_URL ?? "http://127.0.0.1:8000";
// The shared brand package (logo, mark, avatar, Lagoon tokens) sits beside ui/ in packages/brand, the one source for the Studio and
// the site. An alias, not an npm workspace: it has no dependencies of its own, and its `react` imports resolve from ui/ (dedupe below).
// A file path from the URL without node:url (no @types/node here): decoded, and without the leading slash before a Windows drive.
export const brand = decodeURIComponent(new URL("../packages/brand", import.meta.url).pathname).replace(/^\/(?=[A-Za-z]:)/, "");

// The dev server answers /console and the routes under it with console.html, as the host does (hosts/ui_files.py).
const consolePage = {
  name: "console-page",
  configureServer(server: { middlewares: { use: (handler: (req: { url?: string }, res: unknown, next: () => void) => void) => void } }) {
    server.middlewares.use((req, _res, next) => {
      const path = (req.url ?? "").split("?")[0];
      if (path === "/console" || (path.startsWith("/console/") && !path.includes("."))) req.url = "/console.html";
      next();
    });
  },
};

export default defineConfig({
  plugins: [react(), tailwindcss(), consolePage],
  // Pre-bundle the full dep surface at startup. Without this, a newly-added
  // import (e.g. a hook first used by a new screen) triggers a MID-SESSION
  // dep re-optimization; any open tab then holds a mixed old/new module graph
  // and every unmount crashes with "destroy is not a function" (founder-hit
  // 2026-07-12). Listing them all means the optimize set is complete on boot
  // and never changes under a running session.
  optimizeDeps: {
    include: [
      "react",
      "react-dom",
      "react-dom/client",
      "react-router-dom",
      "@tanstack/react-query",
      "zustand",
      "zustand/middleware",
    ],
  },
  resolve: {
    alias: { "@agentogami/brand": brand },
    // belt-and-braces: never allow two React copies into the graph (and the brand package, outside ui/, finds React here)
    dedupe: ["react", "react-dom"],
  },
  // 05.53: the delivered chat page is a second entry of the same build (chat.html, src/chat/); the embeddable widget
  // (widget.js) is its own bundle, built by vite.widget.config.ts after this one.
  // the delivered chat page is also served by the platform under /agents/<slug>/ (hosts/agent_gateway.py), where /assets/ is
  // Studio's own. So chat.html names its files relative to itself (./assets/..., ./theme-init.js), and a stylesheet its fonts relative
  // to itself: the same files at the agent's own /chat and at /agents/<slug>/chat. Studio's index.html keeps absolute paths (its
  // routes are deep: /workspaces/<id>/agent/... would resolve a relative path under them).
  experimental: {
    renderBuiltUrl(file: string, { hostType, hostId }: { hostType: 'js' | 'css' | 'html'; hostId: string }) {
      if (hostType === 'html' && hostId === 'chat.html') return `./${file}`;   // (Vite's `relative` in HTML is still the base: '/')
      if (hostType === 'css') return { relative: true };
      return undefined;
    },
  },
  build: {
    // A font is always its own file: the served pages' Content-Security-Policy (hosts/ui_files.py, the package's nginx) has no
    // `data:` for fonts, so an inlined small subset (JetBrains Mono's cyrillic-ext, 2 KB) was blocked on the console page.
    assetsInlineLimit: (file: string) => (/\.(woff2?|ttf|otf)$/.test(file) ? false : undefined),
    rollupOptions: {
      output: {
        // Every language but English is its own chunk, fetched only when it is chosen (src/i18n/index.tsx, src/chat/i18n.ts). The
        // message files of one language, Studio's sixteen, go into one chunk; the chat page's small file is its own. English stays in
        // the entry (it types the message keys and is every page's fallback).
        manualChunks(id: string) {
          const file = /\/src\/(i18n|chat)\/messages\/([^/]+)\.json$/.exec(id.replace(/\\/g, '/'));
          const code = file?.[2]?.split('.').pop();
          if (!file || !code || code === 'en') return undefined;
          return file[1] === 'chat' ? `chat-lang-${code}` : `lang-${code}`;
        },
      },
      input: {
        main: "index.html",
        chat: "chat.html",
        // Docker feature step 6: the agent appliance owner's console (src/console/), served at /console by the host.
        console: "console.html",
      },
    },
  },
  server: {
    // The dev server serves only files under ui/ unless told otherwise; the brand package is the one folder outside it.
    fs: { allow: [".", brand] },
    proxy: {
      "/api": api,
      // 05.53: the chat page talks to the public channel (/widget/v1), which the packaged nginx also proxies.
      "/widget": api,
    },
  },
});

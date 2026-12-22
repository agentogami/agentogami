import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { brand } from "./vite.config";

// 05.53: the embeddable widget, one self-contained script (`widget.js`) a client's site loads with a script tag. It runs
// after the main build and adds to dist/ (emptyOutDir off). `OUT` is for the browser tests, which build it elsewhere.
export default defineConfig({
  plugins: [react()],
  // The widget reads the Lagoon tokens from the shared brand package (vite.config.ts says why it is an alias).
  resolve: { alias: { "@agentogami/brand": brand } },
  define: { "process.env.NODE_ENV": JSON.stringify("production") },
  build: {
    outDir: process.env.AGENTOGAMI_WIDGET_OUT ?? "dist",
    emptyOutDir: false,
    lib: {
      entry: "src/chat/widget.tsx",
      formats: ["iife"],
      name: "AgentogamiWidget",
      fileName: () => "widget.js",
    },
    // One self-contained script: a client's site loads this file alone, so the chat languages' small files are bundled into it.
    rollupOptions: { output: { inlineDynamicImports: true } },
  },
});

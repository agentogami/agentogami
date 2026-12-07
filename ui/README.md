# agentogami-ui — the builder SPA (Phase 4)

React 18 + TypeScript + Vite + Tailwind v4 + TanStack Query + Zustand, per
`docs/UI-IMPLEMENTATION-BRIEF.md` §1. Design system: the C2/C3 identity locked
in `docs/UI-DESIGN-EFFORT.md` Part 5 (teal, light-first, mono data, the seat
system).

## Run it

```bash
# terminal 1 — the product host (workspaces, brain, /api; default port 8000)
python -m agentogami.hosts      # a packaged container: `agentogami package` (nginx proxies /api to the app)

# terminal 2 — the SPA (proxies /api and /widget to AGENTOGAMI_API_URL, default http://127.0.0.1:8000)
npm install
npm run dev     # then click "New agent — just describe it"
```

## What's here (Sprint 1 / UI-0+shell)

- `src/api/types.ts` — the FROZEN v1 wire types (drift = a deliberate breaking change)
- `src/api/client.ts` — every `/v1` endpoint incl. `dryRunResolve` (the live-canvas seam);
  `fetchWithAuth` is the single auth seam for the P3 gateway
- `src/components/DesignerSeat.tsx` — the seat system: leading / docked / pill,
  drag-grip with snap, persisted (Part 5 §5.1)
- `src/screens/AgentsHome.tsx` — meter-forward cards, stop states in words
- `src/screens/RunConsole.tsx` — send → sync result, transcript (flight-recorder v0),
  inline approval (verbs) + question cards, typed stop banners, honest
  "running…" interim until SSE (Sprint 3)

## Non-negotiables honored (brief §7)

4xx error strings rendered verbatim (they contain the fix) · the meter shows the
enforcer's counter only · no client-side enforcement theater · keyboard focus visible.

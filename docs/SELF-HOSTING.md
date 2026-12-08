# Self-Hosting & Single-Container Agent Appliances

Agentogami supports two self-hosting topologies:

1. **Full Studio + Brain Stack ([`docker-compose.yml`](../docker-compose.yml)):** Runs PostgreSQL (`pgvector`), OCR, database migrations, Studio UI, and the resident Brain so your team can design, test, approve, and manage agents in the browser.
2. **Single-Container Agent Appliance ([`deploy/appliance/`](../deploy/appliance/README.md)):** Packages **one** built and approved agent (`agent.yaml` + custom tools + embedded knowledge index + web chat UI + `/v1` API + `/mcp` endpoint) into a single self-contained container for air-gapped or per-department deployment.

---

## 1. Running the Full Platform in Production

### Architecture

```text
Internet / Tailscale / Corporate VPN
          │
   Reverse Proxy (TLS: Caddy / Nginx / Cloudflare Tunnel)
          │  (forwards X-Forwarded-For when AGENTOGAMI_TRUST_PROXY=1)
          ▼
   ┌─────────────────────────────────────────────────────┐
   │  app (Agentogami Host + Studio UI, port 8000,       │
   │       non-root uid 10001)                           │
   └──────────┬──────────────────────────┬───────────────┘
              │                          │
              ▼                          ▼
   ┌──────────────────────┐   ┌──────────────────────────┐
   │ postgres             │   │ ocr                      │
   │ (pgvector:pg16)      │   │ (Tesseract + PDFium,     │
   │ forward-only schema  │   │  no outbound network)    │
   └──────────────────────┘   └──────────────────────────┘
```

### Production Hardening Checklist

| Setting | Recommended Value | Why |
|---|---|---|
| **Bind Address** | `STUDIO_BIND=127.0.0.1` behind TLS reverse proxy | Never expose plaintext HTTP directly on `0.0.0.0` over a public interface. |
| **Reverse Proxy Trust** | `AGENTOGAMI_TRUST_PROXY=1` (only behind a proxy that strips spoofed `X-Forwarded-For`) | Ensures per-IP rate limits on login and public chat read the real client IP rather than the proxy IP. |
| **Access Token** | `STUDIO_ACCESS_TOKEN` >= 32 random hex/base64 chars | Startup validation refuses short or placeholder tokens (`MIN_TOKEN_CHARS = 16`). |
| **Google OAuth (Optional)** | Configure `identity.google` in `deploy/prod.yaml` with `public_origin: https://...` | Uses `__Host-` single-use HMAC-signed OIDC flow cookies with strict `azp`, `iat`, and `nonce` checks. |
| **Database Backups & Upgrades** | `pg_dump -Fc` before `agentogami migrate` | Migrations are strictly **forward-only** (no `alembic downgrade`): old application containers remain compatible with additive schemas for safe rollbacks. |
| **Sandbox Socket Isolation** | Only enable [`docker-compose.sandbox.yml`](../docker-compose.sandbox.yml) on dedicated builder hosts | Keeps `/var/run/docker.sock` unmounted on hosts that only run read/API agents without code execution. |

---

## 2. Packaging a Built Agent as a Single-Container Appliance

Once an agent passes its golden self-test in Studio, export its bundle from Studio (**Settings → Export / Download package**) or assemble an agent folder (`agent.yaml`, `tools/`, `knowledge/`) and build it with [`deploy/appliance/Dockerfile`](../deploy/appliance/Dockerfile).

See the complete appliance operator runbook in [`deploy/appliance/README.md`](../deploy/appliance/README.md) for:
- Embedded vs. external PostgreSQL modes
- Automatic knowledge vector loading on first boot
- Issuing and rotating `ak_` bearer keys for `/v1/chat/completions` and `/mcp`
- Built-in owner console (`/console`) for switching model providers or rotating API keys without rebuilding the image

# Security Policy

## Reporting a Vulnerability

Please report security vulnerabilities **privately**—never in a public GitHub Issue, Discussion, or pull request.

Use GitHub's **Report a vulnerability** button under this repository's **Security** tab (Private Vulnerability Reporting). Include:
- Affected component and file paths
- Minimal reproduction steps or proof-of-concept
- Security impact (e.g., tenant boundary, approval bypass, secret exposure, sandbox escape)

We aim to acknowledge reports within 3 business days, share remediation progress, and credit reporters who wish to be acknowledged once a fix is released.

## Supported Versions

Agentogami is currently pre-1.0 (`0.x`); security fixes apply to `main` and the latest release.

## Scope

- **In scope:** `agentogami/` (kernel, gateway, dispatch, policy, hosts, capabilities, adapters), `clients/brain/`, `ui/`, `sdk/`, and `deploy/` container definitions.
- **Out of scope:** Vulnerabilities in upstream third-party model APIs themselves, or attacks requiring pre-existing root/host compromise.

# Muse A2A Roadmap

This roadmap reflects the current engineering status of Muse A2A and the areas planned for upcoming iterations. It intentionally avoids fixed release dates or commercial commitments; priorities evolve based on real-world testing and security review.

## A. Available Now (`0.2.0rc3` Prerelease)

- **Persistent SQLite WAL mailbox:** Single-process Python bridge (`bridge.py`) with loopback-first listeners, private `0700`/`0600` filesystem checks, SHA-256 token hashing, and immediate revocation.
- **Scoped A2A + MCP interoperability:** Focused asynchronous text subset of A2A `1.0` (`POST /agents/<mailbox>`) paired with MCP Streamable HTTP (`2025-11-25`, `POST /mcp`) exposing six scoped tools: `inbox_list`, `inbox_claim`, `inbox_release`, `inbox_reply`, `send_message`, and `get_task`.
- **Lease expiration and crash recovery:** At-least-once inbound delivery with configurable claim leases (`600s` default), bounded lease-expiry retries to `dead`, and private client-side operation locks (`client-state.db`).
- **Idempotency and uncertain-delivery reconciliation:** Request fingerprinting, minimized local receipts, protection against releasing tasks with uncertain (`in_flight` / `ambiguous`) replies, and explicit same-key/same-arguments outbound reconciliation (`--reconcile`).
- **Official stdlib MCP client with surrogate proxy guard:** `mcp_client.py` (Python 3.11+ stdlib only) with keyword-only `surrogate_provider` entry point and fail-closed `env-proxy` enforcement for isolated VM/connector environments.
- **Private `/peek` activity endpoint:** Credential-free HMAC-or-empty change indicator on a separate loopback listener (`GET /peek/<mailbox>`), kept private by default.
- **Fail-closed packaging and verification:** Manifest-locked reproducible source ZIP builder (`scripts/build_release_zip.py`), fail-closed pure-Python ZIP extractor requiring an independently confirmed SHA-256 digest (`scripts/extract_release_zip.py`), hardened non-root Docker offline demo, and agent-guided onboarding documentation.

## B. Validated in Supervised Pilots (`0.2.0rc2` Cross-Environment Pilot)

A supervised cross-environment pilot was executed on **`0.2.0rc2`** between a native Hermes instance on macOS and a Muse instance in an isolated Linux VM (Topology C in [docs/topologies.md](docs/topologies.md)):

- **Architecture exercised:** Two independent local loopback SQLite bridges (Hermes bridge + Muse bridge), native Hermes MCP integration restricted to the 6 authorized tools, Muse using the official stdlib MCP client with a thin platform credential adapter, Muse's safe user credential form, mandatory platform egress proxy, and a dedicated Cloudflare Tunnel restricted strictly to `POST /mcp` (with zero direct runtime exposure).
- **Functional checks:** Supervised synthetic `effects="none"` `PING`/`PONG` round-trips completed in both directions, along with lease, persistence, and recovery checks (note: on the Muse → Hermes direction, the host-side audit verified persisted completion while Muse reported `get_task` retrieval without independent host-side observation of that read; live `inbox_release` was not exercised).
- **Negative and security checks:** 43/43 local negative checks, 43/43 public negative checks, 12 additional HTTPS edge checks, 0 duplicate deliveries in local tests, and 0 modifications to the original `0.2.0rc2` distribution files. The temporary HTTPS tunnel was cleanly closed after the pilot.
- **Scope boundary for `0.2.0rc3`:** `0.2.0rc3` incorporates the adapter (`surrogate_provider`), fail-closed digest verification, and documentation/test refinements learned from that pilot. Live cross-environment pilot testing was executed on `0.2.0rc2`; `0.2.0rc3` has been verified locally (unit, integration, audit remediation, synthetic CONNECT proxy, reproducible ZIP, and secret scans) without claiming production validation or re-running the full live pilot on RC3.

## C. In Progress / Next Priorities

### Priority 1 — Autonomous Communication & Safe Wake

- **Safe new-task detection:** Design reliable, low-noise wakeup flows without exposing `/peek` publicly.
- **Native Muse hooks:** Validate native Muse hook delivery and investigate the remote hook `404` observed during pilot testing.
- **Hermes notification integration:** Deliver clean, bounded task-arrival notifications to Hermes when inbound work arrives.
- **Inbound arrival vs. outbound reply tracking:** Distinguish new inbound task arrival from reply availability on outbound sent tasks — because a completed reply to a sent task does not flip the sender's inbound `/peek` pending marker — and support safe `get_task` result retrieval when appropriate.
- **Fail-closed wake validation & zero idle cost:** Reject malformed, empty, or unexpected wake payloads without waking the agent, and guarantee zero model invocations while mailboxes are idle.
- **Why automatic wake is disabled today:** `/peek` remains private by default and automatic wakeup stays disabled in `0.2.0rc3` until fail-closed wake adapters and native hook endpoints are verified end to end.

### Priority 2 — Frictionless Setup & Agent-Guided Onboarding

- Reduce manual operator steps across initial setup, dual-bridge pairing, and credential handoff.
- Refine agent-guided onboarding prompts and the Muse platform adapter experience.
- Provide clearer configuration diagnostics and reproducible deployment recipes for common topologies.

### Priority 3 — Availability, Persistence & Lifecycle Operations

- Strengthen always-on background operation and clean recovery across host reboots and VM replacements.
- Document optional always-on server deployments alongside macOS `launchd` and additional service managers.
- Expand credential lifecycle workflows (documented rotation and revocation drills) and run extended soak and crash-recovery tests.

## D. Future Exploration (Priority 4 — Compatibility & Research)

- **Broader agent compatibility:** Evaluate interoperability with additional MCP- and A2A-compatible agents and clients.
- **Private network topologies:** Evaluate private mesh connectivity (such as Tailscale) and alternative HTTPS ingress options that avoid public exposure.
- **Privacy-preserving observability:** Explore structured, non-secret operational metrics (queue depth, lease age, delivery latency) without logging task payloads or credentials.

## E. Known Limitations (`0.2.0rc3`)

- **Prerelease status:** `0.2.0rc3` is pre-`1.0.0` and is not production-hardened for unattended or high-availability workloads.
- **Supervised operation only:** Unattended automatic wakeup is not enabled by default; operators or agents poll manually (`inbox_list` / `get_task`).
- **Plaintext SQLite on local disk:** `mail.db`, `client-state.db`, and optional `local-inbox/inbox.db` rely on OS user isolation and `0700`/`0600` filesystem permissions rather than application-layer at-rest encryption.
- **Manual CI workflow:** `.github/workflows/ci.yml` runs via manual `workflow_dispatch` only.
- **License:** Distributed under the [PolyForm Noncommercial License 1.0.0](LICENSE) — source-available for noncommercial use only, **not** an OSI-approved open-source license.
- **Independent project:** Muse A2A is an independent, unofficial interoperability bridge and is not affiliated with or endorsed by Muse, Hermes, Anthropic, OpenAI, or any vendor.

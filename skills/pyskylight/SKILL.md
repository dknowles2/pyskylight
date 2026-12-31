---
name: pyskylight
description: Use when working on the pyskylight Python client — async aiohttp surfaces, auth, uploads — or when a change touches any wire behavior it implements.
---

# pyskylight — the async Python client

The Skylight wire's source of truth lives in
[skylight-community/skylight-openapi](https://github.com/skylight-community/skylight-openapi)
(rendered at <https://skylight-community.github.io/skylight-openapi/>):
`openapi.yaml`, per-domain digests in `docs/` (traps, request/response
shapes, provenance), and the cross-client conformance matrix. This client
carries no copy of the spec.

- **Read the operation in the spec** (and its domain digest) before changing
  code that builds a request, encodes a body, or parses a reply.
- **A wire change is spec-first.** PR the spec in skylight-openapi (its CI
  lints and previews it), then change this client, referencing the spec PR.
- **When this client and the spec disagree**, settle the fact with a dated
  live probe, record it in the spec first, then fix the client. Never bend
  the spec to match a client bug or a guess. Known open example: this
  client's `ApplyTo` enum carries `this` / `this_and_future`, which the wire
  rejects — the live enum is `one` / `future` / `all`
  (skylight_calendar#95, settled 2026-12-31; the spec documents the
  contract).
- **Probes are net-zero**: PROBE-labeled synthetic records on your own
  profile, everything deleted in the same run, final read-back clean,
  structure-only output — never tokens. The full protocol — provenance
  rules, digest discipline, verification checks — is the [AGENTS.md in
  skylight-openapi](https://github.com/skylight-community/skylight-openapi/blob/main/AGENTS.md).

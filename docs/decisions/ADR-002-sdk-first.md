# ADR-002: Embedded SDK and CLI first

- **Status:** Accepted
- **Date:** 2026-07-20

## Context

The initial use cases are local tools and adjacent repositories. SQLite is in-process, and a
premature service would introduce deployment, concurrency, authentication, and compatibility
surfaces before the domain operations are stable.

## Decision

The authoritative implementation is an importable Python SDK with a deterministic CLI over the
same application operations. The bootstrap CLI is JSON-first and exposes only status and contract
inspection.

A daemon may later be added as a thin delivery adapter when a proven use case requires shared
indexing, one-writer coordination, or editor/agent access. HTTP and MCP transports must preserve SDK
semantics and cannot own domain state.

## Consequences

- Unit and integration tests can exercise domain behavior without a process boundary.
- Local setup remains small and offline-capable.
- CLI output needs versioned machine contracts and explicit human rendering.
- Any later daemon must solve a demonstrated coordination need.

## Alternatives rejected

- **Daemon-first:** adds operational surface before it provides product value.
- **CLI-only:** makes reuse by BlackCell and other Python tools unnecessarily indirect.
- **Transport-defined domain:** couples core behavior to HTTP or MCP conventions.

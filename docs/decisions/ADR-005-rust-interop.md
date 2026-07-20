# ADR-005: Rust only for measured hot paths

- **Status:** Accepted
- **Date:** 2026-07-20
- **Implementation milestone:** Release candidate or later

## Context

Rust can accelerate CPU-heavy code and provide strong native boundaries, but a mixed-language
bootstrap increases build, packaging, platform, debugging, and contributor complexity.

## Decision

PraxisLedger remains Python-only until profiling identifies a stable, bounded hot path whose
measured benefit justifies native code. The Python port and black-box contract must be stable before
an accelerator is written.

If accepted later, use PyO3 behind the existing port and maturin for builds. The Python
implementation remains the correctness oracle or supported fallback unless a separate ADR changes
that policy.

## Consequences

- The early architecture cannot rely on speculative native modules.
- Benchmarks must include end-to-end impact, build cost, and fallback behavior.
- A Rust crate appears only with working code and packaging tests.
- Native failures cannot redefine public domain semantics.

## Alternatives rejected

- **Mixed-language scaffold immediately:** creates maintenance surface without a measured workload.
- **Rewrite the core in Rust:** moves domain iteration behind a foreign-function boundary too early.

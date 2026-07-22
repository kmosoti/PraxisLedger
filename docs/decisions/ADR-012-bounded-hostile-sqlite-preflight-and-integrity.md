# ADR-012: Bounded hostile SQLite preflight and integrity checks

- **Status:** Accepted
- **Date:** 2026-07-22
- **Implementation milestone:** Alpha hardening, PL-08a

## Context

The SQLite adapter previously opened every path read-write, selected WAL mode, and created the
migration table before it established that an existing file was a valid PraxisLedger database.
That sequence could modify an empty, foreign, malformed, or structurally forged file before
rejecting it. The public integrity operation also materialized every diagnostic without an
instruction, count, or text budget.

Database files are untrusted input even though PraxisLedger remains a local application. The
adapter needs to reject hostile state without turning arbitrary SQLite files into ledger stores,
while preserving fresh creation, ordered upgrades from valid migration prefixes, and the accepted
single-writer WAL design in ADR-003.

## Decision

For a path that already exists, `SQLiteLedgerRepository.open` first calls
`_preflight_existing_database`. The preflight requires the main path and every present sidecar to
be regular files before SQLite sees them, so FIFOs, devices, and directories cannot reach a
potentially blocking SQLite open. A source without a recovery WAL is opened with `mode=ro`, a
private cache, and `immutable=1`, which prevents SQLite from creating WAL state during inspection.
If a recovery WAL exists, the adapter copies the regular main and WAL files through no-follow
descriptors into a private temporary directory, subject to a one-GiB aggregate limit, and
preflights that disposable snapshot read-only. SQLite may create or update sidecars only beside
the disposable copy. An existing rollback journal is rejected for a future explicit recovery
operation rather than being recovered implicitly against the source.

Before querying either snapshot, `_configure_connection_security` lowers SQLite limits, disables
extension loading and trusted schema, enables defensive mode, sets memory mapping to zero, and
enables query-only mode. The preflight then runs a progress-bounded `quick_check`, requires the
migration table, and authenticates the installed schema against its recorded valid migration
prefix. Only a successful preflight permits the later read-write connection to select WAL mode and
apply migrations.

An absent path remains the explicit fresh-store boundary. `_claim_fresh_database_initialization`
coordinates simultaneous first opens within one process so another thread cannot mistake a
partially initialized fresh store for hostile input. This coordination does not bypass preflight
for a database that existed before the call.

`_integrity_diagnostics` is the shared bounded integrity primitive. It:

- installs an SQLite progress handler with a fixed instruction budget;
- caps the number and aggregate UTF-8 size of diagnostics;
- runs bounded `integrity_check` and deterministic `foreign_key_check` reporting;
- clears the progress handler on success and every failure path;
- raises `IntegrityCheckLimitError` for instruction or output-budget exhaustion; and
- raises `IntegrityCheckError` for SQLite execution or cleanup failures.

Failures raised by the integrity primitive use `IntegrityCheckError`, while snapshot open,
configuration, schema, and migration-history failures use `MigrationError`. A malformed file
therefore exposes one of those stable PraxisLedger boundaries instead of a raw `sqlite3` exception.
Existing schema and migration reads are separately bounded before their text is materialized.

This decision changes no public JSON Schema, storage migration, dependency, lock file, or successful
logical result. Schema version 6 and the Alpha evaluation evidence remain unchanged.

## Compatibility

Fresh absent paths still create a private current store. Every valid checked-in migration prefix
continues to upgrade, and an interrupted WAL migration remains recoverable through its private
preflight snapshot. Current stores reopen with WAL, foreign keys, trusted schema off, mmap zero,
defensive mode, disabled extension loading, and the configured busy timeout.

An existing empty or unrelated SQLite file is no longer adopted as a ledger. Callers that relied on
that accidental behavior must choose a new absent path instead. Integrity diagnostics remain a
tuple of strings when the bounded operation completes; callers can now distinguish storage failure
from resource exhaustion by exception type.

## Residual risks

Python 3.14's `sqlite3` API cannot bind the read-only validation and later read-write connection to
one already validated file descriptor. A privileged or concurrently hostile actor can swap a path
component or database file between those opens. PraxisLedger therefore supports a locally owned,
non-concurrently-replaced application directory; it does not claim safe opening of an attacker-
controlled live pathname. Symlink checks reduce accidental traversal but do not close this race.

The instruction budget is deterministic SQLite virtual-machine work, not a wall-clock deadline.
Read and copy access can update filesystem access-time accounting under host mount policy, although
rejection does not change source or sidecar bytes, size, permission bits, modification/change time,
or sidecar topology in the maintained malformed, foreign, forged-schema, and recovery-WAL tests.
Copying main and WAL is not an atomic snapshot against any active writer, including another
repository connection in the same process. Reopening a store while any writer is active is
therefore outside this preflight contract; ADR-003 WAL reader/writer concurrency still applies
after repositories have opened. Simultaneous first creation across separate processes is also
unsupported.

The disposable snapshot directory is mode 0700 and its copied main and WAL files are mode 0600.
Normal return removes it, but abrupt process death or host failure can bypass `TemporaryDirectory`
cleanup and leave a sensitive full-database snapshot under the system temporary directory. This
slice does not discover or remove that crash residue; an operator must treat stale
`praxisledger-sqlite-preflight-*` directories as sensitive local data and remove them only after
confirming that no live preflight owns them.

## Consequences

- Rejected existing files fail before migrations or journal-mode writes.
- Hostile integrity work is bounded and exposes stable storage versus resource failure classes.
- Extension denial and the other exposed defensive controls precede untrusted schema inspection.
- Backup/restore, whole-derived-state replay, compression measurement, and reproducible release
  evidence remain separate PL-08 packages and are not implied by this decision.

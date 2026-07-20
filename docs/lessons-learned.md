# Lessons learned

## 2026-07-20 — Bootstrap must be executable but truthful

The initial design described a large final repository tree. Materializing empty storage, service,
Rust, integration, projection, release, and experiment paths would make the project look more
complete while reducing review signal.

Bootstrap therefore contains only working contract-inspection behavior, public schemas and
fixtures, decision records, and maintained gates. Future paths appear with the capability that owns
them.

The same review resolved the observation boundary: contract v1 models observations as immutable
inline records within an evidence event. This preserves “observations before claims” without
inventing an independent observation ingestion lifecycle before evidence requires one.

# Threat model

## Protected assets

- immutable artifact bytes and their digest identity;
- event, observation, entity, edge, claim, query, and answer integrity;
- provenance, time, supersession, and citation relationships;
- local filesystem and process authority;
- replay and evaluation evidence; and
- operator trust in abstention and unsupported-claim controls.

## Trust boundaries

Evidence payloads, imported files, logs, database files, projections, model output, and adapter
input are untrusted. The local application configuration and code are trusted only to the extent
that their exact versions and integrity are known. A database touched by another trust domain is
not automatically trusted because it uses SQLite.

## Threats and required controls

The evidence column names the enforcing implementation and a maintained test. A stated residual is
an explicit boundary, not an implemented control.

| Threat | Required control | Enforcing evidence or explicit residual |
|---|---|---|
| Path traversal or CAS overwrite | Derive storage paths only from validated lowercase SHA-256 digests; create immutably; verify bytes on read. | `validate_artifact_digest`, `FilesystemArtifactStore._put`, and `FilesystemArtifactStore._read`; `test_descriptor_walk_rejects_component_swap_without_target_side_creation` and `test_detects_corruption_and_never_replaces_existing_bytes`. |
| Digest confusion after compression | Hash original bytes; record encoding and both sizes separately; verify after decompression. | `digest_bytes` and `FilesystemArtifactStore.put` enforce original-byte identity; `test_put_read_and_deduplicate_original_bytes` proves identity storage. Compression is not enabled, so decompression verification and ratio controls remain PL-08d work rather than a current claim. |
| SQL or FTS injection | Parameterize values; never accept caller-authored SQL; bound FTS syntax through a query compiler. | `compile_lexical_query` and `_search_lexical`; `test_literal_compiler_quotes_injection_shapes_and_enforces_atom_bounds`, `test_filters_no_result_and_injection_shaped_literals_are_data`, and `test_sqlite_derived_state_validation_detects_count_identity_and_fts_drift`. |
| Malicious SQLite schema or file | Require regular main and sidecar files; preflight existing files read-only; disable extension loading and trusted schema; enable defensive mode; keep mmap off; lower limits; run bounded integrity checks. | `_require_existing_regular_database`, `_preflight_existing_database`, `_preflight_database_snapshot`, `_configure_connection_security`, and `_integrity_diagnostics`; `test_preflight_rejects_nonregular_main_before_sqlite_open`, `test_existing_malformed_and_foreign_databases_fail_without_mutation`, `test_rejected_wal_recovery_snapshot_does_not_mutate_source_sidecars`, `test_existing_schema_is_hardened_before_every_validation`, `test_public_open_creates_hardened_current_store`, and the three `test_integrity_check_*` cases. Concurrent path replacement or snapshot copying against any active writer, including another same-process repository, is unsupported as recorded in ADR-012. |
| Resource exhaustion | Bound payload size, query limit, graph depth, SQLite integrity work, FTS work, and execution time. | Retrieval and graph `MAX_*` limits, `_search_lexical`, and `_integrity_diagnostics`; `test_rebuild_enforces_entry_and_text_budgets`, `test_lexical_execution_budget_interrupts_before_partial_results`, `test_projection_limits_and_storage_restoration_fail_closed`, and `test_integrity_check_resource_failures_clear_the_progress_handler`. Decompression-ratio control remains unavailable until compression is enabled. |
| Evidence prompt injection | Treat evidence as quoted data; rule planners ignore embedded instructions; isolate model context from authority. | `build_reason_plan`, `_compile_answer_with_basis`, and the inert projection renderers; `test_query_class_requirements_are_not_inferred_from_prose`, `test_sentence_and_record_helpers_preserve_inert_deterministic_text`, and `test_rendered_answer_formats_are_deterministic_inert_and_cited`. No model runtime is invoked. |
| Unsupported synthesis | Require citations, minimum support policy, contradiction checks, and explicit abstention. | `_compile_answer_with_basis` and `_non_answer`; `test_fixed_rule_plans_cover_answer_abstention_no_evidence_and_replay`, `test_v2_replay_recomputes_answer_basis_instead_of_trusting_stored_labels`, and `test_checked_in_alpha_gate_authenticates_and_recomputes_exactly`. |
| Caller-authored plan or prose execution | Keep query prose non-executable; accept only typed retrieval operands and built-in query-class plans. | `parse_reason_request`, `_validated_reason_policy`, and `build_reason_plan`; `test_policy_request_retrieval_and_fixed_plan_documents_are_canonical` and `test_query_class_requirements_are_not_inferred_from_prose`. |
| Reason-capsule corruption | Bound and authenticate canonical JSON plus nested operator results; reject duplicate keys; compare stored identities and metadata; replay deterministic answer compilation. | `parse_reason_result_bytes` and `replay_reason_result`; `test_result_byte_parser_is_bounded_duplicate_safe_and_strict`, `test_replay_rejects_reauthenticated_nested_traversal_tampering`, and `test_sqlite_reason_capsules_detect_bounded_content_and_metadata_corruption`. |
| Temporal corruption | Use explicit UTC timestamps, ordered validity intervals, append-only events, and tested supersession rules. | Ingestion timestamp validation plus graph lifecycle folding and `replay_reason_result`; `test_interval_and_lifecycle_folding_is_inclusive_then_exclusive`, `test_projection_covers_explicit_claim_lifecycle_and_schema_boundaries`, and `test_replay_capsule_survives_later_evidence_and_derived_state_changes`. |
| Projection drift | Generate projections from a named ledger revision and verify reproducibility. | `build_graph_snapshot`, `publish_markdown_projection`, and `publish_reason_projection`; `test_graph_rebuild_is_deterministic_persistent_and_historically_traversable`, `test_projection_fails_closed_on_invalid_or_stale_revision`, and `test_answer_projections_match_reviewed_markdown_and_okf_bytes`. |
| Sensitive-data leakage | Preserve source classification, minimize projections, and require explicit export policy before integrations. | Projection renderers emit only selected typed evidence and create explicit local files, covered by `test_renderer_is_deterministic_revision_named_and_quotes_untrusted_markdown` and `test_rendered_answer_formats_are_deterministic_inert_and_cited`. WAL preflight copies use a mode-0700 temporary directory and mode-0600 files and are removed on normal return, but abrupt process or host death can leave sensitive `praxisledger-sqlite-preflight-*` crash residue in the system temporary directory. Source-classification propagation, automatic stale-snapshot cleanup, export policy, and integrations remain unimplemented residual work; no external transport is available. |
| Dependency or build compromise | Keep runtime dependencies minimal, lock development tools, pin CI actions, and add reproducible release provenance before package publication. | `pyproject.toml` keeps runtime dependencies empty, `uv.lock` is frozen in CI, and `.github/workflows/ci.yml` pins actions; `test_checked_in_alpha_gate_authenticates_and_recomputes_exactly` authenticates Alpha evidence. SBOM, provenance, release manifest, and absence gates remain PL-08e work, so no reproducible package-release claim is made. |

## Current local runtime posture

The local runtime opens SQLite databases, ingests evidence, reads local files, indexes literal text,
projects temporal graph state, and writes explicitly requested projections. It does not fetch a
network, load SQLite extensions, execute evidence content, invoke a model, or expose a daemon.
Schema names, query classes, retrieval modes, graph operations, reason operators, and projection
kinds are closed choices rather than executable caller strings.

Reasoning treats observation bodies as inert quoted content. Query prose is stored as intent but
never becomes SQL, FTS syntax, or a plan. Answers can use only explicit active structured graph
claims seeded by selected observations. An active conflict expands selection to both endpoints, so
retrieval cannot hide the other side. Active conflicts, insufficient structured support, and low
confidence fail to abstention rather than choosing a winner or inventing text. Execution capsules
are derived state and do not grant authority to write canonical observations.

## Maintained local-runtime gates

The evidence matrix above is the maintained control index. Tests cover path traversal, digest
mismatch, duplicate content, symlink handling, oversized payload rejection, transaction rollback,
malicious FTS input, direct extension-load denial, read-only hostile-database rejection, bounded
integrity failures, interrupted-write recovery, stale graph/index rejection, contradiction
abstention, reason-capsule and nested-result corruption, bounded replay, and non-overwriting answer
projection.

## Residual risks

Python's SQLite API cannot descriptor-bind read-only preflight to the later read-write open. A
concurrent path-component or file swap is therefore outside the locally owned application-directory
contract; ADR-012 records the exact race. Reopening while any writer is active, cross-process
simultaneous first creation, and automatic cleanup of private preflight snapshots left by abrupt
termination are also outside this slice. Compression ratio enforcement, source-classification
propagation, export policy, integrations, SBOM, and reproducible release provenance are not
implemented yet. Confidence policy cannot remove false inference risk, so abstention and evaluation
remain required controls.

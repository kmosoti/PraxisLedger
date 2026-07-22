"""Deterministic local-first PraxisLedger CLI."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TextIO, cast

from praxisledger._version import VERSION
from praxisledger.artifacts import DEFAULT_MAX_ARTIFACT_BYTES
from praxisledger.contracts import SCHEMA_NAMES, load_schema, schema_summaries
from praxisledger.evaluation import (
    CorpusValidationError,
    EvaluationCorpus,
    EvaluationInputError,
    parse_evaluation_corpus,
)
from praxisledger.evaluation_adapters import (
    RuntimeEvaluationError,
    RuntimeEvaluationIOError,
    RuntimeEvaluationProfile,
    load_runtime_evaluation_profile,
    runtime_evaluation_failure_document,
)
from praxisledger.evaluation_gates import (
    evaluate_evaluation_gate,
    load_evaluation_gate_policy,
    publish_evaluation_gate_result,
)
from praxisledger.evaluation_runtime import (
    file_digest,
    load_evaluation_suite,
    run_runtime_evaluation_suite,
)
from praxisledger.graph_projection import (
    GraphError,
    GraphProjectionReceipt,
    GraphStorageError,
    ProjectionPolicyError,
    graph_projection_failure_document,
    parse_projection_policy,
)
from praxisledger.graph_traversal import (
    TraversalResult,
    TraversalValidationError,
    parse_traversal_request,
    traversal_failure_document,
)
from praxisledger.ingestion import (
    MAX_JSON_DOCUMENT_BYTES,
    IngestionError,
    IngestionInputError,
    IngestionPayloadTooLargeError,
    IngestionStorageError,
    IngestOperation,
    IngestReceipt,
    ingestion_failure_document,
    parse_json_document,
    validate_artifact_input,
    validate_event_document,
)
from praxisledger.ledger import Ledger
from praxisledger.markdown_projection import (
    ProjectionError,
    ProjectionReceipt,
    projection_failure_document,
)
from praxisledger.reason_projection import (
    ReasonProjectionError,
    ReasonProjectionKind,
    ReasonProjectionReceipt,
    reason_projection_failure_document,
)
from praxisledger.reasoning import (
    ReasoningError,
    ReasoningStorageError,
    ReasoningValidationError,
    ReasonResult,
    parse_reason_request,
    reasoning_failure_document,
)
from praxisledger.retrieval import (
    IndexReceipt,
    RetrievalError,
    RetrievalResult,
    RetrievalStorageError,
    RetrievalValidationError,
    index_failure_document,
    parse_retrieval_request,
    retrieval_failure_document,
)
from praxisledger.status import project_status

_MAX_EVALUATION_CORPUS_BYTES = 4 * 1024 * 1024


def _emit_json(value: Any, *, stream: TextIO | None = None) -> None:
    print(
        json.dumps(
            value, allow_nan=False, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ),
        file=stream,
    )


def _status(args: argparse.Namespace) -> int:
    status = project_status()
    if args.output_format == "json":
        _emit_json(status)
    else:
        print(f"{status['project']} {status['version']} ({status['milestone']})")
        print(f"implemented: {', '.join(status['implemented'])}")
        print(f"planned: {', '.join(status['planned'])}")
    return 0


def _schemas_list(args: argparse.Namespace) -> int:
    summaries = [summary.as_dict() for summary in schema_summaries()]
    if args.output_format == "json":
        _emit_json(
            {
                "schema_version": "praxisledger.schema-catalog/v1",
                "schemas": summaries,
            }
        )
    else:
        for summary in summaries:
            print(f"{summary['name']}: {summary['id']}")
    return 0


def _schemas_show(args: argparse.Namespace) -> int:
    _emit_json(load_schema(args.name))
    return 0


def _read_bounded(path_value: str, maximum: int, label: str) -> bytes:
    path = Path(path_value)
    descriptor: int | None = None
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise IngestionInputError(f"{label} path is not a regular file: {path}")
        chunks: list[bytes] = []
        remaining = maximum + 1
        while remaining:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError as error:
        raise IngestionInputError(f"cannot read {label} file {path}") from error
    finally:
        if descriptor is not None:
            os.close(descriptor)
    value = b"".join(chunks)
    if len(value) > maximum:
        raise IngestionPayloadTooLargeError(
            f"{label} file exceeds the {maximum}-byte input limit: {path}"
        )
    return value


def _emit_ingest_success(receipt: IngestReceipt, output_format: str) -> int:
    if output_format == "json":
        _emit_json(receipt.as_dict())
    else:
        print(
            f"{receipt.operation} {receipt.disposition} {receipt.record_id} "
            f"{receipt.record_fingerprint}"
        )
    return 0


def _emit_ingest_failure(
    operation: IngestOperation, error: IngestionError, output_format: str
) -> int:
    if output_format == "json":
        _emit_json(ingestion_failure_document(operation, error), stream=sys.stderr)
    else:
        print(f"{error.code}: {error}", file=sys.stderr)
    return error.exit_code


def _ingest_artifact(args: argparse.Namespace) -> int:
    operation: IngestOperation = "artifact"
    try:
        document_bytes = _read_bounded(args.document, MAX_JSON_DOCUMENT_BYTES, "artifact document")
        document = parse_json_document(document_bytes, source="artifact document")
        content = _read_bounded(args.content, DEFAULT_MAX_ARTIFACT_BYTES, "artifact content")
        validate_artifact_input(document, content)
        with Ledger.open(args.application_directory) as ledger:
            receipt = ledger.ingest_artifact(document, content)
    except IngestionError as error:
        return _emit_ingest_failure(operation, error, args.output_format)
    except (OSError, RuntimeError, ValueError) as error:
        failure = IngestionStorageError(f"could not open or use the local ledger: {error}")
        return _emit_ingest_failure(operation, failure, args.output_format)
    return _emit_ingest_success(receipt, args.output_format)


def _ingest_event(args: argparse.Namespace) -> int:
    operation: IngestOperation = "evidence_event"
    try:
        document_bytes = _read_bounded(args.document, MAX_JSON_DOCUMENT_BYTES, "event document")
        document = parse_json_document(document_bytes, source="event document")
        validate_event_document(document)
        with Ledger.open(args.application_directory) as ledger:
            receipt = ledger.ingest_event(document)
    except IngestionError as error:
        return _emit_ingest_failure(operation, error, args.output_format)
    except (OSError, RuntimeError, ValueError) as error:
        failure = IngestionStorageError(f"could not open or use the local ledger: {error}")
        return _emit_ingest_failure(operation, failure, args.output_format)
    return _emit_ingest_success(receipt, args.output_format)


def _add_ingest_output_format(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("json", "text"),
        default="json",
        help="Output format (default: json).",
    )


def _add_output_format(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("json", "text"),
        default="json",
        help="Output format (default: json).",
    )


def _retrieve(args: argparse.Namespace) -> int:
    request_id: str | None = None
    try:
        try:
            raw_document = _read_bounded(args.request, MAX_JSON_DOCUMENT_BYTES, "retrieval request")
            document = parse_json_document(raw_document, source="retrieval request")
        except IngestionError as error:
            raise RetrievalValidationError(str(error)) from error
        candidate_id = document.get("request_id")
        request_id = candidate_id if isinstance(candidate_id, str) else None
        request = parse_retrieval_request(document)
        with Ledger.open(args.application_directory) as ledger:
            result = ledger.retrieve(request)
    except RetrievalError as error:
        if args.output_format == "json":
            _emit_json(retrieval_failure_document(error, request_id=request_id), stream=sys.stderr)
        else:
            print(f"{error.code}: {error}", file=sys.stderr)
        return error.exit_code
    except (OSError, RuntimeError, ValueError) as error:
        failure = RetrievalStorageError(f"could not open or use the local ledger: {error}")
        if args.output_format == "json":
            _emit_json(
                retrieval_failure_document(failure, request_id=request_id), stream=sys.stderr
            )
        else:
            print(f"{failure.code}: {failure}", file=sys.stderr)
        return failure.exit_code
    return _emit_retrieval_success(result, args.output_format)


def _emit_retrieval_success(result: RetrievalResult, output_format: str) -> int:
    if output_format == "json":
        _emit_json(result.as_dict())
    else:
        print(
            f"{result.request_id} {result.ledger_revision} "
            f"{len(result.hits)} hits {result.result_fingerprint}"
        )
        for hit in result.hits:
            print(f"{hit.rank}\t{hit.source_ref}\t{','.join(hit.stages)}")
    return 0


def _index_rebuild(args: argparse.Namespace) -> int:
    try:
        with Ledger.open(args.application_directory) as ledger:
            receipt = ledger.rebuild_index()
    except RetrievalError as error:
        if args.output_format == "json":
            _emit_json(index_failure_document(error), stream=sys.stderr)
        else:
            print(f"{error.code}: {error}", file=sys.stderr)
        return error.exit_code
    except (OSError, RuntimeError, ValueError) as error:
        failure = RetrievalStorageError(f"could not open or use the local ledger: {error}")
        if args.output_format == "json":
            _emit_json(index_failure_document(failure), stream=sys.stderr)
        else:
            print(f"{failure.code}: {failure}", file=sys.stderr)
        return failure.exit_code
    return _emit_index_success(receipt, args.output_format)


def _emit_index_success(receipt: IndexReceipt, output_format: str) -> int:
    if output_format == "json":
        _emit_json(receipt.as_dict())
    else:
        print(
            f"rebuild {receipt.ledger_revision} {receipt.entry_count} entries "
            f"{receipt.index_fingerprint}"
        )
    return 0


def _project_markdown(args: argparse.Namespace) -> int:
    try:
        with Ledger.open(args.application_directory) as ledger:
            receipt = ledger.project_markdown(args.ledger_revision, args.output)
    except (ProjectionError, RetrievalError) as error:
        if args.output_format == "json":
            _emit_json(projection_failure_document(error), stream=sys.stderr)
        else:
            print(f"{error.code}: {error}", file=sys.stderr)
        return error.exit_code
    except (OSError, RuntimeError, ValueError) as error:
        failure = ProjectionError(f"could not open or use the local ledger: {error}")
        if args.output_format == "json":
            _emit_json(projection_failure_document(failure), stream=sys.stderr)
        else:
            print(f"{failure.code}: {failure}", file=sys.stderr)
        return failure.exit_code
    return _emit_projection_success(receipt, args.output_format)


def _emit_projection_success(receipt: ProjectionReceipt, output_format: str) -> int:
    if output_format == "json":
        _emit_json(receipt.as_dict())
    else:
        print(
            f"markdown {receipt.ledger_revision} {receipt.byte_size} bytes "
            f"{receipt.content_digest} {receipt.output_path}"
        )
    return 0


def _graph_rebuild(args: argparse.Namespace) -> int:
    try:
        try:
            raw_document = _read_bounded(args.policy, MAX_JSON_DOCUMENT_BYTES, "graph policy")
            document = parse_json_document(raw_document, source="graph policy")
        except IngestionError as error:
            raise ProjectionPolicyError(str(error)) from error
        policy = parse_projection_policy(document)
        with Ledger.open(args.application_directory) as ledger:
            receipt = ledger.rebuild_graph(policy)
    except GraphError as error:
        if args.output_format == "json":
            _emit_json(graph_projection_failure_document(error), stream=sys.stderr)
        else:
            print(f"{error.code}: {error}", file=sys.stderr)
        return error.exit_code
    except (OSError, RuntimeError, ValueError) as error:
        failure = GraphStorageError(f"could not open or use the local ledger: {error}")
        if args.output_format == "json":
            _emit_json(graph_projection_failure_document(failure), stream=sys.stderr)
        else:
            print(f"{failure.code}: {failure}", file=sys.stderr)
        return failure.exit_code
    return _emit_graph_projection_success(receipt, args.output_format)


def _emit_graph_projection_success(receipt: GraphProjectionReceipt, output_format: str) -> int:
    if output_format == "json":
        _emit_json(receipt.as_dict())
    else:
        print(
            f"rebuild {receipt.ledger_revision} {receipt.entity_count} entities "
            f"{receipt.edge_count} edges {receipt.claim_count} claims "
            f"{receipt.conflict_count} conflicts {receipt.graph_fingerprint}"
        )
    return 0


def _graph_traverse(args: argparse.Namespace) -> int:
    try:
        try:
            raw_document = _read_bounded(args.request, MAX_JSON_DOCUMENT_BYTES, "traversal request")
            document = parse_json_document(raw_document, source="traversal request")
        except IngestionError as error:
            raise TraversalValidationError(str(error)) from error
        request = parse_traversal_request(document)
        with Ledger.open(args.application_directory) as ledger:
            result = ledger.traverse_graph(request)
    except GraphError as error:
        if args.output_format == "json":
            _emit_json(traversal_failure_document(error), stream=sys.stderr)
        else:
            print(f"{error.code}: {error}", file=sys.stderr)
        return error.exit_code
    except (OSError, RuntimeError, ValueError) as error:
        failure = GraphStorageError(f"could not open or use the local ledger: {error}")
        if args.output_format == "json":
            _emit_json(traversal_failure_document(failure), stream=sys.stderr)
        else:
            print(f"{failure.code}: {failure}", file=sys.stderr)
        return failure.exit_code
    return _emit_graph_traversal_success(result, args.output_format)


def _emit_graph_traversal_success(result: TraversalResult, output_format: str) -> int:
    if output_format == "json":
        _emit_json(result.as_dict())
    else:
        print(
            f"{result.request_id} {result.graph_fingerprint} {result.as_of} "
            f"{len(result.entities)} entities {len(result.edges)} edges "
            f"{len(result.claims)} claims {result.result_fingerprint}"
        )
    return 0


def _reason(args: argparse.Namespace) -> int:
    request_id: str | None = None
    try:
        with Ledger.open(args.application_directory) as ledger:
            if args.replay is not None:
                result = ledger.replay_reasoning(args.replay)
            else:
                try:
                    raw_document = _read_bounded(
                        args.request, MAX_JSON_DOCUMENT_BYTES, "reason request"
                    )
                    document = parse_json_document(raw_document, source="reason request")
                except IngestionError as error:
                    raise ReasoningValidationError(str(error)) from error
                candidate_id = document.get("request_id")
                request_id = candidate_id if isinstance(candidate_id, str) else None
                result = ledger.reason(parse_reason_request(document))
    except (ReasoningError, RetrievalError, GraphError) as error:
        if args.output_format == "json":
            _emit_json(reasoning_failure_document(error, request_id=request_id), stream=sys.stderr)
        else:
            print(f"{error.code}: {error}", file=sys.stderr)
        return error.exit_code
    except (OSError, RuntimeError, ValueError) as error:
        failure = ReasoningStorageError(f"could not open or use the local ledger: {error}")
        if args.output_format == "json":
            _emit_json(
                reasoning_failure_document(failure, request_id=request_id), stream=sys.stderr
            )
        else:
            print(f"{failure.code}: {failure}", file=sys.stderr)
        return failure.exit_code
    return _emit_reason_success(result, args.output_format)


def _emit_reason_success(result: ReasonResult, output_format: str) -> int:
    if output_format == "json":
        _emit_json(result.as_dict())
    else:
        print(
            f"{result.execution_id} {result.answer.status} {result.ledger_revision} "
            f"{len(result.answer.citations)} citations {result.result_fingerprint}"
        )
    return 0


def _project_reasoning(args: argparse.Namespace) -> int:
    kind = cast(ReasonProjectionKind, args.kind)
    try:
        with Ledger.open(args.application_directory) as ledger:
            receipt = ledger.project_reasoning(
                args.execution_id,
                args.ledger_revision,
                kind,
                args.output,
            )
    except (ReasonProjectionError, ReasoningError) as error:
        if args.output_format == "json":
            _emit_json(reason_projection_failure_document(kind, error), stream=sys.stderr)
        else:
            print(f"{error.code}: {error}", file=sys.stderr)
        return error.exit_code
    except (OSError, RuntimeError, ValueError) as error:
        failure = ReasonProjectionError(f"could not open or use the local ledger: {error}")
        if args.output_format == "json":
            _emit_json(reason_projection_failure_document(kind, failure), stream=sys.stderr)
        else:
            print(f"{failure.code}: {failure}", file=sys.stderr)
        return failure.exit_code
    return _emit_reason_projection_success(receipt, args.output_format)


def _emit_reason_projection_success(receipt: ReasonProjectionReceipt, output_format: str) -> int:
    if output_format == "json":
        _emit_json(receipt.as_dict())
    else:
        print(
            f"{receipt.projection_kind} {receipt.execution_id} {receipt.byte_size} bytes "
            f"{receipt.content_digest} {receipt.output_path}"
        )
    return 0


def _evaluation_inputs(
    corpus_path: str, profile_path: str
) -> tuple[EvaluationCorpus, RuntimeEvaluationProfile, str]:
    try:
        payload = _read_bounded(corpus_path, _MAX_EVALUATION_CORPUS_BYTES, "evaluation corpus")
        document: object = json.loads(payload.decode("utf-8"))
        corpus = parse_evaluation_corpus(document)
    except (IngestionError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeEvaluationError(
            f"evaluation corpus must be bounded UTF-8 JSON: {error}"
        ) from error
    except (CorpusValidationError, EvaluationInputError) as error:
        raise RuntimeEvaluationError(str(error)) from error
    profile = load_runtime_evaluation_profile(profile_path, corpus)
    physical_digest = file_digest(corpus_path, maximum=_MAX_EVALUATION_CORPUS_BYTES)
    return corpus, profile, physical_digest


def _require_reproducible_path(value: str, label: str) -> None:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        raise RuntimeEvaluationError(
            f"{label} must be a relative path without parent traversal for reproducible provenance"
        )


def _emit_runtime_failure(error: RuntimeEvaluationError, output_format: str) -> int:
    if output_format == "json":
        _emit_json(runtime_evaluation_failure_document(error), stream=sys.stderr)
    else:
        print(f"{error.code}: {error}", file=sys.stderr)
    return error.exit_code


def _evaluate_run_suite(args: argparse.Namespace) -> int:
    try:
        for value, label in (
            (args.corpus, "corpus path"),
            (args.profile, "profile path"),
            (args.output_directory, "output directory"),
        ):
            _require_reproducible_path(value, label)
        corpus, profile, corpus_digest = _evaluation_inputs(args.corpus, args.profile)
        with tempfile.TemporaryDirectory(prefix="praxisledger-evaluation-") as scratch:
            suite = run_runtime_evaluation_suite(
                corpus,
                profile,
                source_revision=args.source_revision,
                corpus_file_digest=corpus_digest,
                application_root=Path(scratch) / "applications",
                output_directory=args.output_directory,
                commands=(args.recorded_argv,),
            )
    except RuntimeEvaluationError as error:
        return _emit_runtime_failure(error, args.output_format)
    except (OSError, RuntimeError, ValueError) as error:
        return _emit_runtime_failure(
            RuntimeEvaluationIOError(f"could not execute runtime evaluation: {error}"),
            args.output_format,
        )
    if args.output_format == "json":
        _emit_json(suite.as_dict())
    else:
        print(
            f"{suite.suite_id} {suite.source_revision} {len(suite.reports)} treatments "
            f"{suite.suite_fingerprint}"
        )
    return 0


def _evaluate_verify_suite(args: argparse.Namespace) -> int:
    try:
        corpus, profile, corpus_digest = _evaluation_inputs(args.corpus, args.profile)
        suite = load_evaluation_suite(
            args.suite,
            corpus,
            corpus_file_digest=corpus_digest,
            runtime_profile=profile,
        )
    except RuntimeEvaluationError as error:
        return _emit_runtime_failure(error, args.output_format)
    except (OSError, RuntimeError, ValueError) as error:
        return _emit_runtime_failure(
            RuntimeEvaluationIOError(f"could not verify runtime evaluation suite: {error}"),
            args.output_format,
        )
    receipt = {
        "schema_version": "praxisledger.evaluation_suite_verification/v1",
        "ok": True,
        "suite_id": suite.suite_id,
        "source_revision": suite.source_revision,
        "corpus_digest": suite.corpus_digest,
        "suite_fingerprint": suite.suite_fingerprint,
        "report_count": len(suite.reports),
    }
    if args.output_format == "json":
        _emit_json(receipt)
    else:
        print(f"verified {suite.suite_id} {len(suite.reports)} reports {suite.suite_fingerprint}")
    return 0


def _evaluate_gate(args: argparse.Namespace) -> int:
    try:
        corpus, profile, corpus_digest = _evaluation_inputs(args.corpus, args.profile)
        suite = load_evaluation_suite(
            args.suite,
            corpus,
            corpus_file_digest=corpus_digest,
            runtime_profile=profile,
        )
        policy = load_evaluation_gate_policy(args.policy)
        result = evaluate_evaluation_gate(suite, policy)
        if args.output is not None:
            publish_evaluation_gate_result(result, args.output)
    except RuntimeEvaluationError as error:
        return _emit_runtime_failure(error, args.output_format)
    except (OSError, RuntimeError, ValueError) as error:
        return _emit_runtime_failure(
            RuntimeEvaluationIOError(f"could not evaluate runtime gate: {error}"),
            args.output_format,
        )
    if args.output_format == "json":
        _emit_json(result.as_dict())
    else:
        print(
            f"{result.status} {result.policy_id} {len(result.checks)} checks "
            f"{result.result_fingerprint}"
        )
    return 0 if result.status == "passed" else 6


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI parser without side effects."""

    parser = argparse.ArgumentParser(
        prog="praxisledger",
        description="Use the local PraxisLedger SDK and inspect its versioned contracts.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    commands = parser.add_subparsers(dest="command", required=True)

    status = commands.add_parser("status", help="Report implemented and planned capabilities.")
    status.add_argument(
        "--format",
        dest="output_format",
        choices=("json", "text"),
        default="json",
        help="Output format (default: json).",
    )
    status.set_defaults(handler=_status)

    schemas = commands.add_parser("schemas", help="Inspect versioned public contracts.")
    schema_commands = schemas.add_subparsers(dest="schema_command", required=True)

    list_command = schema_commands.add_parser("list", help="List bundled schemas.")
    list_command.add_argument(
        "--format",
        dest="output_format",
        choices=("json", "text"),
        default="json",
        help="Output format (default: json).",
    )
    list_command.set_defaults(handler=_schemas_list)

    show_command = schema_commands.add_parser("show", help="Print one bundled schema.")
    show_command.add_argument("name", choices=SCHEMA_NAMES)
    show_command.set_defaults(handler=_schemas_show)

    evaluate = commands.add_parser(
        "evaluate", help="Run, authenticate, and gate frozen runtime evaluations."
    )
    evaluate_commands = evaluate.add_subparsers(dest="evaluate_command", required=True)
    run_suite = evaluate_commands.add_parser(
        "run-suite", help="Run the fixed seven-treatment runtime suite once."
    )
    run_suite.add_argument("--corpus", required=True, help="Frozen corpus JSON path.")
    run_suite.add_argument("--profile", required=True, help="Runtime-profile-v1 JSON path.")
    run_suite.add_argument(
        "--source-revision", required=True, help="Exact 40-character lowercase source commit."
    )
    run_suite.add_argument(
        "--output-directory", required=True, help="Fresh report-bundle directory."
    )
    _add_output_format(run_suite)
    run_suite.set_defaults(handler=_evaluate_run_suite)

    verify_suite = evaluate_commands.add_parser(
        "verify-suite", help="Authenticate a suite and every referenced report."
    )
    verify_suite.add_argument("--corpus", required=True, help="Frozen corpus JSON path.")
    verify_suite.add_argument("--profile", required=True, help="Runtime-profile-v1 JSON path.")
    verify_suite.add_argument("--suite", required=True, help="Evaluation-suite-v1 JSON path.")
    _add_output_format(verify_suite)
    verify_suite.set_defaults(handler=_evaluate_verify_suite)

    gate = evaluate_commands.add_parser(
        "gate", help="Apply an authenticated metric policy to an authenticated suite."
    )
    gate.add_argument("--corpus", required=True, help="Frozen corpus JSON path.")
    gate.add_argument("--profile", required=True, help="Runtime-profile-v1 JSON path.")
    gate.add_argument("--suite", required=True, help="Evaluation-suite-v1 JSON path.")
    gate.add_argument("--policy", required=True, help="Evaluation-gate-policy-v1 JSON path.")
    gate.add_argument("--output", help="Optional fresh gate-result-v1 JSON path.")
    _add_output_format(gate)
    gate.set_defaults(handler=_evaluate_gate)

    ingest = commands.add_parser("ingest", help="Ingest canonical artifacts and evidence events.")
    ingest_commands = ingest.add_subparsers(dest="ingest_command", required=True)

    artifact = ingest_commands.add_parser("artifact", help="Ingest artifact bytes and metadata.")
    artifact.add_argument(
        "--application-directory", required=True, help="Local ledger application directory."
    )
    artifact.add_argument("--document", required=True, help="Artifact-v1 JSON document path.")
    artifact.add_argument("--content", required=True, help="Original artifact byte path.")
    _add_ingest_output_format(artifact)
    artifact.set_defaults(handler=_ingest_artifact)

    event = ingest_commands.add_parser("event", help="Ingest one evidence-event document.")
    event.add_argument(
        "--application-directory", required=True, help="Local ledger application directory."
    )
    event.add_argument("--document", required=True, help="Evidence-event-v1 JSON document path.")
    _add_ingest_output_format(event)
    event.set_defaults(handler=_ingest_event)

    retrieve = commands.add_parser("retrieve", help="Retrieve exact and lexical evidence.")
    retrieve.add_argument(
        "--application-directory", required=True, help="Local ledger application directory."
    )
    retrieve.add_argument(
        "--request", required=True, help="Retrieval-request-v1 JSON document path."
    )
    _add_output_format(retrieve)
    retrieve.set_defaults(handler=_retrieve)

    index = commands.add_parser("index", help="Manage rebuildable derived indexes.")
    index_commands = index.add_subparsers(dest="index_command", required=True)
    rebuild = index_commands.add_parser("rebuild", help="Rebuild the complete FTS5 index.")
    rebuild.add_argument(
        "--application-directory", required=True, help="Local ledger application directory."
    )
    _add_output_format(rebuild)
    rebuild.set_defaults(handler=_index_rebuild)

    project = commands.add_parser("project", help="Create deterministic evidence projections.")
    project_commands = project.add_subparsers(dest="project_command", required=True)
    markdown = project_commands.add_parser(
        "markdown", help="Create a revision-bound Markdown projection."
    )
    markdown.add_argument(
        "--application-directory", required=True, help="Local ledger application directory."
    )
    markdown.add_argument(
        "--ledger-revision", required=True, help="Current sha256 ledger revision."
    )
    markdown.add_argument("--output", required=True, help="New Markdown output path.")
    _add_output_format(markdown)
    markdown.set_defaults(handler=_project_markdown)

    reasoning_projection = project_commands.add_parser(
        "reasoning", help="Project one stored reasoning execution as Markdown or OKF v0.1."
    )
    reasoning_projection.add_argument(
        "--application-directory", required=True, help="Local ledger application directory."
    )
    reasoning_projection.add_argument(
        "--execution-id", required=True, help="Stored exec_ reasoning execution identity."
    )
    reasoning_projection.add_argument(
        "--ledger-revision", required=True, help="Exact execution sha256 ledger revision."
    )
    reasoning_projection.add_argument(
        "--kind",
        choices=("markdown", "okf_v0.1"),
        required=True,
        help="Projection format.",
    )
    reasoning_projection.add_argument("--output", required=True, help="New output file path.")
    _add_output_format(reasoning_projection)
    reasoning_projection.set_defaults(handler=_project_reasoning)

    graph = commands.add_parser("graph", help="Project and traverse the temporal graph.")
    graph_commands = graph.add_subparsers(dest="graph_command", required=True)
    graph_rebuild = graph_commands.add_parser(
        "rebuild", help="Rebuild the complete revision-bound temporal graph."
    )
    graph_rebuild.add_argument(
        "--application-directory", required=True, help="Local ledger application directory."
    )
    graph_rebuild.add_argument(
        "--policy", required=True, help="Projection-policy-v1 JSON document path."
    )
    _add_output_format(graph_rebuild)
    graph_rebuild.set_defaults(handler=_graph_rebuild)

    graph_traverse = graph_commands.add_parser(
        "traverse", help="Traverse one exact temporal graph snapshot."
    )
    graph_traverse.add_argument(
        "--application-directory", required=True, help="Local ledger application directory."
    )
    graph_traverse.add_argument(
        "--request", required=True, help="Traversal-request-v1 JSON document path."
    )
    _add_output_format(graph_traverse)
    graph_traverse.set_defaults(handler=_graph_traverse)

    reason = commands.add_parser(
        "reason", help="Execute or replay one fixed rule-planned reasoning request."
    )
    reason.add_argument(
        "--application-directory", required=True, help="Local ledger application directory."
    )
    reason_input = reason.add_mutually_exclusive_group(required=True)
    reason_input.add_argument("--request", help="Reason-request-v1 JSON document path.")
    reason_input.add_argument("--replay", help="Stored exec_ reasoning execution identity.")
    _add_output_format(reason)
    reason.set_defaults(handler=_reason)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""

    command_arguments = tuple(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(command_arguments)
    args.recorded_argv = ("praxisledger", *command_arguments)
    handler = cast(Callable[[argparse.Namespace], int], args.handler)
    return handler(args)

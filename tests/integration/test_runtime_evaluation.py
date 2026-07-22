import hashlib
import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from praxisledger.evaluation import fingerprint_document, load_evaluation_corpus
from praxisledger.evaluation_adapters import TREATMENTS, load_runtime_evaluation_profile
from praxisledger.evaluation_gates import evaluate_evaluation_gate, parse_evaluation_gate_policy
from praxisledger.evaluation_runtime import load_evaluation_suite, run_runtime_evaluation_suite
from praxisledger.ledger import Ledger

REPO_ROOT = Path(__file__).parents[2]
CORPUS_PATH = REPO_ROOT / "fixtures/evaluation/corpus-v1.json"
PROFILE_PATH = REPO_ROOT / "config/evaluation/runtime-profile-v1.json"
SOURCE_REVISION = "0123456789abcdef0123456789abcdef01234567"


def test_frozen_corpus_runs_through_every_real_runtime_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus_bytes = CORPUS_PATH.read_bytes()
    physical_digest = "sha256:" + hashlib.sha256(corpus_bytes).hexdigest()
    corpus = load_evaluation_corpus(CORPUS_PATH)
    profile = load_runtime_evaluation_profile(PROFILE_PATH, corpus)
    calls = {
        "ingest_event": 0,
        "rebuild_index": 0,
        "rebuild_graph": 0,
        "retrieve": 0,
        "traverse_graph": 0,
        "reason": 0,
    }

    for name in calls:
        original = getattr(Ledger, name)

        def wrapper(*args: Any, _name: str = name, _original: Any = original, **kwargs: Any) -> Any:
            calls[_name] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(Ledger, name, wrapper)

    def clock_factory(_: str) -> Any:
        values = itertools.count(2_000_000_000, 3_000_000)
        return lambda: next(values)

    suite = run_runtime_evaluation_suite(
        corpus,
        profile,
        source_revision=SOURCE_REVISION,
        corpus_file_digest=physical_digest,
        application_root=tmp_path / "temporary-ledgers",
        output_directory=tmp_path / "reports",
        commands=(("praxisledger", "evaluate", "run-suite"),),
        clock_ns_factory=clock_factory,
    )
    assert calls["ingest_event"] > len(corpus.cases) * len(TREATMENTS)
    assert calls["rebuild_index"] == len(corpus.cases) * len(TREATMENTS)
    assert calls["rebuild_graph"] == len(corpus.cases) * len(TREATMENTS)
    assert calls["retrieve"] >= len(corpus.cases) * 7
    assert calls["traverse_graph"] >= len(corpus.cases) * 3
    assert calls["reason"] == len(corpus.cases)
    assert not (tmp_path / "temporary-ledgers").exists()
    assert CORPUS_PATH.read_bytes() == corpus_bytes

    authenticated = load_evaluation_suite(
        tmp_path / "reports/suite.json",
        corpus,
        corpus_file_digest=physical_digest,
        runtime_profile=profile,
    )
    assert authenticated == suite
    assert suite.reports[0].metrics()["evidence_precision_at_k"] == 0.8125
    assert suite.reports[1].metrics()["evidence_precision_at_k"] == 0.9375
    assert suite.reports[-1].metrics()["exact_match_rate"] == 0.0
    assert suite.reports[-1].metrics()["brier_score"] is None
    report = json.loads((tmp_path / "reports/rule-reasoning.json").read_text())
    assert report["metrics"]["calibration_case_count"] == 0
    assert any(item["realized_failure_labels"] for item in report["case_outcomes"])
    assert str(tmp_path) not in suite.to_json()

    policy_document = {
        "schema_version": "praxisledger.evaluation_gate_policy/v1",
        "policy_id": "integration-advisory-policy-v1",
        "corpus_id": corpus.corpus_id,
        "corpus_digest": corpus.digest,
        "suite_id": suite.suite_id,
        "required_treatments": list(TREATMENTS),
        "latency_mode": "advisory",
        "rules": [
            {
                "treatment": "rule-reasoning",
                "metric": "latency.p95_ms",
                "comparator": "maximum",
                "threshold": 3.0,
                "enforcement": "advisory",
            }
        ],
        "regressions": [],
    }
    policy_document["policy_fingerprint"] = fingerprint_document(policy_document)
    result = evaluate_evaluation_gate(suite, parse_evaluation_gate_policy(policy_document))
    assert result.status == "passed"
    assert result.checks[0].enforcement == "advisory"

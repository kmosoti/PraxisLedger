"""Deterministic Bootstrap CLI."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Sequence
from typing import Any, cast

from praxisledger._version import VERSION
from praxisledger.contracts import SCHEMA_NAMES, load_schema, schema_summaries
from praxisledger.status import project_status


def _emit_json(value: Any) -> None:
    print(json.dumps(value, separators=(",", ":"), sort_keys=True))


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


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI parser without side effects."""

    parser = argparse.ArgumentParser(
        prog="praxisledger",
        description="Inspect the PraxisLedger Bootstrap contracts.",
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

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""

    args = build_parser().parse_args(argv)
    handler = cast(Callable[[argparse.Namespace], int], args.handler)
    return handler(args)

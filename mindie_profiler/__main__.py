"""Progressive CLI for the compact MindIE profiler core.

[Role]
  Expose explicit subcommands — ``inventory``, ``analyze``, ``correlate``,
  ``compare``, ``sql``, offline ``camodel``, the ``fabric-probe`` planner and
  the standalone ``bench`` group — plus a legacy no-subcommand ``analyze``
  form.  Parse explicit windows, ranks, source preferences, and bounded query
  limits, then print or atomically write JSON.

[Invariants]
  * No command infers a step from kernel rows; absent windows are a usage
    error unless ``--full-range`` is explicit.
  * ``analyze`` computes content SHA256 only with ``--hash``; the default
    identity is path+size_bytes+mtime_ns+schema_version.
  * ``sql`` is read-only and bounded; a limit overflow is an error, never a
    silent truncation.
  * ``bench`` dispatches lazily and imports no torch runtime at parse time.
  * Errors are reported with a non-zero exit code and an actionable message.

[Timeouts & Locks]
  Delegates bounded budgets to ``analyze_profile``, ``inventory_profile``,
  ``correlate_profile``, and ``run_sql``.

[Side-Effect Policy]
  Reads sources; writes only the requested ``--output`` JSON.  No network.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import __version__
from .events import ProfilerError, ProfilerUsageError, remote_guide_hint
from .segment import load_steps_file, parse_step_windows, parse_windows

SUBCOMMANDS = (
    "inventory",
    "analyze",
    "correlate",
    "compare",
    "sql",
    "memory",
    "kernels",
    "export-sim-case",
    "capture",
    "inspect-op",
    "inspect-op-abi",
    "repro-op",
    "fabric-probe",
    "aclgraph",
    "version",
    "doctor",
    "bench",
)
_RESEARCH_SUBCOMMANDS = ("camodel",)
_HIDDEN_SUBCOMMANDS = ("research", "camodel")


def _jobs_value(raw: str) -> int | None:
    if raw is None or str(raw).strip().lower() == "auto":
        return None
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--jobs must be a positive integer or 'auto'") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("--jobs must be a positive integer or 'auto'")
    return value


def _add_analyze_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--root", "--remote-root", dest="root", required=True,
        help="profiling root, rank dir, DB, or kernel_details.csv",
    )
    parser.add_argument("--rank", action="append", default=None, help="rank id or numeric rank index (repeatable)")
    parser.add_argument(
        "--step-window", "--step", dest="step_window", action="append", default=[],
        metavar="STEP=START:END", help="explicit step window in --unit (repeatable)",
    )
    parser.add_argument(
        "--window", "--time-window", dest="window", action="append", default=[],
        metavar="START:END", help="unlabelled explicit time window in --unit (repeatable)",
    )
    parser.add_argument("--steps-file", default=None, help="JSON steps file with explicit step windows")
    parser.add_argument("--full-range", action="store_true", help="explicitly analyze each source's full captured range")
    parser.add_argument("--auto-step", action="store_true",
                        help="select post-warmup steady native STEP_TIME / ProfilerStep# steps per rank")
    parser.add_argument("--jobs", type=_jobs_value, default=None,
                        help="bounded rank-parallel jobs (an integer, or 'auto')")
    parser.add_argument("--unit", choices=("us", "ns", "ms"), default="us", help="unit for window bounds (default us)")
    parser.add_argument("--source", choices=("auto", "db", "csv"), default="auto", help="source preference")
    parser.add_argument("--output", default=None, help="write JSON here (atomic); otherwise print to stdout")
    parser.add_argument("--top", type=int, default=8, help="number of hotspot rows (default 8)")
    parser.add_argument(
        "--group-by", choices=("variant", "kernel"), default="variant",
        help="hotspot grouping: shape/dtype/format variant (default) or kernel name",
    )
    parser.add_argument("--max-rows", type=int, default=1_000_000, help="per-window row budget")
    parser.add_argument("--query-timeout-s", type=float, default=20.0, help="sqlite query deadline")
    parser.add_argument("--csv-timeout-s", type=float, default=30.0, help="CSV scan deadline")
    parser.add_argument("--hash", action="store_true", help="compute content SHA256 for source identity")
    parser.add_argument("--no-hash", dest="hash", action="store_false", help=argparse.SUPPRESS)
    parser.add_argument("--request-wall-ms", type=float, default=None, help="external request wall time (measured)")
    parser.add_argument(
        "--aic-count",
        type=int,
        default=None,
        help="declared physical AIC count (for example 32); not inferred from sampled Block Num",
    )
    parser.add_argument(
        "--deployment-image-id",
        default=None,
        help=(
            "exact deployment OCI image digest for source classification; "
            "a same-capture status.json prepare record takes precedence"
        ),
    )
    parser.add_argument(
        "--sparse-geometry",
        default=None,
        help=(
            "JSON geometry binding for the saturated sparse SFA MTE1 service "
            "(q_len/context/kv_len/causal/owners/g/dq/dv/s2_tile/hardware)"
        ),
    )
    parser.add_argument("--mode", choices=("inference", "training", "rl"), default=None, help="explicit workload mode")
    parser.add_argument("--framework", default=None, help="scene framework, e.g. vllm-ascend")
    parser.add_argument("--phase", default=None, help="scene phase, e.g. prefill/decode")
    parser.add_argument("--tp", type=int, default=None, help="tensor parallel size")
    parser.add_argument("--dp", type=int, default=None, help="data parallel size")
    parser.add_argument("--graph-mode", default=None, help="graph mode, e.g. piecewise_graph")
    parser.add_argument("--clock-domain", default=None, help="clock domain, e.g. syscnt_aligned")
    parser.add_argument("--input-signature", default=None, help="identity of the profiled workload and inputs")
    parser.add_argument("--hardware", default=None,
                        help="declared Ascend SKU/alias (a2/a3/a5 or exact SKU) for Roofline modeling")
    parser.add_argument("--sim-case", default=None,
                        help="mindie-sim five-key Case JSON for structure/cohort ingress")
    parser.add_argument("--tokens", type=int, default=None,
                        help="explicit structure execution tokens per sequence")
    parser.add_argument("--sequences", type=int, default=None,
                        help="explicit structure execution sequences")
    parser.add_argument("--context", type=int, default=None,
                        help="explicit structure execution decode context")
    parser.add_argument("--structure", help="sim mindie-model-structure/1 JSON; attaches measured mapping")
    parser.add_argument("--bindings", help="explicit occurrence/Host scope bindings for --structure")
    parser.add_argument("--correlation", action="append", default=[],
                        help="correlate JSON for Host-evidence mapping (repeatable)")
    parser.add_argument("--module-trace", action="append", default=[],
                        help="hash-linked synchronized leaf-module trace (repeatable)")
    parser.add_argument("--mapping-limit", type=int, default=200, help="mapping rows retained in JSON")
    parser.add_argument("--max-mapping-events", type=int, default=100_000,
                        help="total event-window budget for structural mapping")


def build_parser() -> argparse.ArgumentParser:
    """Legacy analyze parser (kept for import compatibility)."""

    parser = argparse.ArgumentParser(
        prog="python -m mindie_profiler analyze",
        description="Explicit-step Ascend profiler accounting with C7 JSON output.",
        allow_abbrev=False,
    )
    _add_analyze_arguments(parser)
    return parser


def _inventory_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mindie_profiler inventory",
        description="List ranks, source candidates, tables, native step/MSTX windows, and capture span.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--root", "--remote-root", dest="root", required=True,
        help="profiling root, rank dir, or source file",
    )
    parser.add_argument("--output", default=None, help="write JSON here (atomic); otherwise print to stdout")
    parser.add_argument("--max-dirs", type=int, default=4096, help="bounded directory walk (default 4096)")
    parser.add_argument("--timeout-s", type=float, default=5.0, help="per-DB inventory deadline")
    parser.add_argument("--jobs", type=_jobs_value, default=None,
                        help="bounded rank-parallel jobs (an integer, or 'auto')")
    return parser


def _correlate_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mindie_profiler correlate",
        description="Join Host/Runtime stacks to device TASKs and inspect device gaps.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--root", "--remote-root", dest="root", required=True,
        help="profiling root or rank dir with a DB",
    )
    parser.add_argument("--rank", action="append", default=None, help="rank id or numeric rank index")
    parser.add_argument(
        "--step-window", "--step", dest="step_window", action="append", default=[],
        metavar="STEP=START:END", help="explicit step window in --unit",
    )
    parser.add_argument("--window", default=None, metavar="START:END", help="explicit correlation window in --unit")
    parser.add_argument("--steps-file", default=None, help="JSON steps file with explicit step windows")
    parser.add_argument("--full-range", action="store_true", help="use the DB's full TASK span")
    parser.add_argument("--auto-step", action="store_true",
                        help="correlate the first post-warmup steady native step")
    parser.add_argument("--unit", choices=("us", "ns", "ms"), default="us")
    parser.add_argument("--kernel-name", default=None, help="case-insensitive hotspot kernel name pattern")
    parser.add_argument("--min-gap-ms", type=float, default=None, help="only report device gaps at least this large")
    parser.add_argument("--max-rows", type=int, default=5000, help="per-table row cap")
    parser.add_argument("--limit", type=int, default=200, help="correlated call output cap")
    parser.add_argument("--timeout-s", type=float, default=20.0, help="sqlite deadline")
    parser.add_argument("--output", default=None, help="write JSON here (atomic); otherwise print to stdout")
    return parser


def _sql_parser() -> argparse.ArgumentParser:
    from .sql import _DEFAULT_LIMIT as sql_default_limit

    parser = argparse.ArgumentParser(
        prog="python -m mindie_profiler sql",
        description="Read-only, row/timeout bounded SQL against one profiler DB.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--db", "--remote-root", "--root", dest="db", required=True,
        help="profiler .db path or capture root directory",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--query", "-q", help="one read-only SELECT/WITH/EXPLAIN/VALUES statement")
    group.add_argument("--query-file", help="file containing one read-only SQL statement")
    parser.add_argument(
        "--limit", "--max-rows", dest="limit", type=int, default=sql_default_limit,
        help="maximum rows; overflow is an error",
    )
    parser.add_argument("--timeout-s", type=float, default=10.0, help="query deadline")
    parser.add_argument("--no-resolve-strings", dest="resolve_strings", action="store_false", help="skip STRING_IDS companions")
    parser.add_argument("--output", default=None, help="write JSON here (atomic); otherwise print to stdout")
    return parser


def _collect_windows(args: argparse.Namespace):
    windows = []
    windows.extend(parse_step_windows(args.step_window, unit=args.unit))
    windows.extend(parse_windows(args.window, unit=args.unit))
    if args.steps_file:
        windows.extend(load_steps_file(args.steps_file, unit=args.unit))
    seen: set[int] = set()
    for window in windows:
        if window.step is None:
            continue
        if window.step in seen:
            raise ProfilerUsageError(f"step {window.step} supplied more than once across CLI/file")
        seen.add(window.step)
    return windows


def _scene(args: argparse.Namespace) -> dict:
    scene = {
        "mode": args.mode,
        "framework": args.framework,
        "phase": args.phase,
        "tp": args.tp,
        "dp": args.dp,
        "graph_mode": args.graph_mode,
        "clock_domain": args.clock_domain,
        "input_signature": args.input_signature,
    }
    return {key: value for key, value in scene.items() if value is not None}


def _emit(payload: dict, output: str | None, *, summary: dict | None = None) -> int:
    if output:
        from .report import write_report

        write_report(payload, output)
        print(json.dumps(summary or {"output": output}, ensure_ascii=False, sort_keys=True))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


_MAX_JSON_INPUT_BYTES = 32 * 1024 * 1024


def _json_file(path: str | None) -> Mapping[str, Any] | None:
    if not path:
        return None
    target = Path(path)
    try:
        if target.stat().st_size > _MAX_JSON_INPUT_BYTES:
            raise ProfilerUsageError(f"{target}: JSON input exceeds 32 MiB")
        payload = json.loads(target.read_text(encoding="utf-8"))
    except TimeoutError:
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        raise ProfilerUsageError(f"{target}: invalid JSON input: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise ProfilerUsageError(f"{target}: expected a JSON object")
    return payload


def _run_analyze(argv: Sequence[str]) -> int:
    from .analyze import analyze_profile

    args = build_parser().parse_args(argv)
    windows = _collect_windows(args)
    report = analyze_profile(
        args.root,
        ranks=args.rank,
        windows=windows,
        full_range=args.full_range,
        auto_step=bool(args.auto_step),
        jobs=args.jobs,
        source=args.source,
        top_n=args.top,
        hash_sources=bool(args.hash),
        max_rows=args.max_rows,
        query_timeout_s=args.query_timeout_s,
        csv_timeout_s=args.csv_timeout_s,
        group_by=args.group_by,
        request_wall_ms=args.request_wall_ms,
        aic_count=args.aic_count,
        deployment_image_id=args.deployment_image_id,
        sparse_geometry=_json_file(args.sparse_geometry),
        scene=_scene(args),
        modeling_sku=(args.hardware or None),
        structure=args.structure,
        sim_case=args.sim_case,
        structure_tokens=args.tokens,
        structure_sequences=args.sequences,
        structure_context=args.context,
        structure_bindings=args.bindings,
        structure_correlations=args.correlation,
        structure_module_traces=args.module_trace,
        mapping_limit=args.mapping_limit,
        max_mapping_events=args.max_mapping_events,
        output=args.output,
    )
    summary = {
        "output": args.output,
        "schema_version": report["schema_version"],
        "ranks": report["step_accounting"]["rank_scope"],
        "steady_steps": report["step_accounting"]["steady_steps"],
        "query_elapsed_ms": report["source_identity"]["query_elapsed_ms"],
        "hotspot_grouping": report.get("hotspot_grouping"),
        "limitations": [item["code"] for item in report["limitations"]],
    }
    if "structure_mapping" in report:
        mapping = report["structure_mapping"]
        summary["structure_mapping"] = {
            key: mapping[key] for key in ("graph_id", "status", "event_window_count", "status_counts")
        }
    for key in ("sim_cohort_comparison", "sim_graph_summary_comparison"):
        if key in report:
            summary[key] = {"status": report[key].get("status")}
    if args.output:
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        return 0
    return _emit(report, None)


def _run_inventory(argv: Sequence[str]) -> int:
    from .inventory import inventory_profile

    args = _inventory_parser().parse_args(argv)
    report = inventory_profile(args.root, max_dirs=args.max_dirs, timeout_s=args.timeout_s,
                               jobs=args.jobs)
    summary = {
        "output": args.output,
        "schema_version": report["schema_version"],
        "rank_count": report["rank_count"],
        "limitations": [item["code"] for item in report["limitations"]],
    }
    if args.output:
        return _emit(report, args.output, summary=summary)
    return _emit(report, None)


def _run_correlate(argv: Sequence[str]) -> int:
    from .correlate import correlate_profile

    args = _correlate_parser().parse_args(argv)
    windows = []
    if args.step_window:
        windows.extend(parse_step_windows(args.step_window, unit=args.unit))
    if args.window:
        windows.extend(parse_windows([args.window], unit=args.unit))
    if args.steps_file:
        windows.extend(load_steps_file(args.steps_file, unit=args.unit))
    if len(windows) > 1:
        raise ProfilerUsageError("correlate accepts one explicit window")
    report = correlate_profile(
        args.root,
        window=windows[0] if windows else None,
        full_range=args.full_range,
        auto_step=bool(args.auto_step),
        ranks=args.rank,
        kernel_name=args.kernel_name,
        min_gap_ms=args.min_gap_ms,
        max_rows=args.max_rows,
        timeout_s=args.timeout_s,
        call_limit=args.limit,
    )
    summary = {
        "output": args.output,
        "schema_version": report["schema_version"],
        "rank_id": report["rank_id"],
        "matched_task_count": report["host"]["matched_task_count"],
        "unmatched_ratio": report["host"]["unmatched_ratio"],
        "ambiguous_global_task_ids": report["aclgraph"]["ambiguous_count"],
    }
    if args.output:
        return _emit(report, args.output, summary=summary)
    return _emit(report, None)


def _resolve_sql_db(raw_path: str) -> str:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_dir():
        return raw_path
    from .segment import discover_rank_sources

    sources = [item for item in discover_rank_sources(candidate, source="db") if item.db_path]
    if not sources:
        raise ProfilerUsageError(f"no profiler .db found under {candidate}")
    if len(sources) > 1:
        ranks = ", ".join(item.rank_id for item in sources)
        raise ProfilerUsageError(
            f"multiple profiler .db files found under {candidate} ({ranks}); pass --db <file.db> explicitly"
        )
    return str(sources[0].db_path)


def _run_sql(argv: Sequence[str]) -> int:
    from .sql import run_sql

    args = _sql_parser().parse_args(argv)
    query = args.query
    if args.query_file:
        try:
            query = Path(args.query_file).read_text(encoding="utf-8")
        except TimeoutError:
            raise
        except OSError as exc:
            raise ProfilerUsageError(f"cannot read query file: {exc}") from exc
    result = run_sql(
        _resolve_sql_db(args.db),
        str(query),
        limit=args.limit,
        timeout_s=args.timeout_s,
        resolve_strings=bool(args.resolve_strings),
    )
    summary = {
        "output": args.output,
        "row_count": result["row_count"],
        "row_limit": result["row_limit"],
        "elapsed_ms": result["elapsed_ms"],
    }
    if args.output:
        return _emit(result, args.output, summary=summary)
    return _emit(result, None)


def _root_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mindie-profiler",
        description="Ascend profiler accounting. Option-first invocation runs analyze.",
        allow_abbrev=False,
    )
    parser.add_argument("-V", "--version", action="store_true", help="print version and exit")
    parser.add_argument("command", choices=SUBCOMMANDS, help="subcommand; use '<command> -h' for its options")
    return parser


def _run_research(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="mindie-profiler research",
        description="Research-only simulated/offline tools (outputs carry simulated=true).",
        allow_abbrev=False,
    )
    parser.add_argument("command", choices=_RESEARCH_SUBCOMMANDS, help="research subcommand")
    raw = list(argv)
    if not raw or raw[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    if raw[0] not in _RESEARCH_SUBCOMMANDS:
        print(
            f"mindie_profiler research: unknown command {raw[0]!r} "
            f"(choose from {', '.join(_RESEARCH_SUBCOMMANDS)})",
            file=sys.stderr,
        )
        return 2
    from .camodel import main as camodel_main

    return camodel_main(raw[1:])


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] in {"--version", "-V"}:
        print(f"mindie-profiler {__version__}")
        return 0
    if raw and raw[0] in {"-h", "--help"}:
        _root_parser().print_help()
        return 0
    known_commands = set(SUBCOMMANDS) | set(_HIDDEN_SUBCOMMANDS)
    if raw and not raw[0].startswith("-") and raw[0] not in known_commands:
        print(
            f"mindie_profiler: unknown command {raw[0]!r} "
            f"(choose from {', '.join(SUBCOMMANDS)})",
            file=sys.stderr,
        )
        return 2
    command = raw[0] if raw and raw[0] in known_commands else "analyze"
    rest = raw[1:] if raw and raw[0] in known_commands else raw
    try:
        if command == "version":
            from .cli_advisor import version_main

            return version_main(rest)
        if command == "doctor":
            from .cli_advisor import doctor_main

            return doctor_main(rest)
        if command == "capture":
            from .cli_capture import main as capture_main

            return capture_main(rest)
        if command == "memory":
            from .cli_memory import main as memory_main

            return memory_main(rest)
        if command in {"inspect-op", "inspect-op-abi"}:
            from .op_api_registry import main as inspect_main

            return inspect_main(rest)
        if command == "aclgraph":
            from .cli_aclgraph import main as aclgraph_main

            return aclgraph_main(rest)
        if command == "repro-op":
            from .repro_op import main as repro_main

            return repro_main(rest)
        if command == "fabric-probe":
            from .fabric_probe import main as fabric_main

            return fabric_main(rest)
        if command == "bench":
            from .bench import main as bench_main

            return bench_main(rest)
        if command == "export-sim-case":
            from .sim_bridge import main as export_sim_case_main

            return export_sim_case_main(rest)
        if command == "kernels":
            from .cli_kernels import main as kernels_main

            return kernels_main(rest)
        if command == "research":
            return _run_research(rest)
        if command == "camodel":
            from .camodel import main as camodel_main

            return camodel_main(rest)
        if command == "compare":
            from .cli_compare import main as compare_main

            return compare_main(rest)
        if command == "inventory":
            return _run_inventory(rest)
        if command == "correlate":
            return _run_correlate(rest)
        if command == "sql":
            return _run_sql(rest)
        return _run_analyze(rest)
    except ProfilerError as exc:
        print(f"mindie_profiler: {remote_guide_hint(exc)}", file=sys.stderr)
        return 2
    except TimeoutError:
        raise
    except OSError as exc:
        print(f"mindie_profiler: filesystem error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

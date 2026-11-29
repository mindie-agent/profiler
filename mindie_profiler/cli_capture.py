"""CLI entry point for ``mindie-profiler capture`` (CANN 9.x native & HTTP control).

[Role]
  Parse CLI options for launch, standby-prepare, live-attach steady-state
  NPU captures (``mindie-native-capture/1``) and single-shot online HTTP
  capture window control (``capture http {start|stop}``, schema
  ``mindie-profiler-http-capture/1``).

[Invariants]
  * Native capture returns exit code 0 only when ``status`` is ``completed`` or
    ``standby_ready``; returns 1 on runtime capture failure and 2 on usage
    errors.
  * ``capture http {start|stop}`` is strictly single-shot (zero blind retries):
    2xx -> status=completed (exit 0), pre-dispatch or non-2xx -> status=failed
    (exit 1), post-dispatch timeout/drop -> status=unknown with
    ``request_dispatched=True, retry_forbidden=True`` (exit 11).
  * Target command arguments after ``--`` are passed verbatim without shell
    interpolation.

[Timeouts & Locks]
  Delegates strict ``outer >= sum(inner) + grace`` budgets to ``native_capture``
  and bounded single-shot HTTP deadlines to ``collect``.

[Side-Effect Policy]
  Writes session outputs under ``--output-dir`` and optional ``--output`` /
  ``--receipt`` JSON files.
"""

from __future__ import annotations

import argparse
import functools
import json
import math
import sys
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

from .cann_abi import SHIM_CACHE_MAX_ENTRIES
from .collect import (
    ProfileController,
    ProfileWindowInjection,
    check_profile_window,
    load_receipt,
    post_profile_action,
    profile_window_from_serve_args,
)
from .events import ProfilerUsageError
from .lease_receipt import (
    LEASE_USAGE_EXIT_CODE,
    LeaseReceiptError,
    add_lease_arguments,
    apply_lease_env,
    lease_receipt_metadata,
    parse_phy_id_list,
    resolve_lease_overlay,
)
from .native_capture import capture_profile, prepare_standby_session
from .native_capture_shm import AICORE_METRICS_MAP
from .report import write_report

_CONTRACTS_PATH = Path(__file__).resolve().parent / "knowledge" / "cli_contracts.json"
_HTTP_ACTION_TO_WIRE = {
    "start": "start_profile",
    "stop": "stop_profile",
    "start_profile": "start_profile",
    "stop_profile": "stop_profile",
}
_WIRE_TO_HTTP_ACTION = {
    "start_profile": "start",
    "stop_profile": "stop",
}


@functools.lru_cache(maxsize=1)
def _load_contracts() -> Mapping[str, Any]:
    return json.loads(_CONTRACTS_PATH.read_text(encoding="utf-8"))


def _exit_code(name: str) -> int:
    return int(_load_contracts()["exit_codes"][name])


def _http_cfg() -> Mapping[str, Any]:
    return _load_contracts()["http_capture"]


def _normalize_http_endpoint(endpoint: str, wire_action: str) -> str:
    stripped = endpoint.strip()
    suffix = "/" + wire_action
    if stripped.endswith(suffix) and len(stripped) > len(suffix):
        return stripped[: -len(suffix)]
    return stripped


def _build_http_capture_parser() -> argparse.ArgumentParser:
    cfg = _http_cfg()
    parser = argparse.ArgumentParser(
        prog="mindie-profiler capture http",
        description=(
            "Single-shot HTTP profiler control (start/stop) with honest three-state "
            "receipts (exit 0=completed, 1=failed, 11=unknown; retry forbidden)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "action",
        choices=("start", "stop", "start_profile", "stop_profile"),
        help="online profile control action ('start' or 'stop')",
    )
    parser.add_argument("--endpoint", required=True, help="HTTP(S) serving endpoint URL")
    parser.add_argument("--execution-id", default=None, help="stable execution reconciliation identifier")
    parser.add_argument(
        "--timeout-s", "--timeout", dest="timeout_s", type=float,
        default=float(cfg["default_timeout_s"]),
        help="single-shot HTTP request timeout in seconds",
    )
    parser.add_argument("--profile-dir", default=None, help="profile output directory (for stateful --receipt mode)")
    parser.add_argument("--receipt", default=None, help="optional stateful ProfileController receipt JSON path")
    parser.add_argument("--profiler-config", default=None, help="optional framework --profiler-config JSON")
    parser.add_argument("--output", "-o", default=None, help="write JSON receipt here (atomic)")
    return parser


def _http_error_reason(raw_result: Mapping[str, Any]) -> str | None:
    http_status = raw_result.get("http_status")
    err = raw_result.get("error")
    if isinstance(err, Mapping):
        code = str(err.get("code") or "").strip()
        msg = str(err.get("message") or "").strip()
        if code == "http_rejected" and http_status is not None:
            return f"http_status_{http_status}"
        if code and msg:
            return f"{code}:{msg}"
        return code or msg or None
    if err:
        return str(err)
    return None


def _http_capture_main(argv: Sequence[str]) -> int:
    cfg = _http_cfg()
    args = _build_http_capture_parser().parse_args(list(argv))
    if not math.isfinite(args.timeout_s) or args.timeout_s <= 0:
        raise ProfilerUsageError("--timeout-s must be a positive number")
    if args.execution_id is not None and not args.execution_id.strip():
        raise ProfilerUsageError("--execution-id must be non-empty")

    wire_action = _HTTP_ACTION_TO_WIRE[args.action]
    short_action = _WIRE_TO_HTTP_ACTION[wire_action]
    exec_len = int(cfg["exec_id_hex_len"])
    raw_endpoint = args.endpoint.strip()
    base_endpoint = _normalize_http_endpoint(raw_endpoint, wire_action)

    receipt_path = Path(args.receipt).expanduser() if args.receipt else None
    if receipt_path is not None and args.output:
        if receipt_path.resolve() == Path(args.output).expanduser().resolve():
            raise ProfilerUsageError("--receipt and --output must refer to distinct files")
    if receipt_path is not None and receipt_path.exists():
        try:
            retained = load_receipt(receipt_path)
        except TimeoutError:
            raise
        except (OSError, ValueError) as exc:
            raise ProfilerUsageError(f"cannot read receipt {receipt_path}: {exc}") from exc
        if args.execution_id is None:
            execution_id = str(retained.get("execution_id") or "").strip()
            expected_fields: tuple[tuple[str, str], ...] = (("endpoint", base_endpoint),)
        else:
            execution_id = args.execution_id.strip()
            expected_fields = (("endpoint", base_endpoint), ("execution_id", execution_id))
        mismatches = [
            field for field, expected in expected_fields
            if str(retained.get(field) or "") != expected
        ]
        if mismatches:
            raise ProfilerUsageError(
                "receipt does not match the CLI "
                + "/".join(mismatches)
                + f": receipt={ {field: retained.get(field) for field in mismatches}!r}"
            )
        try:
            controller = ProfileController.from_receipt(receipt_path, timeout=args.timeout_s)
        except TimeoutError:
            raise
        except (OSError, ValueError) as exc:
            raise ProfilerUsageError(f"cannot load receipt {receipt_path}: {exc}") from exc
        raw_result = controller.start() if wire_action == "start_profile" else controller.stop()
    elif receipt_path is not None:
        execution_id = (args.execution_id or f"prof-{uuid.uuid4().hex[:exec_len]}").strip()
        if args.profiler_config is not None:
            injection = profile_window_from_serve_args(
                ["--profiler-config", args.profiler_config],
                endpoint=base_endpoint,
                execution_id=execution_id,
                environ={},
            )
        else:
            injection = ProfileWindowInjection(
                enabled=True,
                framework="vllm",
                profiler="torch",
                profile_dir=str(args.profile_dir or "./profile"),
                endpoint=base_endpoint,
                execution_id=execution_id,
                source="cli",
            )
        controller = ProfileController(injection, timeout=args.timeout_s, receipt_path=receipt_path)
        raw_result = controller.start() if wire_action == "start_profile" else controller.stop()
    else:
        execution_id = (args.execution_id or f"prof-{uuid.uuid4().hex[:exec_len]}").strip()
        raw_result = None
        if args.profiler_config is not None:
            injection = profile_window_from_serve_args(
                ["--profiler-config", args.profiler_config],
                endpoint=base_endpoint,
                execution_id=execution_id,
                environ={},
            )
            window_check = check_profile_window(injection)
            if not window_check["ok"]:
                issue_codes = "; ".join(
                    str(item.get("code") or "") for item in window_check["issues"] if item.get("code")
                )
                raw_result = {
                    "status": "failed",
                    "sent": False,
                    "http_status": None,
                    "request_id": uuid.uuid4().hex,
                    "body": "",
                    "error": {
                        "code": "profile_window_unavailable",
                        "message": issue_codes or "invalid --profiler-config",
                    },
                    "reconcile": None,
                }
        if raw_result is None:
            raw_result = post_profile_action(
                base_endpoint,
                wire_action,
                execution_id=execution_id,
                timeout=args.timeout_s,
            )

    raw_status = str(raw_result.get("status") or "failed")
    if raw_status == "ok":
        cli_status, outcome, exit_code = "completed", "succeeded", _exit_code("ok")
    elif raw_status == "unknown":
        cli_status, outcome, exit_code = "unknown", "unknown", _exit_code("uncertain")
    else:
        cli_status, outcome, exit_code = "failed", "failed", _exit_code("failed")

    excerpt_limit = int(cfg["body_excerpt_chars"])
    payload: dict[str, Any] = {
        "schema_version": str(cfg["schema_version"]),
        "action": short_action,
        "endpoint": raw_endpoint,
        "execution_id": execution_id,
        "request_id": raw_result.get("request_id"),
        "status": cli_status,
        "outcome": outcome,
        "http_status": raw_result.get("http_status"),
        "request_dispatched": bool(raw_result.get("sent")),
        "retry_forbidden": True,
        "body_excerpt": str(raw_result.get("body") or "")[:excerpt_limit],
        "error_reason": None if cli_status == "completed" else _http_error_reason(raw_result),
        "reconcile": raw_result.get("reconcile"),
    }
    if raw_result.get("receipt_unconfirmed"):
        payload["receipt_unconfirmed"] = True
        payload["receipt_warning"] = raw_result.get("receipt_warning")
    if args.output:
        write_report(payload, args.output)
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return exit_code


def build_capture_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mindie-profiler capture",
        description=(
            "CANN 9.x framework-agnostic steady-state NPU collector "
            "('fast': MSPTI summary; 'deep': windowed aclprof + profiling summary JSON), "
            "plus single-shot 'capture http {start|stop}' online control."
        ),
        allow_abbrev=False,
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--attach",
        dest="attach_session_id",
        default=None,
        help="attach to an existing STANDBY /dev/shm session id",
    )
    mode_group.add_argument(
        "--prepare-session",
        dest="prepare_session_id",
        default=None,
        help="create a persistent STANDBY /dev/shm session and print preload env JSON",
    )
    parser.add_argument(
        "--gear",
        choices=("fast", "deep"),
        default="fast",
        help="capture mode: 'fast' (MSPTI, zero msprof) or 'deep' (windowed aclprof + profiling summary)",
    )
    parser.add_argument("--cann-root", default=None, help="explicit CANN 9.x root path")
    parser.add_argument("--output-dir", default=None, help="directory for worker/PROF artifacts")
    parser.add_argument("--output", "-o", default=None, help="write JSON receipt here (atomic)")
    parser.add_argument("--shm-dir", default=None, help="override /dev/shm directory")
    parser.add_argument("--cache-root", default=None, help="override compiled shim cache directory")
    parser.add_argument(
        "--shim-lru-max",
        type=int,
        default=SHIM_CACHE_MAX_ENTRIES,
        help="maximum cached CANN 9.x capture shim .so variants retained by LRU",
    )
    parser.add_argument("--min-warmup-steps", type=int, default=5, help="minimum warmup steps before gate")
    parser.add_argument("--steady-window-steps", type=int, default=5, help="consecutive steps in CV gate window")
    parser.add_argument("--steps", dest="target_capture_steps", type=int, default=10, help="steady steps to capture")
    parser.add_argument("--max-cv-pct", type=float, default=15.0, help="maximum step-duration CV%% for gate lock")
    parser.add_argument("--replays-per-step", type=int, default=1, help="NPUGraph replays per logical model step")
    parser.add_argument(
        "--allow-alloc-churn",
        dest="require_zero_alloc_steps",
        action="store_false",
        help="allow aclrtMalloc calls inside steady gate window",
    )
    parser.add_argument("--min-step-interval-us", type=float, default=50.0, help="minimum eager sync interval in us")
    parser.add_argument("--expected-workers", type=int, default=1, help="number of NPU workers to coordinate")
    parser.add_argument("--coordinated", action="store_true", default=None, help="force coordinated /dev/shm barrier")
    parser.add_argument(
        "--aicore-metrics",
        choices=tuple(sorted(AICORE_METRICS_MAP)),
        default="pipe_utilization",
        help="Deep-mode AICore PMU metric group",
    )
    parser.add_argument(
        "--terminate-after-capture",
        action="store_true",
        help="send SIGTERM to launched command immediately once all workers finish capturing",
    )
    parser.add_argument("--warmup-timeout-s", type=float, default=120.0)
    parser.add_argument("--capture-timeout-s", type=float, default=60.0)
    parser.add_argument("--export-timeout-s", type=float, default=90.0)
    parser.add_argument("--cleanup-grace-s", type=float, default=10.0)
    parser.add_argument("--outer-timeout-s", type=float, default=None)
    parser.add_argument("--top", type=int, default=12, help="hotspot rows retained per worker")
    add_lease_arguments(parser)
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="target command after '--' (launch mode)",
    )
    return parser


def _build_capture_extra_env(
    args: argparse.Namespace,
    lease_overlay: Mapping[str, Any] | None,
) -> dict[str, str]:
    if lease_overlay is not None:
        return apply_lease_env({}, lease_overlay)
    extra: dict[str, str] = {}
    phy_raw = args.allowed_phy_ids if args.allowed_phy_ids is not None else args.devices
    if phy_raw is not None:
        phy_str = ",".join(str(x) for x in parse_phy_id_list(phy_raw))
        extra["ASCEND_RT_VISIBLE_DEVICES"] = phy_str
        extra["MINDIE_ALLOWED_PHY_IDS"] = phy_str
        extra["MINDIE_BENCH_ALLOWED_PHY_IDS"] = phy_str
    if args.fence_token is not None:
        extra["MINDIE_FENCE_TOKEN"] = str(args.fence_token)
    if args.master_addr:
        extra["MASTER_ADDR"] = str(args.master_addr).strip()
    if args.master_port is not None:
        extra["MASTER_PORT"] = str(args.master_port)
    if args.nnodes is not None:
        extra["NNODES"] = str(args.nnodes)
    if args.node_rank is not None:
        extra["NODE_RANK"] = str(args.node_rank)
    return extra


def main(argv: Sequence[str]) -> int:
    raw = list(argv)
    if raw and raw[0] == "http":
        return _http_capture_main(raw[1:])
    args = build_capture_parser().parse_args(raw)
    if args.shim_lru_max < 1:
        raise ProfilerUsageError("--shim-lru-max must be a positive integer")
    try:
        lease_overlay = resolve_lease_overlay(args)
        if lease_overlay is None and args.allowed_phy_ids is not None:
            parse_phy_id_list(args.allowed_phy_ids)
        if lease_overlay is None and args.devices is not None:
            parse_phy_id_list(args.devices, field_name="--devices")
    except LeaseReceiptError as exc:
        print(f"mindie-profiler capture: {exc}", file=sys.stderr)
        return LEASE_USAGE_EXIT_CODE
    extra_env = _build_capture_extra_env(args, lease_overlay)
    cmd = list(args.command or [])
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]

    if args.prepare_session_id:
        if cmd:
            raise ProfilerUsageError("--prepare-session does not accept a target command")
        if not args.output_dir:
            raise ProfilerUsageError("--prepare-session requires --output-dir")
        payload = prepare_standby_session(
            args.prepare_session_id,
            output_dir=args.output_dir,
            gear=args.gear,
            cann_root=args.cann_root,
            shm_dir=args.shm_dir,
            cache_root=args.cache_root,
            shim_lru_max=args.shim_lru_max,
        )
        if extra_env:
            payload["inject_env"] = {**(payload.get("inject_env") or {}), **extra_env}
        if lease_overlay is not None:
            payload["lease"] = lease_receipt_metadata(lease_overlay)
        if args.output:
            write_report(payload, args.output)
            prep_summary: dict[str, Any] = {
                "output": args.output,
                "status": payload["status"],
                "session_id": payload["session_id"],
            }
            if lease_overlay is not None:
                prep_summary["lease"] = payload["lease"]
            print(json.dumps(prep_summary, ensure_ascii=False, sort_keys=True))
        else:
            print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if args.attach_session_id and cmd:
        raise ProfilerUsageError("--attach cannot be combined with a target command")
    if not args.attach_session_id and not cmd:
        raise ProfilerUsageError(
            "capture requires either '-- <command...>' (launch mode), '--attach <id>', or '--prepare-session <id>'"
        )

    report = capture_profile(
        command=cmd if cmd else None,
        attach_session_id=args.attach_session_id,
        output_dir=args.output_dir,
        output=None if lease_overlay is not None else args.output,
        gear=args.gear,
        cann_root=args.cann_root,
        shm_dir=args.shm_dir,
        cache_root=args.cache_root,
        shim_lru_max=args.shim_lru_max,
        min_warmup_steps=args.min_warmup_steps,
        steady_window_steps=args.steady_window_steps,
        target_capture_steps=args.target_capture_steps,
        max_cv_pct=args.max_cv_pct,
        replays_per_step=args.replays_per_step,
        require_zero_alloc_steps=bool(args.require_zero_alloc_steps),
        min_step_interval_us=args.min_step_interval_us,
        expected_workers=args.expected_workers,
        coordinated=args.coordinated,
        aicore_metrics=args.aicore_metrics,
        terminate_after_capture=bool(args.terminate_after_capture),
        warmup_timeout_s=args.warmup_timeout_s,
        capture_timeout_s=args.capture_timeout_s,
        export_timeout_s=args.export_timeout_s,
        cleanup_grace_s=args.cleanup_grace_s,
        outer_timeout_s=args.outer_timeout_s,
        top_n=args.top,
        extra_env=extra_env or None,
    )
    if lease_overlay is not None:
        report["lease"] = lease_receipt_metadata(lease_overlay)
        if args.output:
            write_report(report, args.output)
    if args.output:
        summary: dict[str, Any] = {
            "output": args.output,
            "schema_version": report["schema_version"],
            "status": report["status"],
            "gear": report["gear"],
            "worker_count": report["worker_count"],
            "transient_contaminated": report["transient_contaminated"],
        }
        if lease_overlay is not None:
            summary["lease"] = report["lease"]
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if report["status"] == "completed" else 1

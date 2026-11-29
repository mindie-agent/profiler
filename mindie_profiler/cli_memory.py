"""CLI entry point for ``mindie-profiler memory {attribute|forensics|compare|weights}``.

[Role]
  Expose read-only HBM attribution (P0-P4), step-monotonic leak/inefficiency
  forensics, peak comparison, and zero-weight-I/O 8-byte safetensors header
  inspection directly under the main ``mindie-profiler`` CLI.

[Invariants]
  * Pure CPU execution: never imports ``torch``, ``torch_npu``, or ``mindie_sim``.
  * ``memory weights`` parses only the 8-byte little-endian header length and
    JSON header via ``weight_inspector.read_safetensors_header`` (zero tensor
    payload I/O).
  * Missing or incomparable peaks remain explicit (exit 3 for incomparable peaks
    in ``memory compare``; exit 1 for unreadable/invalid inputs; exit 2 for CLI
    usage errors).

[Timeouts & Locks]
  Bounded JSON input reads and read-only safetensors/SQLite inspection; no
  network requests or long-lived locks.

[Side-Effect Policy]
  Strictly read-only on model/capture inputs; atomically writes only the
  caller-specified ``--output`` JSON path.
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .events import ProfilerUsageError
from .memory_compare import compare_peaks
from .memory_forensics import run_memory_forensics
from .memory_profile import DEFAULT_RESIDUAL_TARGET_BYTES, attribute_memory
from .memory_units import UNIT_FACTORS
from .report import write_report
from .weight_inspector import (
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_HEADER_BYTES,
    DEFAULT_MAX_TENSORS,
    SafetensorsError,
    inspect_weights,
    parse_tensor_info,
    read_safetensors_header,
)

MEMORY_SUBCOMMANDS = ("attribute", "forensics", "compare", "weights")
_CONTRACTS_PATH = Path(__file__).resolve().parent / "knowledge" / "cli_contracts.json"
_MANIFEST_CANDIDATES = ("memory_manifest.json", "manifest.json", "memory_forensics.json")


@functools.lru_cache(maxsize=1)
def _load_contracts() -> Mapping[str, Any]:
    return json.loads(_CONTRACTS_PATH.read_text(encoding="utf-8"))


def _exit_code(name: str) -> int:
    return int(_load_contracts()["exit_codes"][name])


def _read_json_object(path: Path) -> dict[str, Any]:
    from .__main__ import _MAX_JSON_INPUT_BYTES

    try:
        if not path.is_file():
            raise ProfilerUsageError(f"JSON file does not exist: {path}")
        if path.stat().st_size > _MAX_JSON_INPUT_BYTES:
            raise ProfilerUsageError(f"{path}: JSON input exceeds maximum size limit")
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except TimeoutError:
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        raise ProfilerUsageError(f"{path}: invalid JSON input: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ProfilerUsageError(f"{path}: expected a JSON object")
    return parsed


def _emit_output(payload: Mapping[str, Any], output: str | None) -> None:
    if output:
        write_report(dict(payload), output)
        summary = {"output": output, "status": payload.get("status", "ok")}
        if "schema_version" in payload:
            summary["schema_version"] = payload["schema_version"]
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _load_manifest_from_path(raw_path: str) -> dict[str, Any]:
    target = Path(raw_path).expanduser()
    if target.is_file():
        return _read_json_object(target)
    if not target.is_dir():
        raise ProfilerUsageError(f"memory input path does not exist: {target}")
    for candidate_name in _MANIFEST_CANDIDATES:
        candidate = target / candidate_name
        if candidate.is_file():
            return _read_json_object(candidate)
    manifest: dict[str, Any] = {}
    safetensors_files = sorted(target.glob("*.safetensors"))
    if safetensors_files:
        manifest["weight_manifest"] = inspect_weights(target, include_tensors=False)
    from .segment import discover_rank_sources

    db_sources = [item for item in discover_rank_sources(target, source="db") if item.db_path]
    if db_sources:
        from .memory_evidence import (
            MemoryEvidenceError,
            load_npu_module_mem_sqlite,
            msprof_components_to_manifest,
        )

        try:
            module_mem = load_npu_module_mem_sqlite(db_sources[0].db_path)
            manifest["msprof_components_by_device"] = msprof_components_to_manifest(module_mem)
        except MemoryEvidenceError:
            pass
    if not manifest:
        raise ProfilerUsageError(
            f"no memory manifest JSON, safetensors headers, or NPU_MODULE_MEM DB found under {target}"
        )
    return manifest


def _inspect_safetensors_headers_only(
    files: Sequence[Path],
    *,
    target: Path,
    tp: int,
    dp: int,
    ep: int,
    include_tensors: bool,
) -> dict[str, Any]:
    contracts = _load_contracts()["memory_weights"]
    gib_digits = int(contracts["gib_round_digits"])
    gib_bytes = float(UNIT_FACTORS["GIB"])

    total_tensors = 0
    total_params = 0
    total_weight_bytes = 0
    total_header_bytes = 0
    dtype_bytes: dict[str, int] = {}
    shards: list[dict[str, Any]] = []
    all_tensors: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for fpath in files[:DEFAULT_MAX_FILES]:
        try:
            header, header_bytes, payload_bytes = read_safetensors_header(
                fpath, max_header_bytes=DEFAULT_MAX_HEADER_BYTES, with_sizes=True
            )
            tensors = parse_tensor_info(header, payload_bytes=payload_bytes)
            if total_tensors + len(tensors) > DEFAULT_MAX_TENSORS:
                raise SafetensorsError(f"tensor count exceeds bound {DEFAULT_MAX_TENSORS} at {fpath.name}")
        except TimeoutError:
            raise
        except (OSError, SafetensorsError) as exc:
            errors.append({"file": fpath.name, "message": str(exc)})
            continue
        shard_tensor_bytes = 0
        for item in tensors:
            t_bytes = int(item["byte_size"])
            shard_tensor_bytes += t_bytes
            total_params += int(item["numel"])
            dtype = str(item["dtype"])
            dtype_bytes[dtype] = dtype_bytes.get(dtype, 0) + t_bytes
        total_header_bytes += int(header_bytes)
        total_weight_bytes += shard_tensor_bytes
        total_tensors += len(tensors)
        if include_tensors:
            all_tensors.extend(tensors)
        shards.append({
            "file": fpath.name,
            "header_bytes": int(header_bytes),
            "tensor_count": len(tensors),
            "tensor_bytes": shard_tensor_bytes,
        })

    if not shards:
        return {
            "schema_version": str(contracts["schema_version"]),
            "status": "error",
            "parser": "safetensors_8b_header",
            "zero_weight_io": True,
            "read_only": True,
            "model_path": str(target),
            "errors": errors,
            "error": errors[0]["message"] if errors else "no readable safetensors headers",
        }

    total_gib = total_weight_bytes / gib_bytes
    per_tp_gib = total_gib / tp
    per_tp_ep_gib = total_gib / (tp * ep)
    return {
        "schema_version": str(contracts["schema_version"]),
        "status": "ok" if not errors else "partial",
        "parser": "safetensors_8b_header",
        "zero_weight_io": True,
        "read_only": True,
        "model_path": str(target),
        "shard_count": len(shards),
        "tensor_count": total_tensors,
        "total_params": total_params,
        "total_header_bytes": total_header_bytes,
        "total_weight_bytes": total_weight_bytes,
        "total_weight_gib": round(total_gib, gib_digits),
        "tp": tp,
        "dp": dp,
        "ep": ep,
        "estimated_per_rank_gib": round(per_tp_gib, gib_digits),
        "estimated_per_ep_rank_gib": round(per_tp_ep_gib, gib_digits),
        "dtype_bytes": dict(sorted(dtype_bytes.items())),
        "shards": shards,
        "errors": errors,
        "tensors": all_tensors if include_tensors else [],
    }


def _run_weights(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="mindie-profiler memory weights",
        description="Read-only 8-byte safetensors header weight footprint inspection (zero weight I/O).",
        allow_abbrev=False,
    )
    parser.add_argument("model_path", nargs="?", default=None, help="model directory or .safetensors file")
    parser.add_argument("--model-dir", "--root", "--remote-root", dest="model_dir", default=None,
                        help="model directory or .safetensors file")
    parser.add_argument("--tp", type=int, default=1, help="tensor parallel degree (default 1)")
    parser.add_argument("--dp", type=int, default=1, help="data parallel degree (default 1)")
    parser.add_argument("--ep", type=int, default=None, help="expert parallel degree")
    parser.add_argument("--enable-expert-parallel", action="store_true",
                        help="enable expert-parallel sharding inference")
    parser.add_argument("--no-tensors", action="store_true", help="omit per-tensor list from JSON output")
    parser.add_argument("--output", "-o", default=None, help="write JSON atomically to this path")
    args = parser.parse_args(list(argv))

    raw_target = args.model_dir or args.model_path
    if not raw_target:
        raise ProfilerUsageError("memory weights requires <model_dir_or_file> or --root")
    if args.tp < 1 or args.dp < 1 or (args.ep is not None and args.ep < 1):
        raise ProfilerUsageError("--tp, --dp, and --ep must be positive integers")

    target = Path(raw_target).expanduser()
    if target.is_file():
        files = [target]
    elif target.is_dir():
        files = sorted(target.glob("*.safetensors"))
    else:
        payload = {
            "schema_version": str(_load_contracts()["memory_weights"]["schema_version"]),
            "status": "error",
            "zero_weight_io": True,
            "model_path": str(target),
            "error": f"model path does not exist: {target}",
        }
        _emit_output(payload, args.output)
        return _exit_code("failed")

    if not files:
        payload = {
            "schema_version": str(_load_contracts()["memory_weights"]["schema_version"]),
            "status": "error",
            "zero_weight_io": True,
            "model_path": str(target),
            "error": f"no .safetensors files found under {target}",
        }
        _emit_output(payload, args.output)
        return _exit_code("failed")

    header_ep = args.ep if args.ep is not None else (args.tp * args.dp if args.enable_expert_parallel else 1)
    header_summary = _inspect_safetensors_headers_only(
        files,
        target=target,
        tp=args.tp,
        dp=args.dp,
        ep=header_ep,
        include_tensors=not args.no_tensors,
    )
    if header_summary.get("status") == "error":
        _emit_output(header_summary, args.output)
        return _exit_code("failed")

    if target.is_dir():
        enable_ep = bool(args.enable_expert_parallel or (args.ep is not None and args.ep > 1))
        sharded = inspect_weights(
            target,
            tp=args.tp,
            dp=args.dp,
            ep=args.ep,
            enable_expert_parallel=enable_ep,
            include_tensors=not args.no_tensors,
        )
        if sharded.get("status") in ("ok", "partial"):
            header_summary.update({
                "ep": sharded["ep"],
                "per_device_bytes": sharded["per_device_bytes"],
                "per_device_gib": sharded["per_device_gib"],
                "categories": sharded["categories"],
                "sharding": sharded["sharding"],
                "limitations": sharded.get("limitations", []),
            })
            if not args.no_tensors:
                header_summary["tensors"] = sharded["tensors"]
        elif sharded.get("unresolved_shard_tensors"):
            header_summary.update({
                "per_device_bytes": None,
                "per_device_gib": None,
                "sharding": "unresolved",
                "unresolved_shard_tensors": sharded["unresolved_shard_tensors"],
                "limitations": [{
                    "code": "unresolved_shard_strategy",
                    "message": str(sharded.get("error") or "unresolved shard strategy"),
                }],
            })
    _emit_output(header_summary, args.output)
    return _exit_code("ok")


def _run_attribute(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="mindie-profiler memory attribute",
        description="Run P0-P4 HBM attribution over a collected memory manifest or capture directory.",
        allow_abbrev=False,
    )
    parser.add_argument("manifest_path", nargs="?", default=None, help="manifest JSON or capture directory")
    parser.add_argument("--manifest", "--root", "--remote-root", dest="manifest_opt", default=None,
                        help="manifest JSON or capture directory")
    parser.add_argument("--weights-dir", default=None, help="optional safetensors model directory for P3 weights")
    parser.add_argument("--tp", type=int, default=None, help="tensor parallel override")
    parser.add_argument("--dp", type=int, default=None, help="data parallel override")
    parser.add_argument("--ep", type=int, default=None, help="expert parallel override (>1 enables EP)")
    parser.add_argument("--enable-expert-parallel", action="store_true", default=None,
                        help="enable expert-parallel weight sharding")
    parser.add_argument("--target-phase", choices=("ready", "inference_peak", "sampled_peak", "npu_mem_device"),
                        default=None, help="target HBM attribution phase")
    parser.add_argument("--residual-target-bytes", type=float, default=DEFAULT_RESIDUAL_TARGET_BYTES,
                        help="residual byte threshold for target_met")
    parser.add_argument("--kv-cache-applicable", action=argparse.BooleanOptionalAction, default=None,
                        help="explicitly annotate whether the architecture uses KV cache")
    parser.add_argument("--output", "-o", default=None, help="write JSON atomically to this path")
    args = parser.parse_args(list(argv))

    raw_path = args.manifest_opt or args.manifest_path
    if not raw_path:
        raise ProfilerUsageError("memory attribute requires <manifest_or_dir> or --manifest/--root")
    if (
        (args.tp is not None and args.tp < 1)
        or (args.dp is not None and args.dp < 1)
        or (args.ep is not None and args.ep < 1)
    ):
        raise ProfilerUsageError("--tp, --dp, and --ep must be positive integers")
    manifest = _load_manifest_from_path(raw_path)
    weight_manifest = None
    if args.weights_dir:
        weight_manifest = inspect_weights(
            args.weights_dir,
            tp=args.tp or 1,
            dp=args.dp or 1,
            ep=args.ep,
            enable_expert_parallel=bool(args.enable_expert_parallel or (args.ep is not None and args.ep > 1)),
            include_tensors=False,
        )
    enable_ep = args.enable_expert_parallel
    if enable_ep is None and args.ep is not None:
        enable_ep = args.ep > 1
    result = attribute_memory(
        manifest,
        residual_target_bytes=args.residual_target_bytes,
        target_phase=args.target_phase,
        tp=args.tp,
        dp=args.dp,
        enable_expert_parallel=enable_ep,
        weight_manifest=weight_manifest,
        kv_cache_applicable=args.kv_cache_applicable,
    )
    _emit_output(result, args.output)
    return _exit_code("ok") if result.get("status") in ("ok", "partial") else _exit_code("failed")


def _run_forensics(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="mindie-profiler memory forensics",
        description="Run step-monotonic leak and allocation inefficiency forensics.",
        allow_abbrev=False,
    )
    parser.add_argument("manifest_path", nargs="?", default=None, help="manifest JSON or capture directory")
    parser.add_argument("--manifest", "--root", "--remote-root", dest="manifest_opt", default=None,
                        help="manifest JSON or capture directory")
    parser.add_argument("--warmup-steps", type=int, default=1, help="initial warmup steps excluded from leak trend")
    parser.add_argument("--min-post-warmup-steps", type=int, default=None,
                        help="minimum post-warmup steps required for leak verdict")
    parser.add_argument("--min-leak-bytes", type=float, default=None,
                        help="minimum post-warmup byte growth to classify as a leak")
    parser.add_argument("--tp", type=int, default=1, help=argparse.SUPPRESS)
    parser.add_argument("--ep", type=int, default=1, help=argparse.SUPPRESS)
    parser.add_argument("--output", "-o", default=None, help="write JSON atomically to this path")
    args = parser.parse_args(list(argv))

    raw_path = args.manifest_opt or args.manifest_path
    if not raw_path:
        raise ProfilerUsageError("memory forensics requires <manifest_or_dir> or --manifest/--root")
    manifest = _load_manifest_from_path(raw_path)
    result = run_memory_forensics(
        manifest,
        warmup_steps=args.warmup_steps,
        min_post_warmup_steps=args.min_post_warmup_steps,
        min_leak_bytes=args.min_leak_bytes,
    )
    _emit_output(result, args.output)
    return _exit_code("ok")


def _scope_device_id(scope: Any) -> int | None:
    if not isinstance(scope, str):
        return None
    prefix = "device:"
    if not scope.startswith(prefix):
        return None
    suffix = scope[len(prefix):]
    if not suffix.isdigit():
        return None
    return int(suffix)


def _declared_device_ids(doc: Mapping[str, Any], peak: Mapping[str, Any]) -> list[int]:
    found: list[int] = []
    for candidate in (doc.get("device_id"), peak.get("device_id")):
        if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate not in found:
            found.append(candidate)
    for scope in (peak.get("scope"), doc.get("scope")):
        parsed = _scope_device_id(scope)
        if parsed is not None and parsed not in found:
            found.append(parsed)
    return found


def _extract_peak_dict(doc: Mapping[str, Any], *, device_id: int | None = None) -> Mapping[str, Any]:
    devices = doc.get("devices")
    if isinstance(devices, list):
        target_device = 0 if device_id is None else device_id
        for item in devices:
            if (
                isinstance(item, Mapping)
                and not isinstance(item.get("device_id"), bool)
                and item.get("device_id") == target_device
            ):
                peak = item.get("peak")
                return peak if isinstance(peak, Mapping) else {}
        return {
            "missing_device_id": target_device,
            "reason": f"device_id_{target_device}_missing",
            "available_device_ids": [
                item.get("device_id")
                for item in devices
                if isinstance(item, Mapping) and "device_id" in item
            ],
        }
    peak = doc["peak"] if isinstance(doc.get("peak"), Mapping) else doc
    if device_id is not None:
        declared = _declared_device_ids(doc, peak)
        if declared and any(found != device_id for found in declared):
            return {
                "missing_device_id": device_id,
                "reason": f"device_id_{device_id}_missing",
                "available_device_ids": declared,
            }
    return peak


def _run_compare(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="mindie-profiler memory compare",
        description="Compare two measured/sampled HBM peak JSON files or attribution reports.",
        allow_abbrev=False,
    )
    parser.add_argument("positional", nargs="*", help="optional <baseline.json> <candidate.json>")
    parser.add_argument("--baseline", "--base", dest="baseline", default=None, help="baseline peak or attribution JSON")
    parser.add_argument("--candidate", "--cand", dest="candidate", default=None, help="candidate peak or attribution JSON")
    parser.add_argument(
        "--device-id",
        type=int,
        default=None,
        help="device id to select from multi-device attribution (default: 0)",
    )
    parser.add_argument("--tp", type=int, default=1, help=argparse.SUPPRESS)
    parser.add_argument("--ep", type=int, default=1, help=argparse.SUPPRESS)
    parser.add_argument("--output", "-o", default=None, help="write JSON atomically to this path")
    args = parser.parse_args(list(argv))

    positional = list(args.positional or ())
    if len(positional) > 2:
        raise ProfilerUsageError("memory compare accepts at most two positional JSON files")
    base_raw = args.baseline or (positional[0] if len(positional) >= 1 else None)
    cand_raw = args.candidate or (positional[1] if len(positional) >= 2 else None)
    if not base_raw or not cand_raw:
        raise ProfilerUsageError("memory compare requires both baseline and candidate JSON paths")

    base_doc = _read_json_object(Path(base_raw).expanduser())
    cand_doc = _read_json_object(Path(cand_raw).expanduser())
    base_peak = _extract_peak_dict(base_doc, device_id=args.device_id)
    cand_peak = _extract_peak_dict(cand_doc, device_id=args.device_id)
    result = compare_peaks(base_peak, cand_peak)
    missing_reasons: list[dict[str, str]] = []
    for side, extracted in (("baseline", base_peak), ("candidate", cand_peak)):
        missing_dev = extracted.get("missing_device_id")
        if missing_dev is not None:
            available = extracted.get("available_device_ids")
            missing_reasons.append({
                "code": f"device_id_{missing_dev}_missing",
                "message": (
                    f"{side} report has no peak for requested device_id={missing_dev} "
                    f"(available: {available})"
                ),
            })
    if missing_reasons:
        result = {
            **result,
            "comparable": False,
            "reasons": missing_reasons,
            "delta_bytes": None,
            "ratio": None,
        }
    _emit_output(result, args.output)
    return _exit_code("ok") if result.get("comparable") else _exit_code("incomparable")


def _root_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mindie-profiler memory",
        description="Read-only HBM attribution, leak forensics, peak comparison, and safetensors weight inspection.",
        allow_abbrev=False,
    )
    parser.add_argument("action", choices=MEMORY_SUBCOMMANDS, help="memory subcommand")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(argv or ())
    if not raw or raw[0] in {"-h", "--help"}:
        _root_parser().print_help()
        return _exit_code("ok")
    action = raw[0]
    rest = raw[1:]
    if action == "attribute":
        return _run_attribute(rest)
    if action == "forensics":
        return _run_forensics(rest)
    if action == "compare":
        return _run_compare(rest)
    if action == "weights":
        return _run_weights(rest)
    print(
        f"mindie_profiler memory: unknown subcommand {action!r} "
        f"(choose from {', '.join(MEMORY_SUBCOMMANDS)})",
        file=sys.stderr,
    )
    return _exit_code("usage_error")


__all__ = ["MEMORY_SUBCOMMANDS", "main"]

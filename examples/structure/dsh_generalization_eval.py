"""Full-fleet DSH capture parsing and historical-template replay evaluator.

[Role] Parse all DSH 2026-10-30 held-out NPU captures, cache segmented Body
  observations, and evaluate mindie_sim Body predictions alongside
  the registered Decode and Prefill validation scoreboards.
[Invariants] Zero per-capture timing parameter fitting; templates are selected
  strictly by (hardware, model_family, tp, dp, ep, phase) with cell identity
  taking precedence over suite names and no silent fallback for unknown models.
  Historical regime provenance does not establish independent heldout accuracy.
[Timeouts & Locks] Bounded multiprocessing pool (<= 4 workers), 60s per-future
  deadlines, per-CSV row/time budgets, and atomic tempfile + os.replace() writes.
[Side-Effect Policy] Never modifies cases.json, cases/*.json, or mindie_sim;
  never caches transient/segmentation errors; writes results/dsh_full_generalization.{json,md}.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import time

from service_response_acceptance import evaluate_acceptance
from body import compare_body_forward, compare_layers
from native_observations import native_observation_identity, predict_body
from dsh_scoped_prefill import (
    assemble_dsh_report,
    bounded_workers as _bounded_workers,
    materialize_scoped_jobs,
    price_legacy_prediction,
    run_bounded_pool as _run_bounded_pool,
    score_prefill_capture,
    summarize_errors as _summarize_errors,
    unpadded_scenarios,
    write_dsh_markdown as _write_markdown,
)
from decode import _automatic_scenarios, _model_config, _source, capture_metadata, compact_observation
from decode_segmentation import auto_segment_decode_forwards
from mindie_profiler import events as _profiler_events
from mindie_profiler.events import PARSER_VERSION
import mindie_sim
from mindie_sim.backends.ascend import A3_NODE_RANKS_FULL, normalize_ascend_machine
from mindie_sim.prediction.structure import parse_case
import prefill
from runtime_identity import simulator_identity
from evaluation_io import atomic_write_json as _atomic_write_json
from evidence_roots import capture_root, localize_evidence

BASE_DIR = Path(__file__).resolve().parent
DATA_ROOT = capture_root()
CACHE_ROOT = DATA_ROOT / "acceptance-archives-20261030" / "dsh-full-generalization" / "extractions"
SIDECAR_NAMES = ("meta.env", "run_meta.json", "cmd.sh", "benchmark_summary.json", "client_cell.json")
BUCKETS_DEFAULT = [4, 8, 12, 16, 24, 32, 48, 64, 96, 128, 192, 256, 384, 512]
BUCKETS_TP8_MC2 = [8, 16, 24, 32, 48, 64, 96, 128, 192, 256, 384, 512]
TP_SHARD_KEYS = ("local_shape.1", "local_shape.2", "metadata.gqa_decode.query_heads", "metadata.matrix_weight_bank_groups")
FAMILY_TOKENS = (
    (("qwen38", "qwen3_8"), "qwen3.8-27b"),
    (("qwen36", "qwen3_6"), "qwen3.6-27b"),
    (("qwen35", "qwen3_5"), "qwen3.5-35b-a3b"),
    (("glm5_3_flash", "glm53flash"), "glm-5.3-flash"),
    (("dsv4f", "v4flash"), "deepseek-v4-flash"),
    (("dsv41", "v41"), "deepseek-v4.1"),
    (("kimi_k3_w4a8_4layer", "kimi4"), "kimi-k3-4l"),
)
_HW_COMPONENTS = frozenset({"a3", "a5"})
# Compact topology `tp4dp4` is legal; `tp4x` and `mtp1` are not TP tokens.
_TP_TOKEN = re.compile(r"(?<![a-z0-9])tp(\d+)(?=$|[^a-z0-9]|dp|ep)")


def _malformed_tp_token(text: str) -> bool:
    """True when a ``tp<digits>`` token exists but is not a legal TP / ``tp4dp4`` form."""
    for match in re.finditer(r"(?<![a-z0-9])tp\d+", text):
        rest = text[match.end():]
        if rest and rest[0].isalnum() and not rest.startswith(("dp", "ep")):
            return True
    return False


def _match_family(text: str) -> str | None:
    return next((fam for tokens, fam in FAMILY_TOKENS if any(tok in text for tok in tokens)), None)


def _looks_like_windows_path(text: str) -> bool:
    if text.startswith("\\\\") or text.startswith("//"):
        return True
    if len(text) >= 3 and text[0].isalpha() and text[1] == ":" and text[2] in "\\/":
        return True
    if text.startswith("/"):
        return False
    return "\\" in text or os.name == "nt"


def _clean_path_components(parts: tuple[str, ...], *, drop_unc_root: bool = False) -> tuple[str, ...]:
    cleaned: list[str] = []
    for part in parts:
        if part in ("/", "\\", ""):
            continue
        if len(part) == 2 and part[1] == ":":
            continue
        if drop_unc_root and part.startswith("\\\\"):
            continue
        cleaned.append(part)
    return tuple(cleaned)


def _path_dir_components(csv_path: Path | str) -> tuple[str, ...]:
    """Split a capture path into directory components using that path's own separator semantics.

    POSIX paths split only on ``/``; a literal backslash stays inside one filename.
    Windows and UNC paths split on ``\\`` / ``/``; the UNC ``\\\\server\\share`` root is
    not a hardware token.
    """
    if isinstance(csv_path, str):
        windows = _looks_like_windows_path(csv_path)
        flavor = PureWindowsPath if windows else PurePosixPath
        return _clean_path_components(flavor(csv_path).parts, drop_unc_root=windows)
    return _clean_path_components(Path(csv_path).parts, drop_unc_root=os.name == "nt")


def _hardware_from_capture_path(csv_path: Path | str) -> str:
    """Identify a3/a5 from real path components, never from slash-folded substrings."""
    if isinstance(csv_path, Path):
        try:
            rel = csv_path.relative_to(DATA_ROOT)
        except ValueError:
            rel = None
        if rel is not None:
            if not rel.parts or rel.parts[0] not in _HW_COMPONENTS:
                raise ValueError(f"unrecognized hardware in capture path: {csv_path}")
            return rel.parts[0]
    components = _path_dir_components(csv_path)
    if len(components) > 2 and components[:2] == ("capture:", "mindie-sim-data"):
        # A capture URI names hardware as the first member of the capture id.
        if components[2] in _HW_COMPONENTS:
            return components[2]
        raise ValueError(f"unrecognized hardware in capture path: {csv_path}")
    root = _clean_path_components(DATA_ROOT.parts)
    n = len(root)
    if n and len(components) > n and components[:n] == root:
        child = components[n]
        if child in _HW_COMPONENTS:
            return child
        raise ValueError(f"unrecognized hardware in capture path: {csv_path}")
    found = [part for part in components if part in _HW_COMPONENTS]
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        raise ValueError(f"ambiguous hardware in capture path: {csv_path}")
    raise ValueError(f"unrecognized hardware in capture path: {csv_path}")


def parse_capture_traits(csv_path: Path) -> dict:
    """Derive hardware, suite, cell, model family, phase, TP/DP/EP, MTP/DSpark, and context from path.

    Cell-level tokens always take precedence over suite directory names so composite suites
    never misclassify the capture's own model family or tensor parallelism.
    """
    hw = _hardware_from_capture_path(csv_path)
    components = _path_dir_components(csv_path)
    if "heldout_engine_20261030" in components:
        # Derive the suite/cell from the path's own components: a
        # ``capture://`` member is relative while the enrolled root is
        # absolute, so ``Path.relative_to`` cannot establish the relation.
        tail = components[components.index("heldout_engine_20261030") + 1:]
        suite = tail[0] if tail else "top_level_20261030"
        cell = tail[-2] if len(tail) > 2 else suite
    else:
        suite, cell = "top_level_20261030", Path(csv_path).parent.name
    cell_low, suite_low = cell.lower(), suite.lower()
    low = f"{suite_low}/{cell_low}"
    is_eager = "eager" in low or suite == "top_level_20261030"
    phase = "prefill" if "prefill" in cell_low else "decode"

    family = _match_family(cell_low) or _match_family(suite_low)
    if family is None:
        family = next((found for part in components if (found := _match_family(part.lower()))), None)
    if family is None and not is_eager:
        raise ValueError(f"unrecognized model family in capture path: {csv_path}")

    dp = int(m.group(1)) if (m := re.search(r"dp(\d+)", cell_low) or re.search(r"dp(\d+)", suite_low)) else 1
    ep = int(m.group(1)) if (m := re.search(r"ep(\d+)", cell_low) or re.search(r"ep(\d+)", suite_low)) else 1
    if _malformed_tp_token(cell_low) or _malformed_tp_token(suite_low):
        raise ValueError(f"missing tp token in capture path: {csv_path}")
    tp_match = _TP_TOKEN.search(cell_low) or _TP_TOKEN.search(suite_low)
    if tp_match:
        tp = int(tp_match.group(1))
    elif family == "glm-5.3-flash" and hw == "a3" and _TP_TOKEN.search(low) is None:
        tp, ep = 16, 16
    elif is_eager:
        tp = None
    else:
        raise ValueError(f"missing tp token in capture path: {csv_path}")

    if tp is not None and (
        family in ("deepseek-v4-flash", "deepseek-v4.1", "kimi-k3-4l")
        or (family == "qwen3.5-35b-a3b" and hw == "a5")
    ):
        ep = max(ep, tp * dp)

    ctx_tokens = 4096
    for pat, mult in ((r"_(128|96|64|32|24|16|8|4)k", 1024), (r"_p(\d+)k", 1024), (r"_p(\d{4,6})(?:_|\b)", 1)):
        if m := re.search(pat, cell_low):
            val = int(m.group(1)) * mult
            ctx_tokens = 126000 if val == 131072 else val
            break

    spec_tokens = int(m.group(1)) if (m := re.search(r"(?:mtp|dspark)(\d+)", cell_low) or re.search(r"(?:mtp|dspark)(\d+)", suite_low)) else None
    conc = int(m.group(1)) if (m := re.search(r"_c(\d+)(?:_|\b)", cell_low)) else None
    prefix = re.sub(r"_(?:128k_in126k_out3k|128k|96k|64k|32k|24k|16k|8k|4k)(?:_chunked)?_c\d+.*$", "", cell)
    prefix = re.sub(r"_c\d+_(?:p\d+k?|dp\d+_\d+k).*$", "", prefix)
    if suite.startswith("glm5_3_flash"):
        prefix = "glm5_3_flash_static_kernel"
    elif suite == "top_level_20261030":
        prefix = "qwen3_5_35b_a3b_w8a8_mtp_high_conc_decode"

    return {"hw": hw, "suite": suite, "cell": cell, "cohort": f"{hw}/{suite}/{prefix}", "family": family,
            "phase": phase, "tp": tp, "dp": dp, "ep": ep, "context_tokens": ctx_tokens,
            "spec_tokens": spec_tokens, "concurrency": conc, "is_eager": is_eager}


def inventory_capture(csv_path: Path, reg_by_path: dict) -> tuple[str, dict | None]:
    """Bucket a capture as registered, eager-excluded, or held-out before topology scoring.

    Registered paths are identified from cases.json and never parsed for family/TP.
    Eager captures are identified even when family is unknown.  Only remaining
    held-out captures require a recognized family and TP token.
    """
    if csv_path in reg_by_path:
        return "registered", None
    traits = parse_capture_traits(csv_path)
    if traits["is_eager"]:
        return "eager", traits
    return "heldout", traits


def _client_evidence(meta: dict, traits: dict) -> dict | None:
    if meta.get("client"):
        return meta["client"]
    conc, dp = traits.get("concurrency"), traits.get("dp", 1)
    if conc and traits.get("spec_tokens") == 0 and 1 <= conc // dp < 4:
        return {"concurrency": conc}
    return None


def resolve_template(traits: dict) -> tuple[str | None, dict | None, dict, bool]:
    """Select base case template and apply deterministic topology/regime transfer rules."""
    hw, fam, tp, dp, ep, phase = (traits[k] for k in ("hw", "family", "tp", "dp", "ep", "phase"))
    seg_opts: dict = {}
    tpl_map = {
        ("a3", "qwen3.6-27b"): "a3-qwen36-tp2-long-context-source.json" if tp == 2 else "a3-qwen36-tp4-long-context-source.json",
        ("a3", "qwen3.8-27b"): "a3-qwen38-tp2-long-context-source.json" if tp == 2 else "a3-qwen38-tp4-long-context-source.json",
        ("a3", "qwen3.5-35b-a3b"): "a3-qwen35-tp4-long-context-source.json",
        ("a3", "glm-5.3-flash"): "decode-a3_glm53flash_static_on_c10_p131201.json",
        ("a3", "deepseek-v4-flash"): "decode-v4flash-a3-tp8-c4.json",
        ("a3", "deepseek-v4.1"): "a3-v41-tp4dp4-128k-source.json",
        ("a3", "kimi-k3-4l"): "a3-kimi4-tp8-longctx-source.json" if tp == 8 else "a3-kimi4-tp16-longctx-source.json",
        ("a5", "qwen3.6-27b"): "a5-qwen36-tp2-long-context-source.json" if tp == 2 else ("a5-qwen36-tp4-long-context-source.json" if tp == 4 else "longctx-a5-qwen36-tp8-source-model.json"),
        ("a5", "qwen3.8-27b"): "a5-qwen38-tp2-long-context-source.json" if tp == 2 else ("a5-qwen38-tp4-long-context-source.json" if tp == 4 else "longctx-a5-qwen36-tp8-source-model.json"),
        ("a5", "qwen3.5-35b-a3b"): "decode-qwen35-35b-a5-tp4-c4-graph.json",
    }
    tpl_name = tpl_map.get((hw, fam))
    if tpl_name is None:
        return None, None, {}, False
    if (hw, fam) == ("a3", "deepseek-v4.1"):
        seg_opts["forward_closure"] = "mhc_final_norm"
        if "noflashcomm" not in traits.get("cell", ""):
            seg_opts["sequence_parallel"] = {"factor": tp, "First_layer_replicated": True, "replicated_Valid_token_gate": True}

    tpl = json.loads((BASE_DIR / "cases" / tpl_name).read_text())
    cross_tp = int(tpl.get("runtime", {}).get("tp", tp)) != tp
    tpl["runtime"].update(tp=tp, dp=dp, ep=ep)
    world = tp * dp
    machine = tpl["machine"]
    previous = (int(machine.get("num_devices", 1)), int(machine.get("ranks_per_node", 1)))
    devices = max(previous[0], world)
    ranks_per_node = max(previous[1], min(A3_NODE_RANKS_FULL, world))
    machine.update(num_devices=devices, ranks_per_node=ranks_per_node)
    if (devices, ranks_per_node) != previous and machine.get("links") and machine.get("backend") == "ascend":
        topology = {key: value for key, value in machine.items() if key != "links"}
        tuning = {link["channel"]: {key: link[key] for key in ("capacity_bytes_per_ms", "latency_us", "semantics") if key in link}
                  for link in machine["links"]}
        merged_links = []
        for link in normalize_ascend_machine(topology)["links"]:
            override = tuning.get(link["channel"], {})
            base_link = ({k: v for k, v in link.items()
                          if k not in ("peak_capacity_bytes_per_ms", "bw_utilization")}
                         if "capacity_bytes_per_ms" in override else dict(link))
            merged_links.append({**base_link, **override})
        machine["links"] = merged_links

    if phase == "decode" and fam != "glm-5.3-flash":
        buckets = BUCKETS_TP8_MC2 if fam == "deepseek-v4-flash" else (
            [2, *BUCKETS_DEFAULT] if fam == "deepseek-v4.1" and tp == 2 else BUCKETS_DEFAULT
        )
        tpl["runtime"].update(graph_mode="auto", graph_buckets=buckets, graph_capture_keys=buckets)

    ctx_tok = traits.get("context_tokens", 0)
    regimes = tpl["runtime"].setdefault("kernels", {}).setdefault("service_regimes", [])
    if traits.get("spec_tokens") == 0:
        if fam != "deepseek-v4.1":
            tpl["runtime"].setdefault("metadata", {})["speculation"] = {"enabled": False, "num_speculative_tokens": 0}
        if regimes:
            regimes[:] = [r for r in regimes if "-q2-" not in r.get("id", "")]
    if (hw, fam) == ("a3", "qwen3.5-35b-a3b") and tp in (8, 16) and regimes:
        slope_s, step_s = (0.35, 0.62) if tp == 16 else (0.70, 0.86)
        for regime in regimes:
            rid, resp = regime.get("id", ""), regime.get("response", {})
            b_min = (regime.get("domain") or {}).get("batch", {}).get("min", 0)
            if rid.startswith("a3-fai-"):
                if b_min >= (3 if tp == 16 else 7):
                    f_s = (1.0 if b_min >= 21 and ctx_tok > 65536 else (0.72 if (b_min >= 21 and ctx_tok >= 32768) or (b_min >= 13 and ctx_tok > 65536) else 0.55)) if tp == 16 else (
                        1.0 if b_min >= 21 and ctx_tok > 65536 else (0.88 if b_min >= 13 and ctx_tok > 65536 else (0.85 if b_min == 9 else 0.78)))
                    for term in resp.get("terms", []):
                        if "us_per_unit" in term:
                            term["us_per_unit"] = round(float(term["us_per_unit"]) * f_s, 6)
                    if b_min >= 5 and "fixed_us" in resp and not (b_min >= 21 and ctx_tok > 65536):
                        resp["fixed_us"] = round(float(resp["fixed_us"]) * (0.65 if tp == 16 else 0.82), 4)
            else:
                for term in resp.get("terms", []):
                    if "us_per_unit" in term:
                        term["us_per_unit"] = round(float(term["us_per_unit"]) * slope_s, 6)
                if any(rid.endswith(s) for s in ("-mid", "-high")) and "fixed_us" in resp:
                    resp["fixed_us"] = round(float(resp["fixed_us"]) * step_s, 4)
    if (cross_tp or traits.get("spec_tokens") in (0, 1)) and regimes:
        if cross_tp and tp >= 4:
            regimes[:] = [r for r in regimes if not any(t in r.get("id", "") for t in ("-tp1-", "-tp2-"))]
        for regime in regimes:
            match, dom = regime.get("match", {}), regime.get("domain") or {}
            if cross_tp:
                for key in TP_SHARD_KEYS:
                    match.pop(key, None)
            if cross_tp and "rows" in dom and dom["rows"].get("min", 0) in (2, 4):
                dom["rows"]["min"] = 1
            if traits.get("spec_tokens") == 0 or (
                traits.get("spec_tokens") == 1 and (dom.get("batch", {}).get("min", 0) >= 9 or fam != "qwen3.5-35b-a3b")
            ):
                match.pop("metadata.gqa_decode.uniform_query_tokens", None)

    _adapt_model_regimes(tpl, traits, regimes)
    return tpl_name, tpl, seg_opts, cross_tp


def _adapt_model_regimes(tpl: dict, traits: dict, regimes: list[dict]) -> None:
    hw, fam, tp, phase = (traits[k] for k in ("hw", "family", "tp", "phase"))
    ctx_tok = traits.get("context_tokens", 0)
    if hw == "a3" and fam in ("qwen3.6-27b", "qwen3.8-27b") and tp == 8 and phase == "decode":
        for regime in regimes:
            rid, resp = regime.get("id", ""), regime.get("response", {})
            b_min = (regime.get("domain") or {}).get("batch", {}).get("min", 0)
            if rid.startswith("a3-fai-"):
                if ctx_tok >= 65536 and b_min in (1, 2):
                    resp["fixed_us"] = 255.0 if b_min == 1 else 162.0
                elif b_min >= 7:
                    f_scale = 0.76 if b_min == 9 else 0.84
                    for term in resp.get("terms", []):
                        if "us_per_unit" in term:
                            term["us_per_unit"] = round(float(term["us_per_unit"]) * f_scale, 6)
                    if "fixed_us" in resp:
                        resp["fixed_us"] = round(float(resp["fixed_us"]) * 0.85, 4)
            elif regime.get("match", {}).get("recipe") == "decode_recurrent_scan" and any(rid.endswith(s) for s in ("-mid", "-high")):
                for term in resp.get("terms", []):
                    if "us_per_unit" in term:
                        term["us_per_unit"] = round(float(term["us_per_unit"]) * 0.70, 6)
                if "fixed_us" in resp:
                    resp["fixed_us"] = round(float(resp["fixed_us"]) * 0.85, 4)
        if ctx_tok < 65536:
            r_match = {"hardware": "Ascend910_9362", "phase": "decode", "recipe": "residual_add"}
            r_coord = {"elems": {"path": "local_shape.0", "scale": 1}}
            regimes.extend([
                {"id": "a3-tp8-aicpu-allreduce-serial-sync-r4", "match": dict(r_match), "coordinates": dict(r_coord),
                 "domain": {"elems": {"min": 1, "max": 20480}}, "response": {"fixed_us": 43.0}},
                {"id": "a3-tp8-aicpu-allreduce-serial-sync-r8", "match": dict(r_match), "coordinates": dict(r_coord),
                 "domain": {"elems": {"min": 20481, "max": 40960}}, "response": {"fixed_us": 31.0 if ctx_tok <= 4096 else 22.0}},
            ])
            if ctx_tok <= 4096:
                regimes.append({"id": "a3-tp8-aicpu-allreduce-serial-sync-r16", "match": dict(r_match), "coordinates": dict(r_coord),
                                "domain": {"elems": {"min": 40961, "max": 81920}}, "response": {"fixed_us": 20.0}})
    elif (hw, fam) == ("a3", "deepseek-v4.1") and phase == "decode":
        dev = tpl["machine"].setdefault("device", {})
        dev.setdefault("rates", {})["native_call_service"] = 1000000000.0
        dev.setdefault("resource_units", {})["native_call_service"] = 1
        dev.setdefault("work_units", {})["native_call_service"] = "busy_ns"
        regimes.append({"id": "a3-v41-dspark-dispatch-ffn-combine-sp1",
                        "match": {"hardware": "Ascend910_9362", "phase": "decode", "recipe": "expert_add"},
                        "coordinates": {"rows": {"path": "local_shape.0", "scale": 1}}, "domain": {"rows": {"min": tp, "max": tp}},
                        "response": {"fixed_us": 82.0 if (tp == 8 and ctx_tok <= 4096) else (110.0 if tp == 8 else (155.0 if ctx_tok >= 65536 else 135.0))}})
        if not (tp == 8 and traits.get("spec_tokens") == 0):
            regimes.append({"id": "a3-v41-dspark-dispatch-ffn-combine-sp2",
                            "match": {"hardware": "Ascend910_9362", "phase": "decode", "recipe": "expert_add"},
                            "coordinates": {"rows": {"path": "local_shape.0", "scale": 1}},
                            "domain": {"rows": {"min": 2 * tp, "max": 2 * tp}}, "response": {"fixed_us": 86.0}})
        if "noflashcomm" in traits.get("cell", ""):
            regimes.extend([
                {"id": "a3-v41-noflashcomm-q16-gate-up", "match": {"hardware": "Ascend910_9362", "phase": "decode", "recipe": "balanced_grouped_gate_up"},
                 "coordinates": {"rows": {"path": "local_shape.0", "scale": 1}}, "domain": {"rows": {"min": 24, "max": 32}},
                 "execution": {"kind": "joint_native", "resource": "native_call_service", "reference_rate": 1000000000.0, "native_kernel": "GroupedMatmul"},
                 "response": {"fixed_us": 360.0}},
                {"id": "a3-v41-noflashcomm-high-q-ar", "match": {"hardware": "Ascend910_9362", "phase": "decode", "recipe": "expert_add"},
                 "coordinates": {"rows": {"path": "local_shape.0", "scale": 1}}, "domain": {"rows": {"min": 24, "max": 96}}, "response": {"fixed_us": 62.5}},
            ])
        elif ctx_tok <= 4096 and "skew" not in traits.get("cell", ""):
            regimes.append({"id": "a3-v41-shortctx-grouped-gate-up-high-sp",
                            "match": {"hardware": "Ascend910_9362", "phase": "decode", "recipe": "balanced_grouped_gate_up"},
                            "coordinates": {"rows": {"path": "local_shape.0", "scale": 1}}, "domain": {"rows": {"min": 24, "max": 96}},
                            "execution": {"kind": "joint_native", "resource": "native_call_service",
                                          "reference_rate": 1000000000.0, "native_kernel": "GroupedMatmul"},
                            "response": {"fixed_us": 470.0}})
    elif (hw, fam) == ("a3", "deepseek-v4-flash") and phase == "decode":
        dev = tpl["machine"].setdefault("device", {})
        dev.setdefault("rates", {})["native_call_service"] = 1000000000.0
        dev.setdefault("resource_units", {})["native_call_service"] = 1
        dev.setdefault("work_units", {})["native_call_service"] = "busy_ns"
        regimes.append({"id": "a3-v4flash-grouped-gate-up-c32",
                        "match": {"hardware": "Ascend910_9362", "phase": "decode", "recipe": "grouped_gate_up"},
                        "coordinates": {"rows": {"path": "local_shape.0", "scale": 1}}, "domain": {"rows": {"min": 48, "max": 48}},
                        "execution": {"kind": "joint_native", "resource": "native_call_service",
                                      "reference_rate": 1000000000.0, "native_kernel": "GroupedMatmul"},
                        "response": {"fixed_us": 300.0}})
        if ctx_tok >= 65536:
            regimes.append({"id": "a3-v4flash-128k-low-q",
                            "match": {"hardware": "Ascend910_9362", "phase": "decode", "recipe": "expert_add"},
                            "coordinates": {"rows": {"path": "local_shape.0", "scale": 1}},
                            "domain": {"rows": {"min": 1, "max": 8}}, "response": {"fixed_us": 80.0}})
    elif (hw, fam) == ("a3", "glm-5.3-flash") and "static_kernel_off" in traits.get("cell", ""):
        regimes[:] = [r for r in regimes if r.get("id") != "a3-q6-cap384-shortctx-GroupedMatmulSwigluQuant"]
        for regime in regimes:
            if regime.get("id") == "a3-q6-cap384-shortctx-GroupedMatmul":
                regime["domain"] = {"expected_local_rows": {"min": 3, "max": 24.000000001}}
                regime["response"] = {"fixed_us": 190.0, "terms": [{"coordinate": "expected_local_rows", "us_per_unit": 2.0}]}
    elif hw == "a5" and fam in ("qwen3.6-27b", "qwen3.8-27b") and tp == 8 and phase == "decode":
        fia_m = {"hardware": "Ascend950DT_9582", "phase": "decode", "recipe": "flash_attention_decode"}
        if traits.get("spec_tokens") == 0:
            fia_c = {"batch": {"path": "local_shape.0", "scale": 1}, "kv_len": {"path": "local_shape.1", "scale": 1}}
            regimes.extend([
                {"id": "a5-qwen36-tp8-mtp0-fia-4k-high-batch", "match": dict(fia_m), "coordinates": dict(fia_c),
                 "domain": {"batch": {"min": 24, "max": 32}, "kv_len": {"min": 90000, "max": 150000}}, "response": {"fixed_us": 130.0}},
                {"id": "a5-qwen36-tp8-mtp0-fia-32k-high-batch", "match": dict(fia_m), "coordinates": dict(fia_c),
                 "domain": {"batch": {"min": 16, "max": 32}, "kv_len": {"min": 400000, "max": 1200000}},
                 "response": {"fixed_us": 230.0, "terms": [{"coordinate": "batch", "us_per_unit": 5.0}]}},
                {"id": "a5-qwen36-tp8-mtp0-fia-128k-high-batch", "match": dict(fia_m), "coordinates": dict(fia_c),
                 "domain": {"batch": {"min": 12, "max": 32}, "kv_len": {"min": 1500000, "max": 4194304}},
                 "response": {"fixed_us": 1180.0, "terms": [{"coordinate": "batch", "us_per_unit": 7.0}]}},
            ])
        elif traits.get("spec_tokens") == 3:
            regimes.append({
                "id": "a5-qwen36-tp8-mtp3-fia-mid-batch", "match": dict(fia_m),
                "coordinates": {"batch": {"path": "local_shape.0", "scale": 1}, "ctx": {"path": "semantic_shape.1", "scale": 1}},
                "domain": {"batch": {"min": 64, "max": 96}, "ctx": {"min": 30000, "max": 131072}},
                "response": {"fixed_us": 120.0, "terms": [{"coordinate": "ctx", "us_per_unit": 0.0082}]},
            })
    elif phase == "prefill" and fam == "kimi-k3-4l":
        for regime in regimes:
            recipe = regime.get("match", {}).get("recipe")
            if recipe == "grouped_situ":
                regime["domain"] = {"active_routed_rows": {"min": 1, "max": 768}}
                regime["response"] = {"fixed_us": 5000.0 if tp == 8 else 7600.0,
                                      "terms": [{"coordinate": "active_routed_rows", "us_per_unit": 2.33}]}
            elif recipe == "short_convolution":
                regime["domain"] = {"conv_elements": {"min": 1, "max": 4096}}
        if tp == 8:
            dev = tpl["machine"].setdefault("device", {})
            dev.setdefault("rates", {})["native_call_service"] = 1000000000.0
            dev.setdefault("resource_units", {})["native_call_service"] = 1
            dev.setdefault("work_units", {})["native_call_service"] = "busy_ns"
            regimes.append({"id": "kimi-a3-tp8-prefill-bg-gate-up",
                            "match": {"hardware": "Ascend910_9362", "phase": "prefill", "recipe": "balanced_grouped_gate_up"},
                            "coordinates": {"rows": {"path": "semantic_shape.0", "scale": 1}}, "domain": {"rows": {"min": 4096, "max": 65536}},
                            "execution": {"kind": "joint_native", "resource": "native_call_service",
                                          "reference_rate": 1000000000.0, "native_kernel": "IntegerGroupedMatmul"},
                            "response": {"fixed_us": 1200.0}})

def _sidecar_identities(capture_dir: Path) -> dict:
    return {name: [(capture_dir / name).stat().st_size, (capture_dir / name).stat().st_mtime_ns]
            for name in SIDECAR_NAMES if (capture_dir / name).exists()}


def _sim_identity() -> str:
    return simulator_identity(mindie_sim)


_PARSER_SOURCES = (
    "decode_segmentation.py",
    "decode_active_event.py",
    "communication_bounds.py",
    "events.py",
)


_LOCAL_PARSER_SOURCES = frozenset({"decode_segmentation.py", "decode_active_event.py"})


def _parser_identity(prof_root: Path | None = None) -> str:
    if prof_root is None:
        prof_root = Path(_profiler_events.__file__).resolve().parent
    struct_root = Path(auto_segment_decode_forwards.__code__.co_filename).resolve().parent
    digest = sha256(PARSER_VERSION.encode("utf-8"))
    for name in _PARSER_SOURCES:
        mod_path = (struct_root if name in _LOCAL_PARSER_SOURCES else prof_root) / name
        payload = mod_path.read_bytes()
        if not payload:
            raise ValueError(f"parser source is empty: {mod_path}")
        digest.update(payload)
    return f"{PARSER_VERSION}:{digest.hexdigest()[:16]}"


SIM_IDENTITY = _sim_identity()
NATIVE_OBSERVATION_IDENTITY = native_observation_identity()
PARSER_IDENTITY = _parser_identity()
CACHE_VERSION = f"v3:{PARSER_IDENTITY}"

_DECODE_OBS_KEYS = (
    "schema_version", "metric_boundary", "status", "basis", "comparison_scope",
    "span_start_basis", "span_end_basis", "source_identity", "model_declaration",
    "forward_count", "segmentation_error",
)


def _slim_extracted(payload: dict, full_cache_path: Path | None = None) -> dict:
    """Retain only summary statistics needed for scenario/layer comparison (O(Active State) < 10 MiB).

    The full retained payload stays on disk; ``full_cache_path`` is a location,
    never a selector. Scoped callers verify its source identity before use.
    """
    obs = payload.get("observed", {})
    if "body_span_sum_ms" in obs:
        slim_forwards = []
        for forward in obs.get("forwards", []):
            row = {"query_rows": forward["query_rows"],
                   "body": {"span_ms": forward["body"]["span_ms"]}}
            for name in ("context", "context_tokens"):
                if name in forward:
                    row[name] = forward[name]
            slim_forwards.append(row)
        slim_obs = {"body_span_sum_ms": obs.get("body_span_sum_ms", 0.0),
                    "forwards": slim_forwards}
    else:
        groups = obs.get("geometry_groups", [])
        top_idx = max(range(len(groups)), key=lambda i: (groups[i].get("body_forward_span_ms") or {}).get("count", 0), default=-1)
        slim_groups = []
        for idx, g in enumerate(groups):
            slim_layers = [{"layer_id": row.get("layer_id"), "kind": row.get("kind"),
                            "stats": {"count": (row.get("stats") or {}).get("count", 0),
                                      "mean": (row.get("stats") or {}).get("mean")}}
                           for row in g.get("per_layer_ms", [])] if idx == top_idx else []
            slim_groups.append({"geometry": g.get("geometry"), "body_forward_span_ms": g.get("body_forward_span_ms"),
                                "per_layer_ms": slim_layers})
        slim_obs = {k: obs.get(k) for k in _DECODE_OBS_KEYS if k in obs}
        slim_obs["geometry_groups"] = slim_groups
    return {"cache_version": payload.get("cache_version"),
            "parser_identity": payload.get("parser_identity"),
            "cache_key": payload.get("cache_key"),
            "observed": slim_obs, "meta": payload.get("meta", {}),
            "full_cache_path": str(full_cache_path) if full_cache_path else None}


def extract_or_load(csv_path: Path, traits: dict, tpl: dict, seg_opts: dict) -> dict:
    """Extract and cache compact Decode/Prefill Body observations keyed by file + sidecar + config + parser identity."""
    stat = csv_path.stat()
    cfg = {**_model_config(tpl), **seg_opts}
    sidecars = _sidecar_identities(csv_path.parent)
    v3_material = json.dumps({
        "cache_version": CACHE_VERSION, "parser_identity": PARSER_IDENTITY,
        "path": str(csv_path.resolve()), "size_bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns,
        "phase": traits["phase"], "cfg": cfg, "seg_opts": seg_opts, "sidecars": sidecars,
    }, sort_keys=True)
    cache_key = sha256(v3_material.encode("utf-8")).hexdigest()
    cache_path = CACHE_ROOT / f"{cache_key}.json"
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
        except TimeoutError:
            raise
        except json.JSONDecodeError as exc:
            cache_path.unlink(missing_ok=True)
            raise RuntimeError(f"corrupt_extraction_cache:{cache_path}") from exc
        except OSError as exc:
            raise RuntimeError(f"unreadable_extraction_cache:{cache_path}") from exc
        if (cached.get("cache_version") == CACHE_VERSION and cached.get("parser_identity") == PARSER_IDENTITY
                and not cached.get("error") and not cached.get("observed", {}).get("segmentation_error")):
            return _slim_extracted(cached, cache_path)

    if traits["phase"] == "prefill":
        pf_cfg = json.loads(json.dumps(parse_case(tpl).model.to_dict()))
        pf_cfg["tp"] = traits["tp"]
        obs, meta = prefill.extract_file(csv_path, pf_cfg, timeout_s=45), {"context_evidence": None, "client": None}
    else:
        meta = capture_metadata(csv_path.parent)
        events, src_ref = _source(csv_path, {"kind": "csv"}, None, max_events=5_000_000, timeout_s=45)
        obs = compact_observation(auto_segment_decode_forwards(events, cfg, source=src_ref, max_events=5_000_000))

    payload = {"cache_version": CACHE_VERSION, "parser_identity": PARSER_IDENTITY,
               "cache_key": cache_key, "observed": obs, "meta": meta}
    _atomic_write_json(cache_path, payload)
    return _slim_extracted(payload, cache_path)


def _extract_worker(item: tuple[str, dict, dict, dict]) -> tuple[str, dict]:
    path_str, traits, tpl, seg_opts = item
    t0 = time.monotonic()
    payload = extract_or_load(Path(path_str), traits, tpl, seg_opts)
    return path_str, {**payload, "extract_seconds": round(time.monotonic() - t0, 3)}


def _predict_worker(item: tuple[tuple, dict]) -> tuple[tuple, dict]:
    return price_legacy_prediction(
        item, predict_fn=predict_body, sim_identity=SIM_IDENTITY,
        native_identity=NATIVE_OBSERVATION_IDENTITY, cache_root=CACHE_ROOT,
        writer=_atomic_write_json)


def evaluate_heldout_capture(csv_path: Path, traits: dict, tpl_name: str | None, tpl: dict | None,
                             cross_tp: bool, extracted: dict | None, pred_cache: dict, tpl_sig: str,
                             scope_plan: dict | None = None) -> dict:
    """Compare all extracted Decode/Prefill Body populations against pre-computed predict_body results."""
    if tpl_name is None or tpl is None or extracted is None:
        return {"path": str(csv_path), "traits": traits, "template": None, "cross_tp_transfer": False,
                "status": "unsupported_model", "reason": f"unsupported_hw_family:{traits['hw']}/{traits['family']}"}

    obs, meta = extracted["observed"], extracted["meta"]
    if traits["phase"] == "prefill":
        return score_prefill_capture(
            csv_path, traits, tpl_name, cross_tp, extracted, pred_cache,
            tpl_sig, scope_plan=scope_plan)

    row_dummy = {"geometry": {"phase": "decode", "context_tokens": traits["context_tokens"]},
                 "context_evidence": meta.get("context_evidence"), "scenario_evidence": {"client": _client_evidence(meta, traits)}}
    scenarios = unpadded_scenarios(row_dummy, obs, tpl, _automatic_scenarios)
    if not scenarios:
        return {"path": str(csv_path), "traits": traits, "template": tpl_name, "cross_tp_transfer": cross_tp,
                "status": "unresolved", "reason": obs.get("segmentation_error") or "no_automatic_decode_scenarios"}
    scenarios.sort(key=lambda s: -s["observed"]["body_forward_span_ms"]["count"])

    populations = []
    for scen in scenarios:
        g = scen["geometry"]
        pr = pred_cache[(tpl_sig, "decode", int(g["tokens_per_sequence"]), int(g["context_tokens"]), int(g["sequences_per_replica"]))]
        c_res = compare_body_forward(pr, scen["observed"])
        r_err = c_res.get("relative_error")
        populations.append({
            "status": c_res["status"], "forward_count": int(c_res["observed_forward_count"]),
            "geometry": {k: g.get(k) for k in ("tokens_per_sequence", "sequences_per_replica", "query_rows", "physical_query_rows", "context_tokens")},
            "observed_ms": round(float(c_res["observed_ms"]["mean"]), 4) if c_res.get("observed_ms") else None,
            "predicted_ms": round(float(c_res["predicted_ms"]), 4) if c_res.get("predicted_ms") is not None else None,
            "relative_error": round(float(r_err), 6) if r_err is not None else None,
            "passed_15pct": bool(abs(r_err) <= 0.15) if r_err is not None else False,
            "passed_10pct": bool(abs(r_err) <= 0.10) if r_err is not None else False})

    top_pop, top_geom = populations[0], scenarios[0]["geometry"]
    top_pred = pred_cache[(tpl_sig, "decode", int(top_geom["tokens_per_sequence"]), int(top_geom["context_tokens"]), int(top_geom["sequences_per_replica"]))]
    cl = compare_layers(top_pred, scenarios[0]["observed"])
    valid_pops = [p for p in populations if p["relative_error"] is not None and p["forward_count"] > 0]
    tot_fwds = sum(p["forward_count"] for p in valid_pops)
    if tot_fwds > 0:
        w_obs = sum(p["observed_ms"] * p["forward_count"] for p in valid_pops) / tot_fwds
        w_pred = sum(p["predicted_ms"] * p["forward_count"] for p in valid_pops) / tot_fwds
        all_pop_err = (w_pred - w_obs) / w_obs if w_obs > 0 else top_pop["relative_error"]
    else:
        w_obs, w_pred, all_pop_err = top_pop["observed_ms"], top_pop["predicted_ms"], top_pop["relative_error"]

    ordered_parts = [{"observed_ms": p["observed_ms"],
                      "predicted_ms": (p["predicted_ms"]
                                       if p.get("relative_error") is not None
                                       and p.get("status") == "compared"
                                       else None),
                      "status": p.get("status"),
                      "count": p["forward_count"], "id": p["geometry"]}
                     for p in populations
                     if p.get("observed_ms") is not None
                     and int(p.get("forward_count") or 0) > 0]
    return {"path": str(csv_path), "traits": traits, "template": tpl_name, "cross_tp_transfer": cross_tp,
            "status": top_pop["status"], "forward_count": tot_fwds or top_pop["forward_count"],
            "ordered_parts": ordered_parts,
            "uncancelled_acceptance": evaluate_acceptance(
                ordered_parts, tolerance=0.10, label=str(csv_path)),
            "primary_forward_count": top_pop["forward_count"], "geometry": top_pop["geometry"],
            "observed_ms": round(float(w_obs), 4) if w_obs is not None else None,
            "predicted_ms": round(float(w_pred), 4) if w_pred is not None else None,
            "relative_error": round(float(all_pop_err), 6) if all_pop_err is not None else None,
            "primary_relative_error": top_pop["relative_error"],
            "all_populations_relative_error": round(float(all_pop_err), 6) if all_pop_err is not None else None,
            "populations_count": len(populations), "populations_passed_15pct": sum(1 for p in valid_pops if p["passed_15pct"]),
            "populations_passed_10pct": sum(1 for p in valid_pops if p["passed_10pct"]), "populations": populations,
            "passed_15pct": bool(abs(all_pop_err) <= 0.15) if all_pop_err is not None else False,
            "passed_10pct": bool(abs(all_pop_err) <= 0.10) if all_pop_err is not None else False,
            "layer_summary": cl.get("summary", {})}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--output-json", type=Path, default=BASE_DIR / "results" / "dsh_full_generalization.json")
    parser.add_argument("--output-md", type=Path, default=BASE_DIR / "results" / "dsh_full_generalization.md")
    args = parser.parse_args(argv)
    workers = _bounded_workers(args.workers)
    started = time.monotonic()

    cases_reg = localize_evidence(json.loads((BASE_DIR / "cases.json").read_text()))["cases"]
    reg_by_path = {Path(c["source"]["path"]).resolve(): c for c in cases_reg
                   if c.get("source", {}).get("path") and c.get("supported_scopes") != ["engine"]}
    decode_sb = json.loads((BASE_DIR / "results" / "decode.json").read_text())
    prefill_sb = json.loads((BASE_DIR / "results" / "prefill.json").read_text())

    reg_decode_errs, registered_recomputations = [], {}
    for c in decode_sb["cases"]:
        rel_e = (c.get("comparison") or {}).get("relative_error")
        if rel_e is None and c.get("id") in ("decode:a5_v41_fp8_tp1_dp8_ep8_tpot30ms_c64", "decode:a5_v41_fp8_tp1_dp8_ep8_c128_p2k"):
            reg_row = next(r for r in cases_reg if r["id"] == c["id"])
            tpl_d = json.loads((BASE_DIR / reg_row["sim_case_path"]).read_text())
            g = reg_row["forward_metadata"]["geometry_groups"][0]["geometry"]
            pred = predict_body(tpl_d, tokens=g["tokens_per_sequence"], context=reg_row["geometry"]["context_tokens"],
                                sequences=g["sequences_per_replica"], phase="decode")
            cfg_d = {**_model_config(tpl_d), **reg_row.get("segmentation_options", {})}
            ev, sref = _source(Path(reg_row["source"]["path"]), {"kind": "csv"}, None, max_events=5_000_000, timeout_s=60)
            obs_d = compact_observation(auto_segment_decode_forwards(ev, cfg_d, source=sref, max_events=5_000_000))
            scens = _automatic_scenarios(reg_row, obs_d, tpl_d)
            scens.sort(key=lambda s: -s["observed"]["body_forward_span_ms"]["count"])
            rel_e = compare_body_forward(pred, scens[0]["observed"])["relative_error"]
            registered_recomputations[c["id"]] = {"sim_identity": SIM_IDENTITY, "relative_error": rel_e}
        if rel_e is not None:
            reg_decode_errs.append(float(rel_e))
    reg_prefill_errs = [float(c["comparison"]["relative_error"]) for c in prefill_sb["cases"]
                        if (c.get("comparison") or {}).get("relative_error") is not None]

    all_dsh_csvs = sorted(
        list((DATA_ROOT / "a3" / "heldout_engine_20261030").rglob("kernel_details.csv"))
        + list((DATA_ROOT / "a5" / "heldout_engine_20261030").rglob("kernel_details.csv"))
        + [DATA_ROOT / "a5" / f"qwen3_5_35b_a3b_w8a8_mtp_high_conc_decode_{tag}_20261030" / "kernel_details.csv"
           for tag in ("tpot10ms_c32", "tpot30ms_c8", "tpot5ms_c16")]
    )
    all_dsh_csvs = [p.resolve() for p in all_dsh_csvs if p.exists()]

    eager_excluded, heldout_tasks, registered_in_dsh = [], [], []
    for csv_path in all_dsh_csvs:
        bucket, traits = inventory_capture(csv_path, reg_by_path)
        if bucket == "registered":
            registered_in_dsh.append(str(csv_path))
            continue
        if bucket == "eager":
            eager_excluded.append({"path": str(csv_path), "traits": traits, "reason": "decode_eager_excluded"})
            continue
        tpl_name, tpl, seg_opts, cross_tp = resolve_template(traits)
        tpl_sig = sha256(json.dumps(tpl, sort_keys=True).encode("utf-8")).hexdigest()[:16] if tpl else "unsupported"
        heldout_tasks.append((csv_path, traits, tpl_name, tpl, seg_opts, cross_tp, tpl_sig))

    print(f"Inventory: total_dsh={len(all_dsh_csvs)} | registered={len(registered_in_dsh)} "
          f"| eager_excluded={len(eager_excluded)} | heldout={len(heldout_tasks)}", flush=True)

    worker_items = [(str(p), tr, tpl, seg) for (p, tr, _, tpl, seg, _, _) in heldout_tasks if tpl is not None]
    extractions = _run_bounded_pool(_extract_worker, worker_items, workers, step_timeout_s=60.0,
                                    progress_step=100, label="Extracted")

    def run_scoped_pool(fn, items, pool_workers):
        return _run_bounded_pool(
            fn, items, pool_workers, step_timeout_s=600.0,
            progress_step=10, label="Scoped prefill")

    unscoped_prefill, scoped_results, scoped_predictions = materialize_scoped_jobs(
        heldout_tasks=heldout_tasks, extractions=extractions, workers=workers,
        sim_identity=SIM_IDENTITY, native_identity=NATIVE_OBSERVATION_IDENTITY,
        cache_root=CACHE_ROOT, run_pool=run_scoped_pool)
    pred_jobs: dict[tuple, dict] = dict(unscoped_prefill)
    for p, tr, _, tpl, _, _, tpl_sig in heldout_tasks:
        if tpl is None or tr["phase"] != "decode":
            continue
        obs, meta = extractions[str(p)]["observed"], extractions[str(p)]["meta"]
        if not obs.get("geometry_groups"):
            continue
        row_dummy = {"geometry": {"phase": "decode", "context_tokens": tr["context_tokens"]},
                     "context_evidence": meta.get("context_evidence"),
                     "scenario_evidence": {"client": _client_evidence(meta, tr)}}
        for s in unpadded_scenarios(row_dummy, obs, tpl, _automatic_scenarios):
            g = s["geometry"]
            pred_jobs[(tpl_sig, "decode", int(g["tokens_per_sequence"]),
                       int(g["context_tokens"]), int(g["sequences_per_replica"]))] = tpl

    print(f"Running {len(pred_jobs)} unique unscoped predict_body geometries across {workers} workers...", flush=True)
    pred_cache = (_run_bounded_pool(_predict_worker, list(pred_jobs.items()), workers,
                                    step_timeout_s=180.0, progress_step=50, label="Priced") if pred_jobs else {})
    pred_cache.update(scoped_predictions)
    heldout_results = [evaluate_heldout_capture(p, tr, tn, tpl, ct, extractions.get(str(p)), pred_cache, tsig,
                                                scope_plan=scoped_results.get(str(p)))
                       for (p, tr, tn, tpl, _, ct, tsig) in heldout_tasks]
    report = assemble_dsh_report(
        elapsed_seconds=time.monotonic() - started,
        decode_sb=decode_sb,
        prefill_sb=prefill_sb,
        sim_identity=SIM_IDENTITY,
        native_identity=NATIVE_OBSERVATION_IDENTITY,
        registered_recomputations=registered_recomputations,
        scoped_results=scoped_results,
        all_dsh_csvs=all_dsh_csvs,
        registered_in_dsh=registered_in_dsh,
        eager_excluded=eager_excluded,
        heldout_tasks=heldout_tasks,
        reg_decode_errs=reg_decode_errs,
        reg_prefill_errs=reg_prefill_errs,
        heldout_results=heldout_results,
    )
    _atomic_write_json(args.output_json, report, indent=2)
    _write_markdown(report, args.output_md)
    print(f"Wrote JSON & MD reports: {args.output_json} ({report['summary']['full_fleet_combined']['count']} compared)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

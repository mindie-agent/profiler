"""HCCL joint-subgraph runtime, dataflow execution and observation emission.

[Role]
  Own ``TorchJointRuntime`` (HCCL axis/subgroup construction and ``NPUGraph``
  capture/replay), the ``OperatorExecutor`` dataflow scope, and the S0/S1
  topological cut helpers for ``bench subgraph``.

[Invariants]
  * Axis and declared subgroup sets are created in deterministic sorted order
    with contiguous rank chunks; every rank calls ``new_group`` for every chunk
    and a failure destroys the process group before re-raising.
  * Excluded S1 nodes that depend on a timed node follow it into ``post``;
    excluded nodes with no timed dependency stay in ``pre``.
  * Boundary nodes pass upstream tensors through verbatim. Cached builders
    can read the current producer output at launch.

[Timeouts & Locks]
  Process-group initialization uses ``timeout_s``; no host locks.

[Side-Effect Policy]
  Creates/destroys one HCCL process group when ``world_size > 1`` and appends
  JSONL rows to the caller-supplied ``ObservationJournal``.
"""

from __future__ import annotations

import gc
import importlib
import sys
import traceback
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..events import ProfilerUsageError
from .env_fingerprint import infer_soc_arch
from .observations import DEFAULT_OBSERVATION_BOUNDARY, _emit_case_observations, timing_rows
from .operators import (
    COLLECTIVE_OPS, ELEMENT_BYTES, build_operator_enqueue, device_of,
    supports_cold_ring, torch_dtype,
)
from .operators_common import shape_evidence_problem, shape_of
from .profiles import profile_section
from .timing import estimate_working_set_bytes, make_l2_flush_op

_CFG = profile_section("subgraph")
EXECUTION_MODES = ("eager", "aclgraph")
DEFAULT_EXECUTION_MODES = tuple(str(m) for m in (_CFG.get("default_execution_modes") or EXECUTION_MODES))
DECODE_GRAPH_POLICY = str(_CFG.get("decode_graph_policy") or "FULL_DECODE_ONLY")
BOUNDARY_BYTES = int(_CFG["boundary_bytes"])
_PG_TIMEOUT_S = float(_CFG["process_group_timeout_s"])
_ALLCLOSE_TOL = float(_CFG["allclose_tol"])
_REASON_LIMIT = int(_CFG["max_reason_chars"])
_GRAPH_CAPTURE_MAX_ATTEMPTS = int(_CFG["graph_capture_max_attempts"])
_GRAPH_GC_INTERVAL = int(_CFG["graph_gc_interval"])
FLOAT32_NAME = "float32"
INTRA_NODE_HCCS_ROUTE = "intra_node_hccs"
INTRA_NODE_HCCS_GROUP_SIZE = 2 * 2
CANONICAL_ROUTE_GROUP_SIZES = {"intra_package_die": 2, "intra_package_sio": 2}
_GRAPH_BOUNDARY_BUILDER = "graph_boundary"

def _rank_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    return int(value) if int(value) > 1 else None

def _rank_sequence(value: Any) -> tuple[int, ...]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return ()
    ranks = {int(item) for item in value if isinstance(item, int) and not isinstance(item, bool)}
    return tuple(sorted(ranks))

def _axis_group_sizes(parallel: Mapping[str, Any] | None) -> dict[str, int]:
    declared_all = dict(parallel or {})
    sizes: dict[str, int] = {}
    for axis in sorted(("tp", "ep", "sp", "mc2")):
        declared = declared_all.get(axis)
        if isinstance(declared, bool):
            if not declared:
                continue
            size = max(int(declared_all.get("tp") or 1), int(declared_all.get("ep") or 1))
        else:
            size = int(declared or 1)
        if size > 1:
            sizes[axis] = size
    return sizes

def _route_group_size(route: str, world_size: int) -> int | None:
    if route == INTRA_NODE_HCCS_ROUTE:
        return min(int(world_size), INTRA_NODE_HCCS_GROUP_SIZE)
    return CANONICAL_ROUTE_GROUP_SIZES.get(route)

def _case_group_sizes(cases: Sequence[Mapping[str, Any]], world_size: int) -> set[tuple[str, int]]:
    sizes: set[tuple[str, int]] = set()
    for case in cases:
        if not isinstance(case, Mapping):
            continue
        if isinstance(case.get("parallel"), Mapping):
            sizes.update(_axis_group_sizes(case["parallel"]).items())
        for node in case.get("nodes") or ():
            if not isinstance(node, Mapping):
                continue
            name = node.get("group") or node.get("route")
            if not name or _rank_sequence(node.get("group_ranks")) or _rank_sequence(node.get("participants")):
                continue
            participants = node.get("participants")
            size = (_rank_count(node.get("group_size"))
                    or (_rank_count(len(participants)) if isinstance(participants, (list, tuple, set, frozenset)) else _rank_count(participants))
                    or _route_group_size(str(node.get("route") or ""), world_size))
            if size is not None and 1 < size <= world_size:
                sizes.add((str(name), int(size)))
    return sizes

def _explicit_case_group_name(case: Mapping[str, Any]) -> str:
    return str(case.get("group") or case.get("case_id") or "group")


def _explicit_node_group_name(node: Mapping[str, Any]) -> str:
    return str(node.get("group") or node.get("route") or node.get("node_id") or "group")


def _explicit_group_specs(cases: Sequence[Mapping[str, Any]]) -> list[tuple[str, tuple[int, ...], bool]]:
    specs: set[tuple[str, tuple[int, ...], bool]] = set()
    for case in cases:
        if not isinstance(case, Mapping):
            continue
        case_ranks = _rank_sequence(case.get("group_ranks")) or _rank_sequence(case.get("participants"))
        if case_ranks:
            specs.add((_explicit_case_group_name(case), case_ranks, False))
        for node in case.get("nodes") or ():
            if not isinstance(node, Mapping):
                continue
            ranks = _rank_sequence(node.get("group_ranks")) or _rank_sequence(node.get("participants"))
            if ranks:
                specs.add((_explicit_node_group_name(node), ranks, not bool(case_ranks)))
    return sorted(specs)

def _cosets_for_ranks(ranks: tuple[int, ...], world_size: int, *, spmd: bool) -> list[list[int]]:
    count = len(ranks)
    if count < 2 or any(rank < 0 or rank >= world_size for rank in ranks):
        return []
    stride = ranks[1] - ranks[0]
    span = count * stride
    if (spmd and ranks[0] == 0 and stride > 0 and span <= world_size and world_size % span == 0
            and all(ranks[idx] == idx * stride for idx in range(count))):
        return [[base + lane + idx * stride for idx in range(count)]
                for base in range(0, world_size, span) for lane in range(stride)]
    return [list(ranks)]

def _partition_chunks(world_size: int, group_size: int) -> list[list[int]]:
    return [list(range(start, min(start + group_size, world_size))) for start in range(0, world_size, group_size)]

def _is_oom_error(exc: BaseException) -> bool:
    return isinstance(exc, MemoryError) or "out of memory" in str(exc).lower()


def _empty_device_cache(
    torch: Any, torch_npu: Any = None, *, reclaim_virt_addr: bool = False
) -> None:
    holders = (getattr(torch, "npu", None) if torch is not None else None, torch_npu)
    emptied = False
    for holder in holders:
        if holder is None:
            continue
        cleaner = getattr(holder, "empty_cache", None)
        if not emptied and callable(cleaner):
            try:
                cleaner()
                emptied = True
            except TimeoutError:
                raise
            except Exception:
                pass
        if reclaim_virt_addr:
            virt_cleaner = getattr(holder, "empty_virt_addr_cache", None)
            if callable(virt_cleaner):
                try:
                    virt_cleaner()
                    reclaim_virt_addr = False
                except TimeoutError:
                    raise
                except Exception:
                    pass


def _enter_graph_ctx(graph_ctx: Any, graph: Any, pool: Any) -> Any:
    if pool is not None:
        try:
            return graph_ctx(graph, pool=pool)
        except TypeError:
            return graph_ctx(graph)
    return graph_ctx(graph)


class TorchJointRuntime:
    """HCCL group construction plus ACLGraph capture/replay adapter."""

    def __init__(self, torch: Any, *, rank: int = 0, world_size: int = 1,
                 parallel: Mapping[str, Any] | None = None, cases: Sequence[Mapping[str, Any]] = (),
                 timeout_s: float = _PG_TIMEOUT_S) -> None:
        self.torch, self.rank, self.world_size = torch, int(rank), int(world_size)
        self.parallel, self.cases, self.timeout_s = dict(parallel or {}), tuple(cases), float(timeout_s)
        self.groups: dict[str, Any] = {}
        self.initialized, self.dist = False, None
        self._graph_pool: Any = None
        self._graph_captures = 0

    def _create_groups(self) -> None:
        pairs = set(_axis_group_sizes(self.parallel).items()) | _case_group_sizes(self.cases, self.world_size)
        for name, size in sorted(pairs):
            if not 1 < size <= self.world_size:
                continue
            for chunk in _partition_chunks(self.world_size, size):
                if len(chunk) < 2:
                    continue
                group = self.dist.new_group(chunk)
                if self.rank in chunk:
                    self.groups[f"{name}:{size}"] = group
                    self.groups.setdefault(name, group)
        explicit_cache: dict[tuple[int, ...], Any] = {}
        for name, ranks, spmd in _explicit_group_specs(self.cases):
            template_sig = ",".join(str(r) for r in ranks)
            for coset in _cosets_for_ranks(ranks, self.world_size, spmd=spmd):
                key = tuple(coset)
                if key not in explicit_cache:
                    explicit_cache[key] = self.dist.new_group(coset)
                group = explicit_cache[key]
                if self.rank in coset:
                    coset_sig = ",".join(str(r) for r in coset)
                    self.groups[f"{name}@{template_sig}"] = group
                    self.groups[f"{name}@{coset_sig}"] = group
                    self.groups.setdefault(f"{name}:{len(coset)}", group)
                    self.groups.setdefault(name, group)

    def init_process_group(self) -> dict[str, Any]:
        """Initialize HCCL once and create every declared subgroup in order."""
        self.dist = importlib.import_module("torch.distributed")
        if self.world_size > 1:
            from datetime import timedelta

            self.dist.init_process_group(
                "hccl", rank=self.rank, world_size=self.world_size,
                timeout=timedelta(seconds=self.timeout_s),
            )
            self.initialized = True
        try:
            if self.world_size > 1:
                self._create_groups()
        except BaseException:
            self.close()
            raise
        return {
            "world_size": self.world_size, "rank": self.rank,
            "groups": sorted(self.groups), "initialized": self.initialized,
        }

    def close(self) -> None:
        if self.initialized and self.dist is not None:
            self.dist.destroy_process_group()
            self.initialized = False
        self.groups.clear()
        self._graph_pool = None

    def synchronize(self) -> None:
        sync = getattr(self.torch.npu, "synchronize", None)
        if callable(sync):
            sync()

    @property
    def graph_available(self) -> bool:
        npu = getattr(self.torch, "npu", None)
        return callable(getattr(npu, "NPUGraph", None)) and callable(getattr(npu, "graph", None))

    def _ensure_graph_pool(self) -> Any:
        if self._graph_pool is not None:
            return self._graph_pool
        npu = getattr(self.torch, "npu", None)
        pool_factory = getattr(npu, "graph_pool_handle", None)
        if callable(pool_factory):
            try:
                self._graph_pool = pool_factory()
            except TimeoutError:
                raise
            except Exception:
                self._graph_pool = None
        return self._graph_pool

    def release_graph(
        self, captured_or_graph: Any, *, reclaim_virt_addr: bool = False, full_gc: bool = True
    ) -> None:
        """Synchronize, drop outputs, reset ``NPUGraph``, collect cycles, and flush cache."""
        graph_obj = (
            captured_or_graph[0]
            if isinstance(captured_or_graph, tuple) and captured_or_graph
            else captured_or_graph
        )
        captured_or_graph = None
        try:
            try:
                self.synchronize()
            except TimeoutError:
                raise
            except Exception:
                pass
        finally:
            gc.collect() if full_gc else gc.collect(0)
            reset_graph = getattr(graph_obj, "reset", None) if graph_obj is not None else None
            if callable(reset_graph):
                try:
                    reset_graph()
                except TimeoutError:
                    raise
                except Exception:
                    pass
            graph_obj = None
            _empty_device_cache(self.torch, reclaim_virt_addr=reclaim_virt_addr)

    def capture(
        self,
        call: Callable[[], Any],
        case_id: str,
        *,
        on_before_retry: Callable[[], Any] | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        npu = getattr(self.torch, "npu", None)
        factory = getattr(npu, "NPUGraph", None)
        if not callable(factory):
            return None, {"status": "unsupported_binding", "reason": "torch.npu.NPUGraph unavailable"}
        graph_ctx = getattr(npu, "graph", None)
        if not callable(graph_ctx):
            return None, {"status": "unsupported_binding", "reason": "torch.npu.graph unavailable"}
        attempts = max(1, _GRAPH_CAPTURE_MAX_ATTEMPTS)
        last_reason = "capture_failed"
        for attempt in range(attempts):
            graph = factory()
            pool = self._ensure_graph_pool()
            captured_ok = False
            should_retry = False
            outputs: Any = None
            try:
                with _enter_graph_ctx(graph_ctx, graph, pool):
                    outputs = call()
                captured_ok = True
            except TimeoutError:
                raise
            except Exception as exc:
                is_oom = _is_oom_error(exc)
                last_reason = str(exc)[:_REASON_LIMIT]
                # Break traceback frame references to tensors allocated inside the
                # failed capture before graph.reset() calls releasePool().
                if exc.__traceback__ is not None:
                    traceback.clear_frames(exc.__traceback__)
                    exc.__traceback__ = None
                del exc
                should_retry = attempt + 1 < attempts and is_oom
            finally:
                if not captured_ok:
                    # Drop local `outputs` before clearing executor refs and
                    # resetting the graph, so tensors returned by `call()` prior
                    # to an `__exit__` (capture_end) error never stay live.
                    outputs = None
                    # Clear the cached graph pool FIRST (even before cleanup that may
                    # itself raise, e.g. TimeoutError, or on KeyboardInterrupt/SystemExit)
                    # so a wedged mempool is never reused by subsequent aclgraph captures.
                    self._graph_pool = None
                    exc_tb = sys.exc_info()[2]
                    if exc_tb is not None and exc_tb.tb_next is not None:
                        traceback.clear_frames(exc_tb.tb_next)
                    exc_tb = None
                    try:
                        if callable(on_before_retry):
                            on_before_retry()
                    finally:
                        self.release_graph(graph, reclaim_virt_addr=True, full_gc=True)
                        del graph
            if captured_ok:
                self._graph_captures += 1
                return (graph, outputs), {"status": "captured", "case_id": case_id, "mode": "aclgraph"}
            if should_retry:
                gc.collect()
                _empty_device_cache(self.torch, reclaim_virt_addr=True)
                continue
            return None, {"status": "capture_failed", "case_id": case_id,
                          "mode": "aclgraph", "reason": last_reason}
        return None, {"status": "capture_failed", "case_id": case_id,
                      "mode": "aclgraph", "reason": last_reason}

    def replay(self, captured: Any) -> Any:
        if not isinstance(captured, tuple) or len(captured) != 2:
            return None
        graph, outputs = captured
        replay = getattr(graph, "replay", None)
        if callable(replay):
            replay()
        return outputs

class InvalidSubgraphSelection(ValueError):
    """The plan does not identify a valid set of timed nodes."""


def topological_order(case: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Kahn order over stream/wait/data edges; cycles are a hard error."""
    nodes = list(case.get("nodes") or ())
    by_id = {str(node.get("node_id")): node for node in nodes}
    if len(by_id) != len(nodes):
        raise InvalidSubgraphSelection("bench_subgraph_duplicate_node_id")
    indegree = {node_id: 0 for node_id in by_id}
    outgoing: dict[str, list[str]] = {node_id: [] for node_id in by_id}
    for edge in case.get("edges") or ():
        source, target = str(edge["from"]), str(edge["to"])
        if source not in by_id or target not in by_id:
            raise ProfilerUsageError("bench_subgraph_edge_unknown_node")
        outgoing[source].append(target)
        indegree[target] += 1
    ready = [node_id for node_id in by_id if indegree[node_id] == 0]
    ordered: list[dict[str, Any]] = []
    while ready:
        node_id = ready.pop(0)
        ordered.append(by_id[node_id])
        for target in outgoing[node_id]:
            indegree[target] -= 1
            if indegree[target] == 0:
                ready.append(target)
    if len(ordered) != len(by_id):
        raise ProfilerUsageError("bench_subgraph_cycle_detected")
    return ordered

def is_collective(node: Mapping[str, Any]) -> bool:
    return str(node.get("kind")) == "collective" or str(node.get("op")) in COLLECTIVE_OPS

def _adjacency(case: Mapping[str, Any]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    descendants: dict[str, set[str]] = {
        str(node.get("node_id")): set() for node in case.get("nodes") or ()
    }
    ancestors: dict[str, set[str]] = {node_id: set() for node_id in descendants}
    for edge in case.get("edges") or ():
        source, target = str(edge["from"]), str(edge["to"])
        descendants[source].add(target)
        ancestors[target].add(source)
    return descendants, ancestors

def _included(case: Mapping[str, Any], ordered: Sequence[Mapping[str, Any]]) -> set[str] | None:
    boundary = case.get("timed_boundary") or {}
    if "include" not in boundary:
        return None
    selectors = boundary["include"]
    if not isinstance(selectors, (list, tuple, set, frozenset)) or not selectors:
        raise InvalidSubgraphSelection("bench_subgraph_timed_window_empty")
    included = {str(item) for item in selectors}
    unknown = included - {str(node.get("node_id")) for node in ordered}
    if unknown:
        raise InvalidSubgraphSelection(f"bench_subgraph_include_unknown: {', '.join(sorted(unknown))}")
    return included

def plan_timed_cut(
    case: Mapping[str, Any], ordered: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Cut S0 collectives without hoisting any of them ahead of a producer."""
    included = _included(case, ordered)
    for node in ordered:
        if included is not None and str(node.get("node_id")) in included and is_collective(node):
            raise ProfilerUsageError(f"bench_collective_inside_timed_window: {node.get('node_id')}")
    timed = [dict(node) for node in ordered if not is_collective(node)
             and (included is None or str(node.get("node_id")) in included)]
    if not timed:
        raise ProfilerUsageError("bench_subgraph_timed_window_empty")
    pre, post = _split_around(case, ordered, timed, local=True)
    return {"pre": pre, "timed": timed, "post": post, "include": sorted(included or ())}

def split_timed(
    case: Mapping[str, Any], ordered: Sequence[Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    cut = plan_timed_cut(case, ordered)
    return cut["pre"], cut["timed"]

def _reachable(edges: Mapping[str, set[str]], roots: Iterable[str]) -> set[str]:
    seen, pending = set(), list(roots)
    while pending:
        for nxt in edges.get(pending.pop(), ()):
            if nxt not in seen:
                seen.add(nxt)
                pending.append(nxt)
    return seen

def _joint_split(
    case: Mapping[str, Any], ordered: Sequence[Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Split S1 nodes into ``pre`` / ``timed`` / ``post`` around the timed set."""
    include = _included(case, ordered)
    timed = [dict(node) for node in ordered if include is None or str(node.get("node_id")) in include]
    if not timed:
        raise InvalidSubgraphSelection("bench_subgraph_timed_window_empty")
    pre, post = _split_around(case, ordered, timed)
    return pre, timed, post

def _split_around(
    case: Mapping[str, Any], ordered: Sequence[Mapping[str, Any]],
    timed: Sequence[Mapping[str, Any]], *, local: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    timed_ids = {str(node.get("node_id")) for node in timed}
    adj_down, adj_up = _adjacency(case)
    descendants, ancestors = _reachable(adj_down, timed_ids), _reachable(adj_up, timed_ids)
    pre: list[dict[str, Any]] = []
    post: list[dict[str, Any]] = []
    for node in ordered:
        node_id = str(node.get("node_id"))
        if node_id in timed_ids:
            continue
        if local and node_id not in ancestors and node_id not in descendants and not is_collective(node):
            continue
        if node_id in descendants and node_id in ancestors:
            if local and is_collective(node):
                raise ProfilerUsageError(f"bench_collective_splits_local_chain: {node_id}")
            raise ProfilerUsageError(f"bench_subgraph_non_convex_cut:{node_id}")
        (post if node_id in descendants else pre).append(dict(node))
    return pre, post

def _data_upstream(case: Mapping[str, Any]) -> dict[str, list[str]]:
    upstream: dict[str, list[str]] = {}
    for edge in case.get("edges") or ():
        if str(edge.get("kind") or "data") == "data":
            upstream.setdefault(str(edge["to"]), []).append(str(edge["from"]))
    return upstream

def _detach(value: Any) -> Any:
    if isinstance(value, tuple):
        return tuple(_detach(item) for item in value)
    if isinstance(value, list):
        return [_detach(item) for item in value]
    if value is None or isinstance(value, (str, bytes, bool, int, float)):
        return value
    detach = getattr(value, "detach", None)
    detached = detach() if callable(detach) else value
    clone = getattr(detached, "clone", None)
    snapshot = clone() if callable(clone) else None
    if snapshot is None or snapshot is value or snapshot is detached:
        raise ProfilerUsageError("bench_subgraph_snapshot_unavailable")
    return snapshot

def _output_snapshot(executor: Any, nodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    outputs = getattr(executor, "outputs", None)
    if not isinstance(outputs, Mapping):
        return {}
    return {str(node.get("node_id")): _detach(outputs.get(str(node.get("node_id"))))
            for node in nodes}

def _same_shape_dtype(left: Any, right: Any) -> bool:
    for attr in ("shape", "dtype"):
        left_value, right_value = getattr(left, attr, None), getattr(right, attr, None)
        if left_value is None or right_value is None:
            continue
        try:
            if tuple(left_value) != tuple(right_value):
                return False
        except TypeError:
            if left_value != right_value:
                return False
    return True

def _same_outputs(left: Any, right: Any, torch: Any) -> bool | None:
    if left is None and right is None:
        return None
    if (left is None) != (right is None):
        return False
    if isinstance(left, (tuple, list)) or isinstance(right, (tuple, list)):
        if not (isinstance(left, (tuple, list)) and isinstance(right, (tuple, list))):
            return False
        if len(left) != len(right):
            return False
        results = [_same_outputs(a, b, torch) for a, b in zip(left, right)]
        if any(result is False for result in results):
            return False
        return True if any(result is True for result in results) else None
    if not _same_shape_dtype(left, right):
        return False
    allclose = getattr(torch, "allclose", None)
    try:
        if callable(allclose):
            return bool(allclose(left, right, rtol=_ALLCLOSE_TOL, atol=_ALLCLOSE_TOL))
        return bool(left == right)
    except TimeoutError:
        raise
    except Exception:
        return False

def _cold_ring_capable(node: Mapping[str, Any]) -> bool:
    if str(node.get("kind")) == "boundary" or str(node.get("builder")) == _GRAPH_BOUNDARY_BUILDER:
        return False
    return supports_cold_ring(node)

class OperatorExecutor:
    """Per-case operator closure scope with data-edge output passing."""

    def __init__(self, torch: Any, context: Mapping[str, Any]) -> None:
        self.torch = torch
        self.context = context
        self.built: dict[tuple[str, bool], Callable[[], Any]] = {}
        self.outputs: dict[str, Any] = {}
        self._live_inputs: dict[str, Any] = {"tensors": ()}
        if isinstance(self.context, dict):
            self.context["_live_inputs"] = self._live_inputs
            self.context["_hot_arena"] = {"sub_offset": 0}

    def begin_case(self, case: Mapping[str, Any]) -> None:
        self.reset()
        self.context["_actual_shape"] = {}
        ckey = case.get("canonical_key")
        strides = case.get("strides") or (ckey.get("strides") if isinstance(ckey, Mapping) else None)
        if isinstance(self.context, dict):
            ck_map = ckey if isinstance(ckey, Mapping) else {}
            raw_arch = next(
                (
                    arch for arch in (
                        str(case.get("soc_arch") or "").strip().upper(),
                        str(ck_map.get("soc_arch") or "").strip().upper(),
                    )
                    if arch and arch != "UNKNOWN"
                ),
                "",
            )
            if not raw_arch:
                for raw_sku in (case.get("sku"), ck_map.get("sku")):
                    inferred = infer_soc_arch(str(raw_sku or "").strip())
                    if inferred and inferred.upper() != "UNKNOWN":
                        raw_arch = inferred.upper()
                        break
            if raw_arch:
                self.context["soc_arch"] = raw_arch
        self.context["_case_meta"] = {
            "model_id": case.get("model_id"), "layer_idx": case.get("layer_idx", -1),
            "phase": case.get("phase"), "batch": case.get("batch"),
            "strides": strides if isinstance(strides, Mapping) else None,
            "work_flops": case.get("work_flops"),
            "work_bytes": case.get("work_bytes"),
        }

    def build(self, node: Mapping[str, Any], *, hot: bool = False) -> Callable[[], Any]:
        node_id = str(node.get("node_id") or "")
        key = (node_id, bool(hot))
        if key not in self.built:
            prev = self.context.get("_active_node_id")
            self.context["_active_node_id"] = node_id
            try:
                self.built[key] = build_operator_enqueue(self.torch, node, self.context, hot=hot)
            finally:
                self.context.pop("_active_node_id", None) if prev is None else self.context.__setitem__("_active_node_id", prev)
        return self.built[key]

    def launch(self, node: Mapping[str, Any], upstream: Sequence[Any] = (), *, hot: bool = False) -> Any:
        node_id = str(node.get("node_id"))
        inputs = list(upstream)
        if str(node.get("kind")) == "boundary" or str(node.get("builder")) == _GRAPH_BOUNDARY_BUILDER:
            self.outputs[node_id] = inputs[0] if inputs else None
            return self.outputs[node_id]
        self._live_inputs["tensors"] = tuple(inputs)
        try:
            output = self.build(node, hot=hot)()
        finally:
            self._live_inputs["tensors"] = ()
        self.outputs[node_id] = output
        return output

    def upstream(self, node_ids: Iterable[str]) -> list[Any]:
        return [self.outputs[node_id] for node_id in node_ids if node_id in self.outputs]

    def supply_boundary(self, node: Mapping[str, Any]) -> Any:
        name = str(node.get("dtype") or "bf16")
        dtype = (torch_dtype(self.torch, name)
                 or getattr(self.torch, "bfloat16", None)
                 or getattr(self.torch, FLOAT32_NAME, None))
        shape = node.get("shape") if isinstance(node.get("shape"), Mapping) else {}
        tokens, width = shape.get("tokens"), shape.get("width")
        m, n, k = shape.get("m"), shape.get("n"), shape.get("k")
        dims: tuple[int, ...] | None = None
        if _positive_dim(tokens) and _positive_dim(width):
            dims = (int(tokens), int(width))
        elif _positive_dim(m) and _positive_dim(k):
            dims = (int(m), int(k))
        elif _positive_dim(m) and _positive_dim(n):
            dims = (int(m), int(n))
        element = int(ELEMENT_BYTES.get(name, 2))
        if dims is None:
            nbytes = next((value for value in (
                node.get("nbytes"), node.get("bytes"), shape.get("bytes"), shape.get("nbytes"),
            ) if _positive_dim(value)), None)
            dims = (max(1, int(nbytes) // element) if nbytes else max(1, BOUNDARY_BYTES // element),)
        tensor = self.torch.zeros(*dims, dtype=dtype, device=device_of(self.context))
        self.outputs[str(node.get("node_id"))] = tensor
        return tensor

    def reset(self) -> None:
        self.built.clear()
        self.outputs.clear()
        ring = self.context.get("ring") if isinstance(self.context, dict) else None
        release_hot = getattr(ring, "release_hot", None)
        if callable(release_hot):
            release_hot()
        allocated = getattr(ring, "allocated_bytes", 0) if getattr(ring, "allocated", False) else 0
        if isinstance(self.context, dict):
            self.context["_byte_ledger"] = {"peak_bytes": int(allocated or 0)}
            self.context["_hot_arena"] = {"sub_offset": 0}
            self.context.pop("_cold_coverage", None)
            self.context.pop("_single_slot_l2_flush_required", None)
        self.context.pop("_case_meta", None)

def _positive_dim(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0

def _dist_ready(context: Mapping[str, Any] | None) -> bool:
    return bool(isinstance(context, Mapping) and context.get("dist") is not None
                and context.get("dist_initialized"))

def _upstream(executor: Any, node_id: str, upstream: Mapping[str, list[str]]) -> list[Any]:
    producers = upstream.get(node_id, ())
    outputs = getattr(executor, "outputs", None)
    if producers and isinstance(outputs, Mapping):
        if any(outputs.get(producer) is None for producer in producers):
            raise ProfilerUsageError(f"bench_subgraph_missing_upstream:{node_id}")
    getter = getattr(executor, "upstream", None)
    return getter(producers) if callable(getter) else []

def _launch(executor: Any, node: Mapping[str, Any], upstream: Sequence[Any], *, hot: bool = False) -> Any:
    if hot:
        return executor.launch(node, upstream, hot=True)
    return executor.launch(node, upstream) if upstream else executor.launch(node)

def _run_pre(executor: Any, pre: Sequence[Mapping[str, Any]], upstream: Mapping[str, list[str]]) -> list[str]:
    executed: list[str] = []
    for node in pre:
        node_id = str(node.get("node_id"))
        supply = getattr(executor, "supply_boundary", None)
        if is_collective(node) and not _dist_ready(getattr(executor, "context", None)) and callable(supply):
            supply(node)
        else:
            _launch(executor, node, _upstream(executor, node_id, upstream))
        executed.append(node_id)
    return executed

def _begin_case(executor: Any, case: Mapping[str, Any]) -> None:
    begin = getattr(executor, "begin_case", None)
    if callable(begin):
        begin(case)

def _normalized_modes(modes: Any) -> list[str]:
    if not modes:
        return list(DEFAULT_EXECUTION_MODES)
    values = [str(mode) for mode in modes]
    if any(mode not in EXECUTION_MODES for mode in values):
        raise ProfilerUsageError("bench_subgraph_execution_mode_invalid")
    return values

def resolve_case_execution_modes(case: Mapping[str, Any], plan_modes: Any = None) -> list[str]:
    """Enforce ``FULL_DECODE_ONLY``: prefill and fabric run eager; decode includes aclgraph."""
    if case.get("execution_modes"):
        return _normalized_modes(case["execution_modes"])
    modes = _normalized_modes(plan_modes)
    eager_only = str(case.get("phase") or "").strip().lower() == "prefill" or str(case.get("kind") or "") == "fabric"
    return ["eager"] if eager_only and "eager" in modes else modes

def _check_host_fallback(timing: Mapping[str, Any] | None, ctx: Mapping[str, Any]) -> None:
    if timing and not ctx.get("allow_cpu_smoke") and (
        timing.get("timer_source") == "perf_counter_host_fallback" or "host_fallback" in (timing.get("modes") or {})
    ):
        raise ProfilerUsageError("bench_host_fallback_forbidden")

def _case_participating_ranks(case: Mapping[str, Any]) -> tuple[int, ...]:
    direct = _rank_sequence(case.get("group_ranks")) or _rank_sequence(case.get("participants"))
    if direct:
        return direct
    key = case.get("canonical_key") if isinstance(case.get("canonical_key"), Mapping) else {}
    return _rank_sequence(key.get("ordered_rank_placement"))


def _case_group(case: Mapping[str, Any], runtime: Any, executor: Any) -> Any:
    ctx = getattr(executor, "context", None) or {}
    groups = ctx.get("groups") if isinstance(ctx.get("groups"), Mapping) else getattr(runtime, "groups", None)
    if not isinstance(groups, Mapping):
        return None
    ranks = _case_participating_ranks(case)
    name = str(case.get("group") or case.get("tier") or case.get("route") or "")
    explicit_case_name = _explicit_case_group_name(case)
    sig = ",".join(str(r) for r in ranks) if ranks and len(ranks) > 1 else ""
    if sig:
        for prefix in (name, explicit_case_name, "group"):
            if prefix and f"{prefix}@{sig}" in groups:
                return groups[f"{prefix}@{sig}"]
    for node in case.get("nodes") or ():
        if not isinstance(node, Mapping):
            continue
        node_ranks = _rank_sequence(node.get("group_ranks")) or _rank_sequence(node.get("participants"))
        node_sig = ",".join(str(r) for r in node_ranks) if len(node_ranks) > 1 else sig
        if node_sig:
            n_name = _explicit_node_group_name(node)
            if n_name and f"{n_name}@{node_sig}" in groups:
                return groups[f"{n_name}@{node_sig}"]
    return groups.get(name) if name else None


def _make_probe_reducer(runtime: Any, executor: Any, *, group: Any = None) -> Callable[[float], float] | None:
    ctx = getattr(executor, "context", None) or {}
    dist = getattr(runtime, "dist", None) if runtime is not None else None
    if dist is None and isinstance(ctx, Mapping):
        dist = ctx.get("dist")
    initialized = bool(
        (getattr(runtime, "initialized", False) if runtime is not None else False)
        or (isinstance(ctx, Mapping) and ctx.get("dist_initialized"))
    )
    red = getattr(getattr(dist, "ReduceOp", None), "MAX", None)
    if not (
        initialized
        and dist is not None
        and red is not None
        and callable(getattr(dist, "all_reduce", None))
        and callable(getattr(executor.torch, "tensor", None))
    ):
        return None
    def _reduce(val: float) -> float:
        buf = executor.torch.tensor([float(val)], dtype=getattr(executor.torch, FLOAT32_NAME, None), device=device_of(getattr(executor, "context", {})))
        if group is not None:
            dist.all_reduce(buf, op=red, group=group)
        else:
            dist.all_reduce(buf, op=red)
        item = getattr(buf, "item", None)
        return float(item()) if callable(item) else float(val)
    return _reduce

def _capture_and_time_graph(
    executor: Any, runtime: Any, protocol: Any, case: Mapping[str, Any],
    timed: Sequence[Mapping[str, Any]], launch_fn: Callable[[], list[Any]],
    run_kwargs: Mapping[str, Any], *, preserve_post_outputs: bool = False,
) -> tuple[Any, dict[str, Any], bool, bool]:
    reference = launch_fn()
    try:
        ref_outputs = [_detach(value) for value in reference]
        ref_snapshot = _output_snapshot(executor, timed) if all(value is None for value in ref_outputs) else {}
    except TimeoutError:
        raise
    except Exception as exc:
        return None, {"status": "snapshot_failed", "reason": str(exc)[:_REASON_LIMIT],
                      "policy": DECODE_GRAPH_POLICY}, False, False
    del reference
    runtime.synchronize()
    timed_ids = [str(node.get("node_id")) for node in timed]
    post_restore: dict[str, Any] = {}
    if preserve_post_outputs:
        for nid, value in zip(timed_ids, ref_outputs):
            if value is not None:
                post_restore[nid] = value
        for nid, value in ref_snapshot.items():
            if value is not None and nid not in post_restore:
                post_restore[nid] = value

    def _clear_timed_outputs() -> None:
        exec_outputs = getattr(executor, "outputs", None)
        if isinstance(exec_outputs, dict):
            for nid in timed_ids:
                exec_outputs.pop(nid, None)

    if isinstance(runtime, TorchJointRuntime):
        captured, receipt = runtime.capture(
            launch_fn, f"{case.get('case_id')}.aclgraph", on_before_retry=_clear_timed_outputs
        )
    else:
        captured, receipt = runtime.capture(launch_fn, f"{case.get('case_id')}.aclgraph")
    was_captured = captured is not None
    graph = None
    agree = False
    replay_outputs = None
    replay_fn: Callable[[], Any] | None = None
    cap_ref: Any = None
    try:
        if captured is not None:
            replay_outputs = runtime.replay(captured)
            runtime.synchronize()
        comparisons: list[bool | None] = []
        if isinstance(replay_outputs, (list, tuple)) and len(ref_outputs) == len(replay_outputs):
            comparisons = [_same_outputs(a, b, executor.torch) for a, b in zip(ref_outputs, replay_outputs)]
            if comparisons and all(item is None for item in comparisons):
                outputs = getattr(executor, "outputs", {})
                comparisons = [_same_outputs(value, outputs.get(nid), executor.torch) for nid, value in ref_snapshot.items()]
        agree = bool(any(item is True for item in comparisons) and not any(item is False for item in comparisons))
        ref_outputs.clear()
        ref_snapshot.clear()
        replay_outputs = None
        graph_kwargs = {**run_kwargs, "captured": True}
        if captured is not None:
            cap_ref = captured
            replay_fn = lambda: runtime.replay(cap_ref)
            graph = protocol.run(replay_fn, case_id=f"{case.get('case_id')}.aclgraph", **graph_kwargs)
    finally:
        # Teardown order for O(1) NPU graph pool release: sync device, drop ALL
        # strong refs to graph-pool outputs (including executor.outputs & closure),
        # break cycles via gc.collect(), THEN reset graph & flush device cache.
        ref_outputs.clear()
        ref_snapshot.clear()
        replay_outputs = None
        replay_fn = None
        cap_ref = None
        graph_obj = captured[0] if isinstance(captured, tuple) and captured else None
        captured = None
        sync = getattr(runtime, "synchronize", None)
        try:
            if callable(sync):
                try:
                    sync()
                except TimeoutError:
                    raise
                except Exception:
                    pass
        finally:
            _clear_timed_outputs()
            if preserve_post_outputs and post_restore:
                exec_outputs = getattr(executor, "outputs", None)
                if isinstance(exec_outputs, dict):
                    exec_outputs.update(post_restore)
            post_restore.clear()
            if graph_obj is not None:
                exc_tb = sys.exc_info()[2]
                if exc_tb is not None and exc_tb.tb_next is not None:
                    traceback.clear_frames(exc_tb.tb_next)
                captures_so_far = int(getattr(runtime, "_graph_captures", 0) or 0)
                need_full_gc = (
                    exc_tb is not None
                    or (captures_so_far > 0 and captures_so_far % _GRAPH_GC_INTERVAL == 0)
                )
                exc_tb = None
                gc.collect() if need_full_gc else gc.collect(0)
                reset_graph = getattr(graph_obj, "reset", None)
                if callable(reset_graph):
                    try:
                        reset_graph()
                    except TimeoutError:
                        raise
                    except Exception:
                        pass
                graph_obj = None
                ctx_map = getattr(executor, "context", None)
                torch_npu = ctx_map.get("torch_npu") if isinstance(ctx_map, Mapping) else None
                _empty_device_cache(getattr(executor, "torch", None), torch_npu, reclaim_virt_addr=True)
    ok = bool(was_captured and agree and (not isinstance(graph, Mapping) or graph.get("qualified", True)))
    return graph, {**dict(receipt), "policy": DECODE_GRAPH_POLICY}, agree, ok

def _with_node_shapes(
    executor: Any, timed: Sequence[Mapping[str, Any]], record: dict[str, Any],
) -> dict[str, Any]:
    context = getattr(executor, "context", None) or {}
    actual = context.get("_actual_shape") or {}
    recorded = actual.get("node_shapes") or {}
    shapes = {node_id: recorded[node_id] for node_id in record["timed_nodes"] if node_id in recorded}
    record["node_shapes"] = shapes
    primary = shapes.get(record["timed_nodes"][0])
    if primary is not None:
        record["actual_shape"] = primary
    for node in timed:
        node_id = str(node.get("node_id"))
        shape = shapes.get(node_id)
        reason = "missing" if shape is None else shape_evidence_problem(shape_of(node), shape)
        if reason is not None:
            record.update(status="unqualified", qualified=False, shape_qualified=False,
                          reason=f"bench_subgraph_actual_shape_{reason}:{node_id}")
            break
    return record

def execute_local_case(
    executor: OperatorExecutor, case: Mapping[str, Any], protocol: Any,
    *, runtime: Any = None, execution_modes: Any = None,
) -> dict[str, Any]:
    """Run one S0 case: prefill in eager, decode with optional FULL_DECODE_ONLY aclgraph."""
    _begin_case(executor, case)
    modes = resolve_case_execution_modes(case, execution_modes)
    ordered = topological_order(case)
    cut, upstream = plan_timed_cut(case, ordered), _data_upstream(case)
    executed_pre = _run_pre(executor, cut["pre"], upstream)
    synchronize = getattr(getattr(executor.torch, "npu", None), "synchronize", None)
    if callable(synchronize):
        synchronize()
    ctx = getattr(executor, "context", None) or {}
    ring = ctx.get("ring")
    ring_ready = bool(ring is not None and getattr(ring, "allocated", False) and any(_cold_ring_capable(n) for n in cut["timed"]))
    timed_nodes = [dict(n, cold_ring=True) if ring_ready and _cold_ring_capable(n) else n for n in cut["timed"]]
    base_kwargs: dict[str, Any] = {"kind": "operator", "nbytes": int(case.get("work_bytes") or 0)}
    if len(timed_nodes) > 1:
        base_kwargs["multi_op"] = True
    if ctx.get("blocker") is not None:
        base_kwargs.update({"blocker": ctx["blocker"], "blocker_receipt": ctx.get("blocker_receipt")})
    timing = None
    if "eager" in modes:
        eager_kw: dict[str, Any] = {"case_id": str(case.get("case_id")), **base_kwargs}
        local_flush_op = None
        if ring_ready:
            cap_bytes = int((ctx.get("budget") or {}).get("cap_bytes") or 0)
            ring_bytes = int(getattr(ring, "allocated_bytes", 0) or 0)
            ws_bytes = estimate_working_set_bytes(case)
            if (
                not ctx.get("explicit_l2_flush")
                and cap_bytes > 0
                and ws_bytes * 2 + ring_bytes > cap_bytes >= ws_bytes + ring_bytes
            ):
                ring_plan = ctx.get("ring_plan") or getattr(ring, "plan", None) or {}
                l2_bytes = int(ring_plan.get("l2_bytes") or ctx.get("l2_bytes") or 0)
                ordinal = int((ctx.get("device") or {}).get("ordinal") or 0)
                flush_cap = max(0, cap_bytes - ring_bytes - ws_bytes)
                if l2_bytes > 0 and flush_cap > 0:
                    local_flush_op = make_l2_flush_op(
                        executor.torch, l2_bytes, ordinal, cap_bytes=flush_cap
                    )
                    if callable(local_flush_op) and isinstance(ctx, dict):
                        ctx["explicit_l2_flush"] = True
            eager_kw["cold_ring"] = ring
            eager_kw["hot_enqueue"] = lambda: [
                _launch(
                    executor,
                    n,
                    _upstream(executor, str(n.get("node_id")), upstream),
                    hot=not bool(ctx.get("_single_slot_l2_flush_required")),
                )
                for n in timed_nodes
            ][-1]
        eager_step = lambda: [_launch(executor, n, _upstream(executor, str(n.get("node_id")), upstream)) for n in timed_nodes][-1]
        if callable(local_flush_op):
            try:
                timing = protocol.run(eager_step, pre_repeat=local_flush_op, **eager_kw)
            except TypeError:
                timing = protocol.run(eager_step, **eager_kw)
            local_flush_op = None
        else:
            timing = protocol.run(eager_step, **eager_kw)
        _check_host_fallback(timing, ctx)
    npu = getattr(executor.torch, "npu", None)
    graph_rt = None
    if runtime is not None and (not isinstance(runtime, TorchJointRuntime) or runtime.graph_available):
        graph_rt = runtime
    elif callable(getattr(npu, "NPUGraph", None)) and callable(getattr(npu, "graph", None)):
        cached_rt = ctx.get("_graph_runtime") if isinstance(ctx, dict) else None
        if isinstance(cached_rt, TorchJointRuntime) and cached_rt.torch is executor.torch:
            graph_rt = cached_rt
        else:
            graph_rt = TorchJointRuntime(executor.torch)
            if isinstance(ctx, dict):
                ctx["_graph_runtime"] = graph_rt
    aclgraph, capture_receipt, agree, graph_ran, graph_ok = None, {"status": "skipped", "mode": "eager", "policy": DECODE_GRAPH_POLICY}, None, False, True
    if "aclgraph" in modes and graph_rt is not None:
        graph_ran, use_hot = True, isinstance(executor, OperatorExecutor)
        launch_static = lambda: [_launch(executor, n, _upstream(executor, str(n.get("node_id")), upstream), hot=use_hot) for n in cut["timed"]]
        aclgraph, capture_receipt, agree, graph_ok = _capture_and_time_graph(
            executor, graph_rt, protocol, case, cut["timed"], launch_static, base_kwargs,
            preserve_post_outputs=bool(cut["post"]),
        )
        _check_host_fallback(aclgraph, ctx)
    elif "aclgraph" in modes and timing is None:
        graph_ran, graph_ok, capture_receipt = True, False, {"status": "unsupported_binding", "mode": "aclgraph", "policy": DECODE_GRAPH_POLICY}
    executed_post = _run_pre(executor, cut["post"], upstream)
    primary = timing if timing is not None else (aclgraph or {"minimum_ms": 0.0, "qualified": False})
    eager_q = bool(timing.get("qualified", False) and timing.get("timer_source") != "perf_counter_host_fallback") if timing is not None else True
    eager_status_ok = bool(timing.get("qualified", True)) if isinstance(timing, Mapping) else True
    status_ok = graph_ok if graph_ran else eager_status_ok
    if graph_ran and graph_ok and not eager_q:
        primary = aclgraph
    out: dict[str, Any] = {
        "case_id": str(case.get("case_id")), "status": "ok" if status_ok else "unqualified",
        "split": str(case.get("split") or "train"), "archetype": case.get("archetype"),
        "execution_modes": modes, "graph_policy": DECODE_GRAPH_POLICY, "eager_ran": timing is not None,
        "timed_nodes": [str(node.get("node_id")) for node in cut["timed"]],
        "cut_nodes": executed_pre + executed_post, "pre_nodes": executed_pre, "post_nodes": executed_post,
        "single_rank_boundary_tensors": any(is_collective(node) for node in cut["pre"]) and not _dist_ready(ctx),
        "timing": timing if timing is not None else primary, "capture": capture_receipt,
        "minimum_ms": primary["minimum_ms"], "startup_ms": 0.0,
        "validated": True, "qualified": bool((aclgraph or {}).get("qualified", False) and graph_ok) if graph_ran else eager_q,
    }
    if graph_ran:
        out.update({"aclgraph": aclgraph, "outputs_agree": agree})
    return _with_node_shapes(executor, cut["timed"], out)

def execute_joint_case(
    executor: OperatorExecutor, case: Mapping[str, Any], protocol: Any, runtime: Any,
    *, execution_modes: Any = None, blocker: Any = None,
    blocker_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one S1 case: prefill in eager, decode in eager + FULL_DECODE_ONLY aclgraph."""
    ctx = getattr(executor, "context", None) or {}
    modes = resolve_case_execution_modes(case, execution_modes)
    case_ranks = _case_participating_ranks(case)
    world_size = int(ctx.get("world_size") or getattr(runtime, "world_size", 1) or 1)
    rank = int(ctx.get("rank") if ctx.get("rank") is not None else getattr(runtime, "rank", 0))
    if case_ranks and world_size > 1 and rank not in case_ranks:
        return {
            "case_id": str(case.get("case_id")),
            "status": "skipped_non_participant",
            "split": str(case.get("split") or "train"),
            "execution_modes": modes,
            "graph_policy": DECODE_GRAPH_POLICY,
            "timed_nodes": [],
            "cut_nodes": [],
            "pre_nodes": [],
            "post_nodes": [],
            "qualified": True,
            "minimum_ms": 0.0,
            "startup_ms": 0.0,
        }
    _begin_case(executor, case)
    ordered = topological_order(case)
    pre, timed, post = _joint_split(case, ordered)
    upstream = _data_upstream(case)
    has_collective = any(is_collective(node) for node in timed)
    run_kwargs: dict[str, Any] = {
        "kind": "collective" if has_collective else "operator",
        "nbytes": int(case.get("work_bytes") or max((int(node.get("nbytes") or 0) for node in timed), default=0)),
    }
    if world_size > 1:
        run_kwargs["world_size"] = world_size
    if len(timed) > 1:
        run_kwargs["multi_op"] = True
    if blocker is not None:
        run_kwargs.update({"blocker": blocker, "blocker_receipt": blocker_receipt})
    case_group = _case_group(case, runtime, executor) if has_collective else None
    subset_without_group = bool(
        case_ranks and world_size > 1 and len(case_ranks) < world_size and case_group is None
    )
    reducer = None if subset_without_group else _make_probe_reducer(runtime, executor, group=case_group)
    if reducer is not None:
        run_kwargs["probe_reduce"] = reducer
    for node in pre:
        _launch(executor, node, _upstream(executor, str(node.get("node_id")), upstream))
    runtime.synchronize()
    node_ids, use_hot = [str(node.get("node_id")) for node in timed], isinstance(executor, OperatorExecutor)
    launch_all = lambda: [_launch(executor, node, _upstream(executor, str(node.get("node_id")), upstream)) for node in timed]
    launch_static = lambda: [_launch(executor, node, _upstream(executor, str(node.get("node_id")), upstream), hot=use_hot) for node in timed]
    eager = protocol.run(launch_all, case_id=f"{case.get('case_id')}.eager", **run_kwargs) if "eager" in modes else None
    _check_host_fallback(eager, ctx)
    eager_q = bool(eager.get("qualified", True)) if isinstance(eager, Mapping) else True
    graph, capture_receipt, agreement, graph_ok = None, {"status": "skipped", "mode": "eager", "policy": DECODE_GRAPH_POLICY}, None, True
    if "aclgraph" in modes:
        graph, capture_receipt, agreement, graph_ok = _capture_and_time_graph(
            executor, runtime, protocol, case, timed, launch_static, run_kwargs,
            preserve_post_outputs=bool(post),
        )
        _check_host_fallback(graph, ctx)
    qualified = graph_ok if "aclgraph" in modes else eager_q
    executed_post = [str(node.get("node_id")) for node in post if (_launch(executor, node, _upstream(executor, str(node.get("node_id")), upstream)), True)[1]]
    primary = eager if eager is not None and (eager_q or not graph_ok or graph is None) else (graph or {"minimum_ms": 0.0})
    return _with_node_shapes(executor, timed, {
        "case_id": str(case.get("case_id")), "status": "ok" if qualified else "unqualified",
        "split": str(case.get("split") or "train"), "execution_modes": modes,
        "graph_policy": DECODE_GRAPH_POLICY, "timed_nodes": node_ids,
        "cut_nodes": [str(node.get("node_id")) for node in pre] + [str(node.get("node_id")) for node in post],
        "pre_nodes": [str(node.get("node_id")) for node in pre], "post_nodes": executed_post,
        "environment_mode": "separate_contexts", "eager": eager, "aclgraph": graph,
        "capture": capture_receipt, "outputs_agree": agreement, "qualified": qualified,
        "minimum_ms": primary["minimum_ms"], "startup_ms": 0.0,
    })

__all__ = [
    "BOUNDARY_BYTES", "CANONICAL_ROUTE_GROUP_SIZES", "DECODE_GRAPH_POLICY", "DEFAULT_EXECUTION_MODES",
    "DEFAULT_OBSERVATION_BOUNDARY", "EXECUTION_MODES", "FLOAT32_NAME", "INTRA_NODE_HCCS_GROUP_SIZE",
    "INTRA_NODE_HCCS_ROUTE", "OperatorExecutor", "TorchJointRuntime", "_adjacency", "_cold_ring_capable",
    "_data_upstream", "_detach", "_dist_ready", "_emit_case_observations", "_empty_device_cache",
    "_is_oom_error", "_joint_split", "_launch",
    "_normalized_modes", "_output_snapshot", "_run_pre", "_same_outputs", "_upstream", "execute_joint_case",
    "execute_local_case", "is_collective", "plan_timed_cut", "resolve_case_execution_modes",
    "split_timed", "timing_rows", "topological_order",
]

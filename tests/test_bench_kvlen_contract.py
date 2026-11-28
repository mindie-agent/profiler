"""Anti-regression and contract invariant tests for canonical ``kv_len`` / sequence geometry.

Locks the single-source ``resolve_kv_sequence_geometry`` contract aligned with
``mindie_sim``'s ``canonical_shapes`` semantics:
  * ``kv_len`` and ``seq_len`` are ALWAYS per-sequence KV lengths (never divided by ``sequences``).
  * Total KV rows / paged blocks scale linearly with ``sequences``.
  * Builders never silently collapse ``kv_len`` to ``tokens`` or shrink KV traffic on multi-seq batches.
  * Oversized ``sequences * kv_len`` working sets fail fast on budget limits instead of shrinking.
"""

from __future__ import annotations

import math
import sys
import types
from typing import Any

import pytest

from mindie_profiler.bench import campaign_runner, operators as ops, timing
from mindie_profiler.bench.operators_common import (
    BenchUnmodeledOperatorError,
    resolve_indexer_head_dims,
    resolve_kv_block_size,
    resolve_kv_sequence_geometry,
    shape_evidence_problem,
)
from mindie_profiler.events import ProfilerUsageError
from test_bench_builder_silicon_fixes import (
    _DT_BF16,
    _DT_FP16,
    _DT_FP32,
    _DT_FP8_E4M3,
    _DT_INT8,
    _DT_INT32,
    _DT_UINT8,
    _StubTensor,
    _StubTorch,
    _make_context,
)


def _tensor_vals(val: Any) -> Any:
    return val.values if isinstance(val, _StubTensor) else val


class _NarrowStubTensor(_StubTensor):
    """_StubTensor with 1D narrow() support so absorbed_mla plane slicing preserves shapes."""

    def narrow(self, dim: int, start: int, length: int) -> "_NarrowStubTensor":
        dims = list(self.shape)
        dims[dim] = int(length)
        return _NarrowStubTensor(
            tuple(dims), dtype=self.dtype, device=self.device,
            offset=self._offset + int(start), contiguous=True,
        )

    def view(self, *dims: Any) -> "_NarrowStubTensor":
        target = dims[0] if len(dims) == 1 and isinstance(dims[0], (tuple, list)) else dims
        return _NarrowStubTensor(
            tuple(max(1, int(d)) for d in target), dtype=self.dtype, device=self.device,
            offset=self._offset, contiguous=self._contiguous, values=self.values,
        )


def _make_full_npu_torch() -> tuple[_StubTorch, list[tuple[str, tuple[Any, ...], dict[str, Any]]]]:
    """Return a stub torch handle exposing all attention, MLA, indexer, and KV kernels."""
    torch = _StubTorch()
    orig_zeros = torch.zeros
    orig_ones = torch.ones

    def _wrap_tensor(t: _StubTensor) -> _NarrowStubTensor:
        return _NarrowStubTensor(
            t.shape, dtype=t.dtype, device=t.device, offset=t._offset,
            contiguous=t._contiguous, values=t.values,
        )

    torch.zeros = lambda *dims, dtype=None, device="npu:0": _wrap_tensor(orig_zeros(*dims, dtype=dtype, device=device))
    torch.ones = lambda *dims, dtype=None, device="npu:0": _wrap_tensor(orig_ones(*dims, dtype=dtype, device=device))
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = torch.calls

    def _rec(name: str):
        def _fn(*args: Any, **kwargs: Any) -> Any:
            calls.append((name, args, kwargs))
            return args[0] if args else _StubTensor((1,), dtype=_DT_BF16)
        _fn.__name__ = name
        return _fn

    torch.ops._C_ascend = types.SimpleNamespace()
    for name in (
        "npu_sparse_flash_attention",
        "npu_generic_block_sparse_attention",
        "npu_sparse_flash_mla",
        "npu_sparse_flash_mla_metadata",
        "npu_pool_key_indexer",
        "npu_scatter_nd_update",
        "npu_mla_kv_compressor",
        "npu_key_pool",
        "npu_indexer_quant_cache",
        "npu_ring_attention_update",
        "npu_mla_prolog_v3",
        "npu_quant_lightning_indexer_v2",
        "npu_quant_lightning_indexer_v2_metadata",
        "npu_lightning_indexer",
    ):
        setattr(torch.ops._C_ascend, name, _rec(name))
    torch.ops.cann_ops_transformer = types.SimpleNamespace(
        mixed_quant_sparse_flash_mla=_rec("mixed_quant_sparse_flash_mla"),
        mixed_quant_sparse_flash_mla_metadata=_rec("mixed_quant_sparse_flash_mla_metadata"),
    )
    torch.topk = _rec("torch.topk")
    return torch, calls


def test_empirical_reproducers_execute_full_per_sequence_kv_geometry() -> None:
    """Lock the 3 exact A3+A5 Live Silicon campaign reproducers against silent KV collapse."""
    torch, calls = _make_full_npu_torch()

    # 1. absorbed_mla (A5 aclgraph): sequences=104, kv_len=2048, head_dim=576 -> 1664 pages (245.37 MiB c_kv).
    ctx = _make_context(torch, arch="A5")
    ctx["_actual_shape"] = {}
    absorbed_case = {
        "builder": "absorbed_mla",
        "dtype": "bf16",
        "shape": {
            "kv_len": 2048,
            "sequences": 104,
            "tokens": 104,
            "heads": 8,
            "kv_heads": 8,
            "head_dim": 576,
        },
    }
    ops.build_operator_enqueue(torch, absorbed_case, ctx)()
    _n, args, kw = [c for c in calls if c[0] == "npu_fused_infer_attention_score"][-1]
    assert args[0].shape == (104, 8, 512)
    assert args[1].shape == (104 * 16, 128, 512)
    assert kw["key_rope"].shape == (104 * 16, 128, 64)
    assert kw["block_table"].shape == (104, 16)
    assert kw["actual_seq_lengths"] == list(range(1, 105))
    assert kw["actual_seq_lengths_kv"] == [2048] * 104
    assert ctx["_actual_shape"]["kv_len"] == 2048
    assert ctx["_actual_shape"]["seq_len"] == 2048
    assert ctx["_actual_shape"]["head_dim"] == 576
    assert ctx["_actual_shape"]["total_kv_tokens"] == 104 * 2048
    assert timing.estimate_working_set_bytes(absorbed_case) >= 104 * 2048 * 576 * 2

    # 2. incre_flash_attention (A5 aclgraph): sequences=120, kv_len=8193 -> 120 * 8193 KV rows (NO 8193//120=68!).
    calls.clear()
    ctx_ifa = _make_context(torch, arch="A5")
    ctx_ifa["_actual_shape"] = {}
    ifa_case = {
        "builder": "incre_flash_attention",
        "dtype": "fp8_e4m3",
        "shape": {
            "kv_len": 8193,
            "seq_len": 8193,
            "sequences": 120,
            "tokens": 120,
            "heads": 32,
            "kv_heads": 2,
            "head_dim": 256,
        },
    }
    ops.build_operator_enqueue(torch, ifa_case, ctx_ifa)()
    _n, ifa_args, ifa_kw = [c for c in calls if c[0] == "npu_fused_infer_attention_score"][-1]
    assert ifa_args[0].shape == (120, 1, 32 * 256)
    assert ifa_args[1].shape == (120, 8193, 2 * 256)
    assert ifa_args[2].shape == (120, 8193, 2 * 256)
    assert ifa_kw["actual_seq_lengths"] == [1] * 120
    assert ifa_kw["actual_seq_lengths_kv"] == [8193] * 120
    assert ctx_ifa["_actual_shape"]["kv_len"] == 8193
    assert ctx_ifa["_actual_shape"]["total_kv_tokens"] == 120 * 8193
    assert shape_evidence_problem(ifa_case["shape"], ctx_ifa["_actual_shape"]) is None
    # Analytical FP8 K+V read bytes = 2 * 120 * 8193 * 2 * 256 * 1B = 1.007 GB matching Roofline L* (252.67 us).
    assert timing.estimate_working_set_bytes(ifa_case) >= 2 * 120 * 8193 * 2 * 256

    # 3. glm-5.3 decode absorbed_mla: kv_len=32769, sequences=1, tokens=1 (NO collapse to seq_len=1!).
    calls.clear()
    ctx_glm = _make_context(torch, arch="A5")
    ctx_glm["_actual_shape"] = {}
    glm_case = {
        "builder": "absorbed_mla",
        "dtype": "bf16",
        "shape": {"kv_len": 32769, "sequences": 1, "tokens": 1, "heads": 8},
    }
    ops.build_operator_enqueue(torch, glm_case, ctx_glm)()
    _n, g_args, g_kw = [c for c in calls if c[0] == "npu_fused_infer_attention_score"][-1]
    expected_pages = math.ceil(32769 / 128)  # 257
    assert g_args[1].shape == (expected_pages, 128, 512)
    assert g_kw["key_rope"].shape == (expected_pages, 128, 64)
    assert g_kw["block_table"].shape == (1, expected_pages)
    assert g_kw["actual_seq_lengths"] == [1]
    assert g_kw["actual_seq_lengths_kv"] == [32769]
    assert ctx_glm["_actual_shape"]["kv_len"] == 32769
    assert shape_evidence_problem(glm_case["shape"], ctx_glm["_actual_shape"]) is None


def test_regimes_prefill_tnd_paged_decode_chunked_prefill_mtp_and_short_kv() -> None:
    """Verify ragged TND prefill, paged/non-paged decode, chunked prefill, MTP (q_len>1), and kv_len<tokens."""
    torch, calls = _make_full_npu_torch()

    # Chunked prefill (fusion_attention): 4 seqs x q_len=512 attending to per-seq kv_len=8192 -> 32768 total KV.
    ctx = _make_context(torch, arch="A5")
    ctx["_actual_shape"] = {}
    chunked = {
        "builder": "fusion_attention",
        "dtype": "bf16",
        "causal": True,
        "shape": {
            "tokens": 2048, "sequences": 4, "q_len": 512, "kv_len": 8192,
            "heads": 32, "kv_heads": 4, "head_dim": 128, "is_prefill": 1,
        },
    }
    ops.build_operator_enqueue(torch, chunked, ctx)()
    _n, fa_args, fa_kw = [c for c in calls if c[0] == "npu_fusion_attention"][-1]
    assert fa_args[0].shape == (2048, 32, 128)
    assert fa_args[1].shape == (32768, 4, 128)
    assert fa_args[2].shape == (32768, 4, 128)
    assert fa_kw["actual_seq_qlen"] == [512, 1024, 1536, 2048]
    assert fa_kw["actual_seq_kvlen"] == [8192, 16384, 24576, 32768]
    assert shape_evidence_problem(chunked["shape"], ctx["_actual_shape"]) is None

    # Non-paged TND fused_infer_attention (MTP: sequences=16, q_len=4, tokens=64, kv_len=2048).
    calls.clear()
    ctx_fia = _make_context(torch, arch="A5")
    ctx_fia["_actual_shape"] = {}
    fia_mtp = {
        "builder": "fused_infer_attention",
        "dtype": "bf16",
        "shape": {
            "tokens": 64, "sequences": 16, "q_len": 4, "kv_len": 2048,
            "heads": 16, "kv_heads": 2, "head_dim": 128,
        },
    }
    ops.build_operator_enqueue(torch, fia_mtp, ctx_fia)()
    _n, f_args, f_kw = [c for c in calls if c[0] == "npu_fused_infer_attention_score"][-1]
    assert f_args[0].shape == (64, 16, 128)
    assert f_args[1].shape == (16 * 2048, 2, 128)
    assert f_kw["actual_seq_lengths"] == [4 * i for i in range(1, 17)]
    assert f_kw["actual_seq_lengths_kv"] == [2048 * i for i in range(1, 17)]
    assert shape_evidence_problem(fia_mtp["shape"], ctx_fia["_actual_shape"]) is None

    # Paged decode fused_infer_attention with kv_len < tokens (sequences=128, tokens=128, kv_len=64): NO inflation!
    calls.clear()
    ctx_short = _make_context(torch, arch="A5")
    ctx_short["_actual_shape"] = {}
    short_kv = {
        "builder": "fused_infer_attention",
        "dtype": "bf16",
        "paged": True,
        "shape": {
            "tokens": 128, "sequences": 128, "q_len": 1, "kv_len": 64,
            "heads": 8, "kv_heads": 1, "head_dim": 128, "block_size": 128,
        },
    }
    ops.build_operator_enqueue(torch, short_kv, ctx_short)()
    _n, s_args, s_kw = [c for c in calls if c[0] == "npu_fused_infer_attention_score"][-1]
    assert s_args[1].shape == (128, 1, 128, 128)
    assert s_kw["actual_seq_lengths_kv"] == [64] * 128
    assert ctx_short["_actual_shape"]["kv_len"] == 64
    assert shape_evidence_problem(short_kv["shape"], ctx_short["_actual_shape"]) is None

    # BNSD absorbed_mla MTP (sequences=8, q_len=4, tokens=32, kv_len=4096).
    calls.clear()
    ctx_bnsd = _make_context(torch, arch="A5")
    ctx_bnsd["_actual_shape"] = {}
    bnsd_mtp = {
        "builder": "absorbed_mla",
        "dtype": "bf16",
        "layout": "BNSD",
        "shape": {
            "tokens": 32, "sequences": 8, "q_len": 4, "kv_len": 4096,
            "heads": 16, "kv_heads": 1, "head_dim": 576,
        },
    }
    ops.build_operator_enqueue(torch, bnsd_mtp, ctx_bnsd)()
    _n, b_args, b_kw = [c for c in calls if c[0] == "npu_fused_infer_attention_score"][-1]
    assert b_args[0].shape == (8, 16, 4, 512)
    assert b_args[1].shape == (8 * 32, 128, 512)
    assert b_kw["actual_seq_lengths"] == [4] * 8
    assert b_kw["actual_seq_lengths_kv"] == [4096] * 8
    assert shape_evidence_problem(bnsd_mtp["shape"], ctx_bnsd["_actual_shape"]) is None


def test_confirmed_ten_builders_kv_indexer_and_arch_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify mixed_quant_sparse_mla, lightning_indexer, pool_key_indexer, indexer_topk, scatter_*, kv_compress_epilog."""
    torch, calls = _make_full_npu_torch()

    # 1. mixed_quant_sparse_mla: sequences=16, kv_len=2048 -> seqused_ori_kv=[2048]*16 (NOT [128]*16!), eff_topk=2048.
    ctx = _make_context(torch, arch="A5")
    ctx["_actual_shape"] = {}
    mq_shape = {
        "tokens": 16, "sequences": 16, "q_len": 1, "heads": 8, "kv_heads": 1,
        "head_dim": 512, "qk_rope_head_dim": 64, "kv_len": 2048, "sparse_count": 2048,
    }
    ops.build_operator_enqueue(
        torch, {"builder": "mixed_quant_sparse_mla", "dtype": "bf16", "kv_dtype": "int8", "shape": mq_shape}, ctx
    )()
    _n, _m_args, m_kw = [c for c in calls if c[0] == "mixed_quant_sparse_flash_mla"][-1]
    assert _tensor_vals(m_kw["seqused_ori_kv"]) == [2048] * 16
    assert m_kw["ori_kv"].shape[0] == 16 * 16  # 16 seqs * (2048 / 128) pages/seq = 256 blocks
    assert _tensor_vals(m_kw["ori_topk_length"]) == [2048] * 16
    assert shape_evidence_problem(mq_shape, ctx["_actual_shape"]) is None

    # 2. lightning_indexer INT8 with width=2048 + page_geometry(slot_stride=128, num_pages=640) + phase=decode.
    calls.clear()
    ctx_li = _make_context(torch, arch="A5")
    ctx_li["_actual_shape"] = {}
    li_case = {
        "builder": "lightning_indexer",
        "dtype": "int8",
        "phase": "decode",
        "aclgraph_padded_bucket": 16,
        "kv_kernel_block_size": 128,
        "page_geometry": {"num_pages": 640, "slot_stride": 128},
        "shape": {"tokens": 16, "width": 2048},
    }
    ops.build_operator_enqueue(torch, li_case, ctx_li)()
    _n, li_args, li_kw = [c for c in calls if c[0] == "npu_quant_lightning_indexer_v2"][-1]
    # Width 2048 cleanly splits via slot_stride=128 -> heads=16, head_dim=128 (never head_dim=2048!).
    assert li_args[0].shape == (16, 16, 128)
    assert li_args[1].shape == (640, 128, 1, 128)
    assert _tensor_vals(li_kw["seqused_k"]) == [40 * 128] * 16
    assert li_kw["block_table"].shape == (16, 40)
    assert shape_evidence_problem(li_case["shape"], ctx_li["_actual_shape"]) is None

    # 2b. lightning_indexer BF16 with 3D input strides [64*128, 128, 1] infers heads=64, head_dim=128.
    calls.clear()
    ctx_li3d = _make_context(torch, arch="A5")
    ctx_li3d["_actual_shape"] = {}
    li_3d = {
        "builder": "lightning_indexer",
        "dtype": "bf16",
        "phase": "decode",
        "strides": {"input": [64 * 128, 128, 1]},
        "kv_kernel_block_size": 128,
        "page_geometry": {"num_pages": 64, "slot_stride": 128},
        "shape": {"tokens": 8, "width": 128},
    }
    ops.build_operator_enqueue(torch, li_3d, ctx_li3d)()
    _n, li3_args, li3_kw = [c for c in calls if c[0] == "npu_lightning_indexer"][-1]
    assert li3_args[0].shape == (8, 64, 128)
    assert li3_args[1].shape == (64 * 128, 1, 128)
    assert _tensor_vals(li3_kw["actual_seq_lengths_key"]) == [1024 * i for i in range(1, 9)]
    assert shape_evidence_problem(li_3d["shape"], ctx_li3d["_actual_shape"]) is None

    # 2c. lightning_indexer quantized MUST NOT fall back to BF16-only npu_lightning_indexer.
    bf16_only_torch = _StubTorch()
    bf16_only_torch.ops._C_ascend = types.SimpleNamespace(
        npu_lightning_indexer=lambda *a, **k: a[0]
    )
    bf16_only_torch.ops._C_ascend.npu_lightning_indexer.__name__ = "npu_lightning_indexer"
    bf16_only_torch.npu = types.SimpleNamespace(synchronize=lambda: None)
    bf16_only_torch.ops.npu = bf16_only_torch.npu
    bf16_only_torch.ops.cann_ops_transformer = types.SimpleNamespace()
    monkeypatch.setitem(sys.modules, "torch_npu", bf16_only_torch.npu)
    monkeypatch.setitem(sys.modules, "cann_ops_transformer", types.SimpleNamespace())
    with pytest.raises(BenchUnmodeledOperatorError):
        ops.build_operator_enqueue(
            bf16_only_torch,
            {"builder": "lightning_indexer", "dtype": "fp8_e4m3", "shape": {"tokens": 4, "width": 128, "kv_len": 256}},
            {"torch_npu": bf16_only_torch.npu, "device": {"ordinal": 0}, "soc_arch": "A5", "extra_modules": {}},
        )

    # 3. pool_key_indexer multi-seq kv_len + 3D strides.
    calls.clear()
    ctx_pki = _make_context(torch, arch="A5")
    ctx_pki["_actual_shape"] = {}
    pki_case = {
        "builder": "pool_key_indexer",
        "dtype": "bf16",
        "strides": {"input": [64 * 128, 128, 1]},
        "shape": {"tokens": 4, "sequences": 4, "width": 128, "kv_len": 2050, "topk": 256},
    }
    ops.build_operator_enqueue(torch, pki_case, ctx_pki)()
    _n, p_args, p_kw = [c for c in calls if c[0] == "npu_pool_key_indexer"][-1]
    per_seq_pools = math.ceil(2050 / 16)  # 129
    assert p_args[0].shape == (4, 64, 128)
    assert p_args[1].shape == (4 * per_seq_pools, 1, 128)
    assert _tensor_vals(p_args[3]) == [2050 % 16] * 4
    assert _tensor_vals(p_kw["actual_seq_k"]) == [per_seq_pools * i for i in range(1, 5)]
    assert shape_evidence_problem(pki_case["shape"], ctx_pki["_actual_shape"]) is None

    # 4. indexer_topk honors kv_len when width is omitted + topk alias.
    calls.clear()
    ctx_topk = _make_context(torch, arch="A5")
    ctx_topk["_actual_shape"] = {}
    topk_case = {"builder": "indexer_topk", "dtype": "fp32", "shape": {"tokens": 16, "kv_len": 8192, "topk": 2048}}
    ops.build_operator_enqueue(torch, topk_case, ctx_topk)()
    _n, tk_args, _ = [c for c in calls if c[0] in {"npu_topk_v2", "indexer_topk", "torch.topk"}][-1]
    assert tk_args[0].shape == (16, 8192) and tk_args[1] == 2048
    assert shape_evidence_problem(topk_case["shape"], ctx_topk["_actual_shape"]) is None

    # 5. scatter_pa_kv_cache & scatter_index_cache honor kv_len + sequences + block_size.
    calls.clear()
    ctx_spa = _make_context(torch, arch="A5")
    ctx_spa["_actual_shape"] = {}
    spa_case = {
        "builder": "scatter_pa_kv_cache",
        "dtype": "bf16",
        "kv_kernel_block_size": 128,
        "shape": {"tokens": 8, "sequences": 8, "width": 256, "kv_len": 2048},
    }
    ops.build_operator_enqueue(torch, spa_case, ctx_spa)()
    _n, spa_args, _ = [c for c in calls if c[0] == "npu_scatter_pa_kv_cache"][-1]
    assert spa_args[2].shape == (8 * 16, 128, 1, 256)
    assert shape_evidence_problem(spa_case["shape"], ctx_spa["_actual_shape"]) is None

    calls.clear()
    ctx_sic = _make_context(torch, arch="A5")
    ctx_sic["_actual_shape"] = {}
    sic_case = {
        "builder": "scatter_index_cache",
        "dtype": "fp8_e4m3",
        "shape": {"tokens": 8, "sequences": 8, "width": 128, "kv_len": 1024},
    }
    ops.build_operator_enqueue(torch, sic_case, ctx_sic)()
    _n, sic_args, _ = [c for c in calls if c[0] == "npu_scatter_nd_update"][-1]
    assert sic_args[0].shape == (8 * 1024, 128) and sic_args[0].dtype == _DT_INT8
    assert shape_evidence_problem(sic_case["shape"], ctx_sic["_actual_shape"]) is None

    # 6. kv_compress_epilog: A5 honors kv_len + feeds BF16 input on quantized dtype; A3/A2 fail fast.
    calls.clear()
    ctx_kvc = _make_context(torch, arch="A5")
    ctx_kvc["_actual_shape"] = {}
    kvc_case = {
        "builder": "kv_compress_epilog",
        "dtype": "fp8_e4m3",
        "kv_kernel_block_size": 128,
        "shape": {"tokens": 8, "sequences": 8, "width": 576, "kv_len": 2048},
    }
    ops.build_operator_enqueue(torch, kvc_case, ctx_kvc)()
    _n, kvc_args, _ = [c for c in calls if c[0] == "npu_kv_compress_epilog"][-1]
    assert kvc_args[0].shape[:2] == (8 * 16, 128) and kvc_args[0].dtype == _DT_UINT8
    assert kvc_args[1].shape == (8, 576) and kvc_args[1].dtype == _DT_BF16
    assert shape_evidence_problem(kvc_case["shape"], ctx_kvc["_actual_shape"]) is None

    for unsupported_arch in ("A3", "A2"):
        with pytest.raises(BenchUnmodeledOperatorError) as exc_info:
            ops.build_operator_enqueue(
                torch,
                {"builder": "kv_compress_epilog", "dtype": "bf16", "shape": {"tokens": 4, "width": 576, "kv_len": 128}},
                _make_context(torch, arch=unsupported_arch),
            )
        assert f"kv_compress_epilog_requires_a5:unsupported_arch:{unsupported_arch}" in exc_info.value.payload["reason"]


def test_oversized_kv_fails_on_vram_budget_instead_of_shrinking() -> None:
    """Huge sequences * kv_len must refuse via over_budget / bench_vram_budget_exceeded, never shrink KV."""
    torch, _calls = _make_full_npu_torch()
    huge_case = {
        "builder": "incre_flash_attention",
        "dtype": "bf16",
        "shape": {
            "tokens": 256, "sequences": 256, "q_len": 1, "kv_len": 131072,
            "heads": 32, "kv_heads": 4, "head_dim": 128,
        },
    }
    # 2 * 256 * 131072 * 4 * 128 * 2B = 68.72 GB >> 8 GiB S0 cap.
    cap_8gib = 8 * (1024 ** 3)
    assert timing.estimate_working_set_bytes(huge_case) > cap_8gib
    assert timing.case_over_budget(huge_case, {"cap_bytes": cap_8gib}) is True
    with pytest.raises(ProfilerUsageError, match="bench_vram_budget_exceeded"):
        ops.build_operator_enqueue(
            torch, huge_case, {**_make_context(torch, arch="A5"), "budget": {"cap_bytes": cap_8gib}}
        )


def test_bench_plan_v2_normalize_forwards_kv_metadata_to_builders() -> None:
    """campaign_runner.normalize_plan must forward block size, cache dtype, phase, bucket, and strides."""
    from mindie_profiler.bench.campaign_store import (
        canonical_case_id,
        canonical_key_digest,
        normalize_canonical_key,
        seal_payload,
    )

    ckey = normalize_canonical_key({
        "sig_version": 2,
        "sku": "Ascend950DT_9582",
        "soc_arch": "A5",
        "kind": "operator",
        "bench_builder": "lightning_indexer",
        "upstream_abi": "aclnnQuantLightningIndexerV2",
        "abi_backend": "aclnn",
        "capture_mode": "aclgraph",
        "residency": "cold_hbm",
        "canonical_shapes": {"tokens": 8, "width": 2048},
        "dtypes": {"input": "int8", "output": "fp32", "cache": "int8"},
        "layouts": {"input": "TND", "output": "TND", "cache": "PA_BBND"},
        "strides": {"input": [2048, 1]},
        "storage_offsets": {"input": 0},
        "kv_kernel_block_size": 128,
        "kv_allocator_block_size": 128,
        "page_geometry": {"num_pages": 256, "page_bytes": 16384, "slot_stride": 128},
        "aclgraph_padded_bucket": 8,
        "op_attrs": {"phase": "decode"},
    })
    plan = seal_payload({
        "schema": "mindie-bench-plan/2",
        "plan_id": "kvlen-v2-test",
        "plan_kind": "model_matrix",
        "sku": "Ascend950DT_9582",
        "soc_arch": "A5",
        "stage": "s0_local",
        "world_size": 1,
        "cache_partition": "shared",
        "training_manifest_sha256": None,
        "cases": [{
            "case_id": canonical_case_id(ckey),
            "canonical_key_digest": canonical_key_digest(ckey),
            "canonical_key": ckey,
        }],
        "reverse_index": {canonical_case_id(ckey): []},
    }, "plan_sha256")
    norm = campaign_runner.normalize_plan(plan)
    node = norm["cases"][0]["nodes"][0]
    assert node["kv_kernel_block_size"] == 128
    assert node["kv_allocator_block_size"] == 128
    assert node["kv_dtype"] == "int8"
    assert node["cache_layout"] == "PA_BBND"
    assert node["phase"] == "decode"
    assert node["aclgraph_padded_bucket"] == 8
    assert node["strides"] == {"input": [2048, 1]}

    torch, calls = _make_full_npu_torch()
    ctx = _make_context(torch, arch="A5")
    ctx["_actual_shape"] = {}
    ops.build_operator_enqueue(torch, node, ctx)()
    _n, args, kw = [c for c in calls if c[0] == "npu_quant_lightning_indexer_v2"][-1]
    assert args[0].shape == (8, 16, 128)
    assert args[1].shape == (256, 128, 1, 128)
    assert _tensor_vals(kw["seqused_k"]) == [32 * 128] * 8


def test_systematic_all_16_kv_attention_builders_match_work_bytes_and_flops() -> None:
    """Systematic builder invariant: every attention/MLA/indexer/KV builder scales KV with sequences * kv_len."""
    torch, calls = _make_full_npu_torch()
    seqs, q_len, kv_len = 8, 2, 1024
    tokens = seqs * q_len
    total_kv = seqs * kv_len
    blk = 128
    expected_blocks = seqs * math.ceil(kv_len / blk)

    specs: list[tuple[str, dict[str, Any], str, Any]] = [
        (
            "incre_flash_attention",
            {
                "builder": "incre_flash_attention", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "q_len": q_len, "kv_len": kv_len,
                          "heads": 8, "kv_heads": 2, "head_dim": 128},
                "work_bytes": (tokens * 8 + 2 * total_kv * 2) * 128 * 2,
                "work_flops": 2 * seqs * 8 * q_len * kv_len * 256,
            },
            "npu_fused_infer_attention_score",
            lambda args, kw: (args[1].shape[0] * args[1].shape[1], sum(kw["actual_seq_lengths_kv"])),
        ),
        (
            "fused_infer_attention_tnd",
            {
                "builder": "fused_infer_attention", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "q_len": q_len, "kv_len": kv_len,
                          "heads": 8, "kv_heads": 2, "head_dim": 128},
                "work_bytes": (tokens * 8 + 2 * total_kv * 2) * 128 * 2,
                "work_flops": 2 * seqs * 8 * q_len * kv_len * 256,
            },
            "npu_fused_infer_attention_score",
            lambda args, kw: (args[1].shape[0], kw["actual_seq_lengths_kv"][-1]),
        ),
        (
            "fused_infer_attention_paged",
            {
                "builder": "fused_infer_attention", "dtype": "bf16", "paged": True,
                "shape": {"tokens": tokens, "sequences": seqs, "q_len": q_len, "kv_len": kv_len,
                          "heads": 8, "kv_heads": 2, "head_dim": 128, "block_size": blk},
                "work_bytes": (tokens * 8 + 2 * expected_blocks * blk * 2) * 128 * 2,
                "work_flops": 2 * seqs * 8 * q_len * kv_len * 256,
            },
            "npu_fused_infer_attention_score",
            lambda args, kw: (args[1].shape[0] * args[1].shape[2], sum(kw["actual_seq_lengths_kv"])),
        ),
        (
            "fusion_attention",
            {
                "builder": "fusion_attention", "dtype": "bf16", "causal": True,
                "shape": {"tokens": tokens, "sequences": seqs, "q_len": q_len, "kv_len": kv_len,
                          "heads": 8, "kv_heads": 2, "head_dim": 128},
                "work_bytes": (tokens * 8 + 2 * total_kv * 2) * 128 * 2,
                "work_flops": 2 * seqs * 8 * q_len * kv_len * 256,
            },
            "npu_fusion_attention",
            lambda args, kw: (args[1].shape[0], kw["actual_seq_kvlen"][-1]),
        ),
        (
            "absorbed_mla",
            {
                "builder": "absorbed_mla", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "q_len": q_len, "kv_len": kv_len,
                          "heads": 8, "kv_heads": 1, "head_dim": 576, "block_size": blk},
                "work_bytes": (tokens * 8 + expected_blocks * blk) * 576 * 2,
                "work_flops": 2 * seqs * 8 * q_len * kv_len * (576 + 512),
            },
            "npu_fused_infer_attention_score",
            lambda args, kw: (args[1].shape[0] * args[1].shape[1], sum(kw["actual_seq_lengths_kv"])),
        ),
        (
            "sparse_flash_attention",
            {
                "builder": "sparse_flash_attention", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "q_len": q_len, "kv_len": kv_len,
                          "heads": 8, "kv_heads": 1, "head_dim": 512, "qk_rope_head_dim": 64, "topk": 512},
                "work_bytes": (tokens * 8 + total_kv) * 576 * 2,
                "work_flops": 2 * seqs * 8 * q_len * 512 * (576 + 512),
            },
            "npu_sparse_flash_attention",
            lambda args, kw: (args[1].shape[0], _tensor_vals(kw["actual_seq_lengths_kv"])[-1]),
        ),
        (
            "block_sparse_attention_c8",
            {
                "builder": "block_sparse_attention_c8", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "q_len": q_len, "kv_len": kv_len,
                          "heads": 8, "kv_heads": 2, "head_dim": 128},
                "work_bytes": (tokens * 8 + total_kv * 2) * 128,
                "work_flops": 2 * seqs * 8 * q_len * kv_len * 256,
            },
            "npu_generic_block_sparse_attention",
            lambda args, _kw: (args[1].shape[0], total_kv),
        ),
        (
            "mixed_quant_sparse_mla",
            {
                "builder": "mixed_quant_sparse_mla", "dtype": "bf16", "kv_dtype": "int8",
                "shape": {"tokens": tokens, "sequences": seqs, "q_len": q_len, "kv_len": kv_len,
                          "heads": 8, "kv_heads": 1, "head_dim": 512, "qk_rope_head_dim": 64,
                          "block_size": blk, "sparse_count": 512},
                "work_bytes": tokens * 8 * 576 * 2 + expected_blocks * blk * 672,
                "work_flops": 2 * seqs * 8 * q_len * 512 * (576 + 512),
            },
            "mixed_quant_sparse_flash_mla",
            lambda _args, kw: (kw["ori_kv"].shape[0] * kw["ori_kv"].shape[1], sum(_tensor_vals(kw["seqused_ori_kv"]))),
        ),
        (
            "lightning_indexer_bf16",
            {
                "builder": "lightning_indexer", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "q_len": q_len, "kv_len": kv_len,
                          "heads": 8, "head_dim": 128, "topk": 256},
                "work_bytes": (tokens * 8 + total_kv) * 128 * 2,
                "work_flops": 2 * seqs * 8 * q_len * kv_len * 128,
            },
            "npu_lightning_indexer",
            lambda args, kw: (args[1].shape[0], _tensor_vals(kw["actual_seq_lengths_key"])[-1]),
        ),
        (
            "lightning_indexer_fp8",
            {
                "builder": "lightning_indexer", "dtype": "fp8_e4m3",
                "shape": {"tokens": tokens, "sequences": seqs, "q_len": q_len, "kv_len": kv_len,
                          "heads": 8, "head_dim": 128, "block_size": blk, "topk": 256},
                "work_bytes": (tokens * 8 + expected_blocks * blk) * 128,
                "work_flops": 2 * seqs * 8 * q_len * kv_len * 128,
            },
            "npu_quant_lightning_indexer_v2",
            lambda args, kw: (args[1].shape[0] * args[1].shape[1], sum(_tensor_vals(kw["seqused_k"]))),
        ),
        (
            "pool_key_indexer",
            {
                "builder": "pool_key_indexer", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "q_len": q_len, "kv_len": kv_len,
                          "heads": 8, "head_dim": 128, "topk": 256},
                "work_bytes": (tokens * 8 + total_kv // 16) * 128 * 2,
                "work_flops": 2 * seqs * 8 * q_len * (kv_len // 16) * 128,
            },
            "npu_pool_key_indexer",
            lambda args, kw: (args[1].shape[0] * 16, _tensor_vals(kw["actual_seq_k"])[-1] * 16),
        ),
        (
            "scatter_pa_kv_cache",
            {
                "builder": "scatter_pa_kv_cache", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "width": 256, "kv_len": kv_len, "block_size": blk},
                "work_bytes": (tokens + 2 * expected_blocks * blk) * 256 * 2,
                "work_flops": 0,
            },
            "npu_scatter_pa_kv_cache",
            lambda args, _kw: (args[2].shape[0] * args[2].shape[1], total_kv),
        ),
        (
            "scatter_index_cache",
            {
                "builder": "scatter_index_cache", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "width": 128, "kv_len": kv_len},
                "work_bytes": (tokens + total_kv) * 128 * 2,
                "work_flops": 0,
            },
            "npu_scatter_nd_update",
            lambda args, _kw: (args[0].shape[0], total_kv),
        ),
        (
            "kv_compress_epilog",
            {
                "builder": "kv_compress_epilog", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "width": 576, "kv_len": kv_len, "block_size": blk},
                "work_bytes": (tokens + expected_blocks * blk) * 576,
                "work_flops": 0,
            },
            "npu_kv_compress_epilog",
            lambda args, _kw: (args[0].shape[0] * args[0].shape[1], total_kv),
        ),
        (
            "mla_kv_compressor",
            {
                "builder": "mla_kv_compressor", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "width": 576, "kv_len": kv_len},
                "work_bytes": (tokens + total_kv) * 576 * 2,
                "work_flops": 0,
            },
            "compressor_from_projected",
            lambda args, _kw: (args[1].shape[0], total_kv),
        ),
        (
            "key_pool",
            {
                "builder": "key_pool", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "width": 128, "kv_len": kv_len},
                "work_bytes": (tokens + total_kv) * 128 * 2,
                "work_flops": 0,
            },
            "npu_key_pool",
            lambda args, _kw: (args[1].shape[0], total_kv),
        ),
        (
            "indexer_quant_cache",
            {
                "builder": "indexer_quant_cache", "dtype": "bf16",
                "shape": {"tokens": tokens, "sequences": seqs, "width": 128, "kv_len": kv_len},
                "work_bytes": (tokens + total_kv) * 128 * 2,
                "work_flops": 0,
            },
            "npu_indexer_quant_cache",
            lambda args, _kw: (args[1].shape[0], total_kv),
        ),
    ]

    for tag, case, expected_op, extract_kv in specs:
        calls.clear()
        ctx = _make_context(torch, arch="A5")
        ctx["_actual_shape"] = {}
        ops.build_operator_enqueue(torch, case, ctx)()
        matching = [c for c in calls if c[0] == expected_op]
        assert matching, f"{tag} did not invoke {expected_op}"
        _n, args, kw = matching[-1]
        alloc_kv_rows, executed_kv_rows = extract_kv(args, kw)
        assert alloc_kv_rows >= total_kv, f"{tag}: allocated KV {alloc_kv_rows} < sequences*kv_len={total_kv}"
        assert executed_kv_rows == total_kv, f"{tag}: executed KV {executed_kv_rows} != sequences*kv_len={total_kv}"
        assert shape_evidence_problem(case["shape"], ctx["_actual_shape"]) is None, (tag, ctx["_actual_shape"])
        # Working set estimate must stay consistent with case["work_bytes"] (no silent batch-fold shrink).
        est_bytes = timing.estimate_working_set_bytes({k: v for k, v in case.items() if k != "work_bytes"})
        assert est_bytes >= case["work_bytes"] // 2, f"{tag}: est={est_bytes} << work_bytes={case['work_bytes']}"

    # Shape evidence gate MUST reject any builder that drops kv_len or seq_len from actual_shape.
    assert shape_evidence_problem({"tokens": 8, "kv_len": 2048}, {"tokens": 8}) == "missing"
    assert shape_evidence_problem({"tokens": 8, "seq_len": 2048}, {"tokens": 8}) == "missing"
    assert shape_evidence_problem({"tokens": 8, "kv_len": 2048}, {"tokens": 8, "kv_len": 8}) == "mismatch"


def test_single_source_geometry_helper_edge_cases() -> None:
    """Lock resolve_kv_sequence_geometry, resolve_kv_block_size, and resolve_indexer_head_dims directly."""
    # Priority: kv_len > seq_len > context_len > page_geometry > q_len.
    g_kv = resolve_kv_sequence_geometry({"shape": {"tokens": 8, "sequences": 4, "kv_len": 256, "seq_len": 64}})
    assert g_kv.kv_source == "kv_len" and g_kv.kv_lens == (256, 256, 256, 256) and g_kv.total_kv_tokens == 1024

    g_ctx = resolve_kv_sequence_geometry({"shape": {"tokens": 6, "sequences": 3, "context_len": 100}})
    assert g_ctx.kv_source == "context_len" and g_ctx.q_lens == (2, 2, 2) and g_ctx.kv_lens == (102, 102, 102)

    g_pg = resolve_kv_sequence_geometry({
        "phase": "decode", "kv_kernel_block_size": 64,
        "page_geometry": {"num_pages": 40}, "shape": {"tokens": 4, "width": 128},
    }, default_sequences_mode="phase_aware")
    assert g_pg.kv_source == "page_geometry" and g_pg.sequences == 4 and g_pg.pages_per_seq == 10 and g_pg.total_blocks == 40
    assert g_pg.kv_lens == (640, 640, 640, 640)

    assert resolve_kv_block_size({"page_geometry": {"page_tokens": 32}, "shape": {"block_size": 128}}) == 32
    assert resolve_kv_block_size({"canonical_key": {"kv_kernel_block_size": 256}, "shape": {}}) == 256
    assert resolve_indexer_head_dims({"strides": {"input": [64 * 128, 128, 1]}}, {"tokens": 8, "width": 128}, 128) == (64, 128)
    assert resolve_indexer_head_dims({"page_geometry": {"slot_stride": 128}}, {"tokens": 8, "width": 2048}, 2048) == (16, 128)

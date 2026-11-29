"""Product advisor commands: ``version`` and ``doctor``.

[Role]
  Publish machine-readable package and environment readiness for Ascend
  profiling capture and offline analysis.
[Invariants]
  * No command imports ``torch``/``torch_npu`` or initializes a CANN context.
[Timeouts & Locks]
  Bounded local metadata reads only; no locks, network or subprocesses.
[Side-Effect Policy]
  ``doctor`` and ``version`` write nothing.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any, Sequence

from . import __version__

PACKAGE_NAME = "mindie-profiler"


def _json_print(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _host_ram_gib() -> float | None:
    try:
        if sys.platform.startswith("linux"):
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    return round(int(line.split()[1]) / 1024.0 / 1024.0, 3)
        value = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        return round(float(value) / 1024.0**3, 3)
    except TimeoutError:
        raise
    except (OSError, ValueError, AttributeError):
        return None


def _catalog_facts() -> dict[str, Any]:
    try:
        from .op_api_registry import catalog_summary

        summary = catalog_summary()
        return {
            "present": True,
            "schema": summary["schema"],
            "operator_count": summary["operator_count"],
            "builder_count": summary["builder_count"],
            "canonical_builder_count": summary["canonical_builder_count"],
            "total_count": summary["total_count"],
        }
    except TimeoutError:
        raise
    except Exception as exc:  # missing/invalid packaged registry is degraded
        return {"present": False, "operator_count": 0, "builder_count": 0, "error": type(exc).__name__}


def _has_submodule(search_locations: Any, fullname: str) -> bool:
    if sys.modules.get(fullname) is not None:
        return True
    if not search_locations:
        return False
    import importlib.machinery

    try:
        return importlib.machinery.PathFinder.find_spec(fullname, list(search_locations)) is not None
    except TimeoutError:
        raise
    except (ImportError, OSError, ValueError):
        return False


def _sim_facts() -> dict[str, Any]:
    import importlib.util

    try:
        spec = importlib.util.find_spec("mindie_sim")
    except (ModuleNotFoundError, ValueError):
        spec = None
    if spec is None:
        return {
            "installed": False,
            "optional": True,
            "version": None,
            "structure_api_ready": False,
            "cohort_comparison_ready": False,
        }
    try:
        from importlib import metadata as importlib_metadata

        ver = importlib_metadata.version("mindie-sim")
    except TimeoutError:
        raise
    except Exception:
        ver = None
    locs = spec.submodule_search_locations
    return {
        "installed": True,
        "optional": True,
        "version": ver,
        "structure_api_ready": _has_submodule(locs, "mindie_sim.structure"),
        "cohort_comparison_ready": _has_submodule(locs, "mindie_sim.cohort_accuracy"),
    }


def _ijson_facts() -> dict[str, Any]:
    try:
        import ijson
    except ImportError:
        return {"installed": False, "backend": None}
    return {"installed": True, "backend": getattr(ijson, "backend", None)}


def version_report() -> dict[str, Any]:
    return {
        "package": PACKAGE_NAME,
        "version": __version__,
        "python": platform.python_version(),
    }


def doctor_report() -> dict[str, Any]:
    cpu_count = os.cpu_count()
    ram = _host_ram_gib()
    catalog = _catalog_facts()
    sim = _sim_facts()
    ijson_facts = _ijson_facts()
    sqlite_ok = tuple(int(part) for part in sqlite3.sqlite_version.split(".")) >= (3, 31, 0)
    advisory = None
    if (cpu_count or 1) <= 4 or (ram is not None and ram < 8.0):
        advisory = (
            "This host is small for multi-rank analysis: run inventory/analyze/"
            "export-sim-case in place on the remote Ascend host via remote-dev "
            "with --jobs auto, and keep multi-GB captures on their source host.")
    status = "ok" if catalog["present"] and sqlite_ok else "degraded"
    return {
        "status": status,
        "package": PACKAGE_NAME,
        "version": __version__,
        "python_version": platform.python_version(),
        "sqlite_version": sqlite3.sqlite_version,
        "sqlite_cte_ready": sqlite_ok,
        "cpu_count": cpu_count,
        "host_ram_gib": ram,
        "ijson_backend": ijson_facts,
        "op_api_catalog": catalog,
        "mindie_sim_bridge": sim,
        "cann_msprof_cli": {"msprof_on_path": bool(shutil.which("msprof"))},
        "recommended_jobs": max(1, min(8, cpu_count or 4)),
        "compute_placement_advisory": advisory,
        "device_context": "none: offline analysis never initializes NPU runtime",
    }


def version_main(argv: Sequence[str] | None = None) -> int:
    raw = list(argv or ())
    report = version_report()
    if "--json" in raw:
        _json_print(report)
    else:
        print(f"{PACKAGE_NAME} {__version__}")
    return 0


def doctor_main(argv: Sequence[str] | None = None) -> int:
    _json_print(doctor_report())
    return 0


__all__ = [
    "doctor_main", "doctor_report",
    "version_main", "version_report",
]

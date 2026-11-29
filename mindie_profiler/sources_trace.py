"""Streaming Chrome Trace JSON reader (``ijson`` fast path with legacy replay).

[Role]
  Expose the pure read-only streaming Chrome Trace JSON API (``iter_trace_events``
  and ``_JsonStream``) over ``sources_trace_stream`` so large ``trace_view.json``
  captures (> 50 MiB) stream within bounded RSS (<= 512 MiB) without writing
  disposable SQLite sidecars.

[Invariants]
  * Parsing is incremental: one top-level event object is decoded at a time.
    No code path reads an entire trace file into memory.
  * Both Chrome trace roots are supported: a bare event array ``[...]`` and an
    object root ``{"traceEvents": [...]}``.
  * Malformed JSON raises ``ProfilerSchemaError`` with explicit offset details
    rather than silently truncating events.

[Timeouts & Locks]
  Optional caller wall-clock deadline only; no locks, SQLite connections, or
  background threads.

[Side-Effect Policy]
  Strictly read-only over the supplied trace file; writes nothing to disk.
"""

from __future__ import annotations

from .sources_trace_stream import (
    _JsonStream,
    _json_number,
    _ns_from_us,
    _number,
    _root_kind,
    iter_trace_events,
    iter_trace_events_legacy,
)

__all__ = [
    "_JsonStream",
    "_json_number",
    "_ns_from_us",
    "_number",
    "_root_kind",
    "iter_trace_events",
    "iter_trace_events_legacy",
]

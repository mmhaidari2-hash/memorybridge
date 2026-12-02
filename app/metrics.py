"""Process-local operational metrics (Prometheus text exposition)."""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import Callable, Dict, List, Tuple


def _pool_gauge_lines() -> List[str]:
    """SQLAlchemy pool status gauges (Q4, hard test 1 Dec 2026).

    Pool saturation was invisible from outside until the service collapsed
    (``/metrics`` had only request counters). These gauges expose the live
    pool state so saturation is observable before it becomes errors.

    Only emitted when the active engine's pool exposes them — a QueuePool
    (PostgreSQL, and file-backed SQLite) does; the StaticPool /
    SingletonThreadPool used by the in-memory SQLite test engine does not,
    so tests simply see no pool gauges. A missing/unreadable engine also
    yields no lines rather than breaking ``/metrics``.
    """
    try:
        from app.database import engine
    except Exception:
        return []
    pool = engine.pool
    readings = []
    for attr, gauge in (
        ("size", "memorybridge_db_pool_size"),
        ("checkedin", "memorybridge_db_pool_checked_in"),
        ("checkedout", "memorybridge_db_pool_checked_out"),
        ("overflow", "memorybridge_db_pool_overflow"),
    ):
        method = getattr(pool, attr, None)
        if not callable(method):
            continue
        try:
            value = method()
        except Exception:
            continue
        if attr == "overflow":
            # QueuePool.overflow() is signed: checked_out - size, so it is
            # negative while the pool has spare capacity. The gauge reports
            # overflow connections actually in use (0 when idle), which is
            # the number an alert should fire on.
            value = max(0, value)
        readings.append((gauge, value))
    if not readings:
        return []
    lines = []
    for gauge, value in readings:
        lines.append(f"# HELP {gauge} SQLAlchemy connection pool status.")
        lines.append(f"# TYPE {gauge} gauge")
        lines.append(f"{gauge} {value}")
    return lines


class MetricsRegistry:
    # Audit-write-failure counter key. Seeded at 0 in __init__ (and
    # re-seeded by reset()) so the series is visible in /metrics from
    # boot, before the first failure — an alert on
    # memorybridge_audit_write_failures_total > 0 cannot be written
    # against a series that does not exist yet (F-R2 Low, polish
    # 1 Dec 2026). A 0 value still means "nothing permanently lost".
    _AUDIT_FAILURES_KEY: Tuple[str, Tuple[Tuple[str, str], ...]] = (
        "memorybridge_audit_write_failures_total",
        (),
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], float] = defaultdict(float)
        self._counters[self._AUDIT_FAILURES_KEY] = 0.0
        # Live gauges: name -> (callable returning the value, HELP text).
        # Callables are read at render time, so a gauge always reports the
        # current value without a write on every state change.
        self._gauges: Dict[str, Tuple[Callable[[], float], str]] = {}

    def incr(self, name: str, amount: float = 1.0, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._counters[key] += amount

    def register_gauge(self, name: str, fn: Callable[[], float], help_text: str) -> None:
        """Register a live gauge, read at render time. Re-registering the
        same name replaces the reader (safe across module reloads)."""
        with self._lock:
            self._gauges[name] = (fn, help_text)

    def reset(self) -> None:
        """Clear all counters (test/support use, mirroring
        ``rate_limiter.reset()``).

        Gauge registrations are kept: they are readers, not accumulated
        state. A test that deliberately creates counted audit losses
        calls this to restore the shared, process-global registry, so a
        later test can still assert its own scenario stays silent.
        The audit-failure counter is re-seeded at 0: the series stays
        visible in /metrics after a reset, and "silent" means a 0 value,
        not an absent series.
        """
        with self._lock:
            self._counters.clear()
            self._counters[self._AUDIT_FAILURES_KEY] = 0.0

    def render_prometheus(self) -> str:
        lines = [
            "# HELP memorybridge_requests_total Total authenticated API requests by action and outcome.",
            "# TYPE memorybridge_requests_total counter",
        ]
        with self._lock:
            items = sorted(self._counters.items(), key=lambda item: (item[0][0], item[0][1]))
            # Belt-and-braces for the 0-seed above: if a caller ever
            # clears the registry without re-seeding, render the series
            # at 0 rather than hiding it until the first failure.
            if not any(name == "memorybridge_audit_write_failures_total" for (name, _), _ in items):
                items.append((self._AUDIT_FAILURES_KEY, 0.0))
                items.sort(key=lambda item: (item[0][0], item[0][1]))
            lines.append(
                "# HELP memorybridge_audit_write_failures_total Audit rows permanently lost after retries (queue full, retry exhausted, or still queued when the shutdown drain timed out)."
            )
            lines.append("# TYPE memorybridge_audit_write_failures_total counter")
            for (name, label_items), value in items:
                if label_items:
                    label_str = ",".join(f'{k}="{v}"' for k, v in label_items)
                    lines.append(f"{name}{{{label_str}}} {value}")
                else:
                    lines.append(f"{name} {value}")
        with self._lock:
            gauges = sorted(self._gauges.items())
        for name, (fn, help_text) in gauges:
            try:
                value = fn()
            except Exception:
                continue
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} gauge")
            lines.append(f"{name} {value}")
        lines.extend(_pool_gauge_lines())
        lines.append("")
        return "\n".join(lines)


metrics = MetricsRegistry()

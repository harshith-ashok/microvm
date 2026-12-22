"""Read-only views of the service: the numbers for /metrics and for the dashboard.

Everything here reads the database. The only numbers kept in memory are the counters that the
database cannot know: refused requests and the reconciler's repairs. They restart at zero.
"""
import math
import time

STATES = ("pending", "starting", "running", "stopping", "stopped", "failed")


def percentile(values: list[float], p: float) -> float | None:
    """Nearest rank. p is 0-100. An empty list has no percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]


def boot_summary(samples: list[dict]) -> dict:
    """Boot time percentiles, and the percentiles of each phase that the driver reported."""
    times = [s["boot_ms"] for s in samples]
    phases: dict[str, list[float]] = {}
    for sample in samples:
        for name, ms in sample["phases"].items():
            phases.setdefault(name, []).append(ms)
    return {
        "count": len(times),
        "p50": percentile(times, 50), "p95": percentile(times, 95), "p99": percentile(times, 99),
        "max": max(times) if times else None,
        "phases": {name: {"p50": percentile(v, 50), "p95": percentile(v, 95)} for name, v in phases.items()},
    }


def dashboard_data(store, driver, counters, max_live: int, window: float = 3600.0) -> dict:
    """Everything that the dashboard shows, as one JSON document."""
    now = time.time()
    states = store.counts()
    occupied = sum(states.get(s, 0)
                   for s in ("pending", "starting", "running", "stopping"))
    return {
        "generated_at": now,
        "states": {s: states.get(s, 0) for s in STATES},
        "capacity": {"max_live": max_live, "occupied": occupied},
        "boot": boot_summary(store.boot_samples(1000)),
        "failures": {
            "window_seconds": window,
            "in_window": store.failure_counts(since=now - window),
            "all_time": store.failure_counts(),
            "recent": store.recent_failures(20),
        },
        "charges": store.charge_summary(),
        "driver": driver.stats() if hasattr(driver, "stats") else None,
        "counters": dict(counters),
    }


def _line(name: str, value, **labels) -> str:
    text = ",".join(f'{k}="{v}"' for k, v in labels.items())
    return f"{name}{{{text}}} {value}" if text else f"{name} {value}"


def prometheus(store, driver, counters, max_live: int) -> str:
    """The text format that Prometheus reads. Gauges for what is now, counters for what has happened."""
    data = dashboard_data(store, driver, counters, max_live)
    out: list[str] = []

    def metric(name: str, kind: str, help_text: str, lines: list[str]) -> None:
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} {kind}")
        out.extend(lines)

    metric("microvm_vms", "gauge", "VMs now, by state.",
           [_line("microvm_vms", n, state=s) for s, n in data["states"].items()])
    metric("microvm_capacity_max", "gauge", "The most VMs that may hold a slot (MAX_LIVE).",
           [_line("microvm_capacity_max", max_live)])
    metric("microvm_transitions_total", "counter", "Times a VM has entered a state.",
           [_line("microvm_transitions_total", n, to_state=s) for s, n in sorted(store.transition_counts().items())])
    metric("microvm_failures_total", "counter", "VMs that failed, by kind.",
           [_line("microvm_failures_total", n, kind=k) for k, n in sorted(data["failures"]["all_time"].items())])
    boot = data["boot"]
    metric("microvm_boot_ms", "gauge", "Boot time of the last 1000 boots, in milliseconds.",
           [_line("microvm_boot_ms", boot[key], quantile=q) for q, key in (("0.5", "p50"), ("0.95", "p95"), ("0.99", "p99"))
            if boot[key] is not None])
    metric("microvm_phase_ms", "gauge", "Median time of each boot phase, in milliseconds.",
           [_line("microvm_phase_ms", v["p50"], phase=name) for name, v in sorted(boot["phases"].items())])
    metric("microvm_charges_total", "counter", "VMs that have a charge.",
           [_line("microvm_charges_total", data["charges"]["charged_vms"])])
    metric("microvm_billed_seconds_total", "counter", "Seconds billed.",
           [_line("microvm_billed_seconds_total", data["charges"]["billed_seconds"])])
    metric("microvm_charge_micros_total", "counter", "Amount charged, in millionths of a unit.",
           [_line("microvm_charge_micros_total", data["charges"]["total_micros"])])
    metric("microvm_refused_total", "counter", "Requests refused with 503 since the service started.",
           [_line("microvm_refused_total", counters.get(k, 0), reason=k.removeprefix("refused_"))
            for k in ("refused_capacity", "refused_overloaded", "refused_exec_busy")])
    metric("microvm_reconciler_fixed_total", "counter", "Repairs by the reconciler since the service started.",
           [_line("microvm_reconciler_fixed_total", counters.get(k, 0), kind=k.removeprefix("reconciler_"))
            for k in ("reconciler_dead", "reconciler_stray")])
    if data["driver"]:
        metric("microvm_restore_queue_depth", "gauge", "Restores that wait for a slot.",
               [_line("microvm_restore_queue_depth", data["driver"]["restore_queue_depth"])])
        metric("microvm_restores_running", "gauge", "Restores that run now.",
               [_line("microvm_restores_running", data["driver"]["restores_running"])])
    return "\n".join(out) + "\n"

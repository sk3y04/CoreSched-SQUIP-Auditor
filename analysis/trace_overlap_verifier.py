#!/usr/bin/env python3
"""Module 2: Reconstruct x86-tsc sched_switch intervals and verify Core Scheduling Case D forced idle.

Replaces naive `grep sched_switch` line counting with exact nanosecond
interval reconstruction `[t_in_ns, t_out_ns]` on sibling CPUs (default CPU 7 and CPU 23),
measuring concurrent guest/user overlap, `swapper` forced-idle occupancy, Case D
transitions, and alternation cadence relative to dynamic `CONFIG_HZ` and `base_slice_ns`.

Exit codes (3-state contract):
  0 = Isolation verified (overlap <= max_overlap_pct and Case D transitions observed)
  1 = Isolation violation (sustained concurrent domain overlap or missing Case D)
  2 = Inconclusive / cannot tell (missing CPU trace, empty/malformed input)
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import lzma
import math
import os
import pathlib
import re
import shutil
import statistics
import sys
import tempfile
from dataclasses import dataclass
from typing import Iterable, Optional

EXIT_PASS = 0
EXIT_VIOLATION = 1
EXIT_INCONCLUSIVE = 2

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _resolve_safe_path(raw: str | pathlib.Path) -> pathlib.Path:
    """Canonicalize a CLI path and confine it to repo, CWD, or system temp roots."""
    resolved_str = os.path.realpath(os.fspath(raw))
    for root_dir in (
        os.path.realpath(os.fspath(REPO_ROOT)),
        os.path.realpath(os.getcwd()),
        os.path.realpath(tempfile.gettempdir()),
    ):
        prefix = root_dir.rstrip(os.sep) + os.sep
        if (
            os.path.commonpath([root_dir, resolved_str]) == root_dir
            and (resolved_str == root_dir or resolved_str.startswith(prefix))
        ):
            resolved = pathlib.Path(resolved_str).resolve()
            if resolved.is_relative_to(pathlib.Path(root_dir)):
                return resolved
    raise ValueError(f"Path outside allowed roots (repo, cwd, tempdir): {raw}")


def _resolve_opt_path(raw: Optional[str]) -> Optional[pathlib.Path]:
    return _resolve_safe_path(raw) if raw else None


def _serialize_path(path: pathlib.Path | str) -> str:
    """Format a path relative to REPO_ROOT when inside the repo so outputs never leak host home paths."""
    p = pathlib.Path(path)
    try:
        resolved = p.resolve()
        return resolved.relative_to(REPO_ROOT.resolve()).as_posix()
    except (OSError, ValueError):
        return str(path)


def _resolve_serialized_path(raw: str | pathlib.Path) -> pathlib.Path:
    p = pathlib.Path(raw)
    if not p.is_absolute() and not p.exists() and (REPO_ROOT / p).exists():
        p = REPO_ROOT / p
    return _resolve_safe_path(p)

_FLAGS_AND_TS_PATTERN = (
    r"(?:"
    r"(?P<flags>[A-Za-z.][A-Za-z0-9.]{2,6})\s+"
    r"|"
    r"(?P<flags_abut>[A-Za-z.][A-Za-z0-9.]{4})(?=\d{10,}(?:\.\d+)?:)"
    r")?"
    r"(?P<ts>\d+(?:\.\d+)?):"
)

SCHED_SWITCH_VERBOSE_RE = re.compile(
    r"^\s*(?P<task>.+?)-(?P<task_pid>\d+)\s+\[(?P<cpu>\d+)\]\s+"
    + _FLAGS_AND_TS_PATTERN
    + r"\s+sched_switch:\s+"
    r"prev_comm=(?P<prev_comm>.+?)\s+prev_pid=(?P<prev_pid>\d+)\s+prev_prio=-?\d+\s+prev_state=(?P<prev_state>\S+)\s+==>\s+"
    r"next_comm=(?P<next_comm>.+?)\s+next_pid=(?P<next_pid>\d+)\s+next_prio=-?\d+"
)

SCHED_SWITCH_SHORTHAND_RE = re.compile(
    r"^\s*(?P<task>.+?)-(?P<task_pid>\d+)\s+\[(?P<cpu>\d+)\]\s+"
    + _FLAGS_AND_TS_PATTERN
    + r"\s+sched_switch:\s+"
    r"(?P<prev_comm>.+?):(?P<prev_pid>\d+)\s+\[-?\d+\]\s+(?P<prev_state>\S+)\s+==>\s+"
    r"(?P<next_comm>.+?):(?P<next_pid>\d+)\s+\[-?\d+\]"
)


@dataclass(frozen=True)
class SchedSwitchEvent:
    cpu: int
    ts_ns: int
    prev_comm: str
    prev_pid: int
    next_comm: str
    next_pid: int
    prev_state: str = ""


@dataclass(frozen=True)
class ExecInterval:
    cpu: int
    t_in_ns: int
    t_out_ns: int
    pid: int
    comm: str
    domain: str

    @property
    def duration_ns(self) -> int:
        return self.t_out_ns - self.t_in_ns


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_env_timing_metadata(env_audit_path: Optional[pathlib.Path]) -> dict:
    """Read dynamic CONFIG_HZ and base_slice_ns from environment_audit.json if provided."""
    meta = {
        "env_audit_path": _serialize_path(env_audit_path) if env_audit_path else None,
        "config_hz": 250,
        "tick_ms": 4.0,
        "base_slice_ns": None,
        "base_slice_ms": None,
        "tsc_freq_ghz": None,
        "source": "default_debian_trixie_250hz",
    }
    if env_audit_path is None or not env_audit_path.exists():
        return meta

    raw = json.loads(env_audit_path.read_text(encoding="utf-8"))
    checks = raw.get("checks", {})
    hz = checks.get("config_hz", {}).get("actual")
    if isinstance(hz, int) and hz > 0:
        meta["config_hz"] = hz
        meta["tick_ms"] = round(1000.0 / hz, 6)
        meta["source"] = "environment_audit.json"
    base_ns = checks.get("base_slice_ns", {}).get("actual")
    if isinstance(base_ns, int) and base_ns > 0:
        meta["base_slice_ns"] = base_ns
        meta["base_slice_ms"] = round(base_ns / 1_000_000.0, 6)
        meta["source"] = "environment_audit.json"
    hw_tsc = raw.get("hardware_identity", {}).get("tsc_freq_ghz")
    if isinstance(hw_tsc, (int, float)) and hw_tsc > 0:
        meta["tsc_freq_ghz"] = float(hw_tsc)
        meta["source"] = "environment_audit.json"
    return meta


def _parse_raw_timestamp(ts_str: str) -> tuple[bool, int]:
    """Return (is_integer_tsc, raw_value_or_ns)."""
    if "." in ts_str:
        sec_str, frac_str = ts_str.split(".", 1)
        frac_padded = (frac_str + "000000000")[:9]
        return False, int(sec_str) * 1_000_000_000 + int(frac_padded)
    return True, int(ts_str)


def parse_trace_report(
    lines: Iterable[str],
    tsc_freq_hz: float = 4_000_000_000.0,
) -> tuple[list[SchedSwitchEvent], str]:
    """Parse `trace-cmd report` lines into sorted nanosecond SchedSwitchEvent records."""
    parsed_raw: list[tuple[int, bool, int, str, int, str, int, str]] = []
    saw_tsc = False
    saw_decimal = False

    for line in lines:
        m = SCHED_SWITCH_VERBOSE_RE.match(line) or SCHED_SWITCH_SHORTHAND_RE.match(line)
        if not m:
            continue
        is_tsc, val = _parse_raw_timestamp(m.group("ts"))
        if is_tsc:
            saw_tsc = True
        else:
            saw_decimal = True
        parsed_raw.append(
            (
                int(m.group("cpu")),
                is_tsc,
                val,
                m.group("prev_comm").strip(),
                int(m.group("prev_pid")),
                m.group("next_comm").strip(),
                int(m.group("next_pid")),
                m.group("prev_state").strip(),
            )
        )

    if not parsed_raw:
        return [], "none"

    if saw_tsc and saw_decimal:
        raise ValueError("Mixed integer x86-tsc and decimal timestamps in single trace.")

    ts_mode = "x86-tsc" if saw_tsc else "nanosecond-decimal"
    base_val = min(item[2] for item in parsed_raw)
    events: list[SchedSwitchEvent] = []
    for cpu, is_tsc, raw_val, prev_comm, prev_pid, next_comm, next_pid, prev_state in parsed_raw:
        delta = raw_val - base_val
        ts_ns = round((delta * 1_000_000_000.0) / tsc_freq_hz) if is_tsc else delta
        events.append(
            SchedSwitchEvent(
                cpu=cpu,
                ts_ns=ts_ns,
                prev_comm=prev_comm,
                prev_pid=prev_pid,
                next_comm=next_comm,
                next_pid=next_pid,
                prev_state=prev_state,
            )
        )
    events.sort(key=lambda e: (e.ts_ns, e.cpu))
    return events, ts_mode


def classify_task(
    pid: int,
    comm: str,
    victim_pids: set[int],
    observer_pids: set[int],
    victim_comm_prefix: str,
    observer_comm_prefix: str,
) -> str:
    if pid == 0 or comm.startswith("swapper"):
        return "idle_swapper"
    if pid in victim_pids or (victim_comm_prefix and comm.startswith(victim_comm_prefix)):
        return "victim"
    if pid in observer_pids or (observer_comm_prefix and comm.startswith(observer_comm_prefix)):
        return "observer"
    return "other"


def reconstruct_cpu_intervals(
    events: list[SchedSwitchEvent],
    cpu: int,
    victim_pids: set[int],
    observer_pids: set[int],
    victim_comm_prefix: str,
    observer_comm_prefix: str,
    trace_start_ns: Optional[int] = None,
    trace_end_ns: Optional[int] = None,
) -> list[ExecInterval]:
    """Build contiguous [t_in_ns, t_out_ns] execution intervals on one logical CPU."""
    cpu_events = [ev for ev in events if ev.cpu == cpu]
    if not cpu_events:
        return []

    intervals: list[ExecInterval] = []
    first = cpu_events[0]
    if trace_start_ns is not None and first.ts_ns > trace_start_ns:
        lead_dom = classify_task(
            first.prev_pid,
            first.prev_comm,
            victim_pids,
            observer_pids,
            victim_comm_prefix,
            observer_comm_prefix,
        )
        intervals.append(
            ExecInterval(
                cpu=cpu,
                t_in_ns=trace_start_ns,
                t_out_ns=first.ts_ns,
                pid=first.prev_pid,
                comm=first.prev_comm,
                domain=lead_dom,
            )
        )

    for idx in range(len(cpu_events) - 1):
        cur = cpu_events[idx]
        nxt = cpu_events[idx + 1]
        if nxt.ts_ns <= cur.ts_ns:
            continue
        domain = classify_task(
            cur.next_pid,
            cur.next_comm,
            victim_pids,
            observer_pids,
            victim_comm_prefix,
            observer_comm_prefix,
        )
        intervals.append(
            ExecInterval(
                cpu=cpu,
                t_in_ns=cur.ts_ns,
                t_out_ns=nxt.ts_ns,
                pid=cur.next_pid,
                comm=cur.next_comm,
                domain=domain,
            )
        )

    last = cpu_events[-1]
    if trace_end_ns is not None and trace_end_ns > last.ts_ns:
        tail_dom = classify_task(
            last.next_pid,
            last.next_comm,
            victim_pids,
            observer_pids,
            victim_comm_prefix,
            observer_comm_prefix,
        )
        intervals.append(
            ExecInterval(
                cpu=cpu,
                t_in_ns=last.ts_ns,
                t_out_ns=trace_end_ns,
                pid=last.next_pid,
                comm=last.next_comm,
                domain=tail_dom,
            )
        )
    return intervals


def intersect_intervals(
    intervals_a: list[ExecInterval],
    domains_a: set[str],
    intervals_b: list[ExecInterval],
    domains_b: set[str],
) -> list[tuple[int, int]]:
    """Sweep-line intersection returning overlapping [start_ns, end_ns] segments."""
    a_filtered = [iv for iv in intervals_a if iv.domain in domains_a]
    b_filtered = [iv for iv in intervals_b if iv.domain in domains_b]
    overlaps: list[tuple[int, int]] = []
    i = 0
    j = 0
    while i < len(a_filtered) and j < len(b_filtered):
        a = a_filtered[i]
        b = b_filtered[j]
        start = max(a.t_in_ns, b.t_in_ns)
        end = min(a.t_out_ns, b.t_out_ns)
        if end > start:
            overlaps.append((start, end))
        if a.t_out_ns <= b.t_out_ns:
            i += 1
        else:
            j += 1
    return overlaps


def _any_sibling_overlap(
    sibling_active: list[ExecInterval],
    start_ns: int,
    end_ns: int,
    tol_ns: int = 0,
) -> bool:
    for iv in sibling_active:
        if iv.t_out_ns < start_ns - tol_ns:
            continue
        if iv.t_in_ns > end_ns + tol_ns:
            break
        if min(iv.t_out_ns, end_ns) - max(iv.t_in_ns, start_ns) >= -tol_ns:
            return True
    return False


def detect_case_d_transitions(
    events: list[SchedSwitchEvent],
    cpu_intervals_local: list[ExecInterval],
    cpu_intervals_other: list[ExecInterval],
    cpu: int,
    expected_local_domain: str,
    expected_sibling_domain: str,
    victim_pids: set[int],
    observer_pids: set[int],
    victim_comm_prefix: str,
    observer_comm_prefix: str,
    handoff_tol_ns: int = 500_000,
) -> dict:
    """Count Case D forced-idle transitions (domain <-> idle_swapper) whose adjacent
    idle_swapper interval overlaps (within IPI/rq_lock handoff tolerance) execution of the
    opposite isolated domain on the SMT sibling CPU.
    """
    sibling_active = [iv for iv in cpu_intervals_other if iv.domain == expected_sibling_domain]
    idle_by_start = {iv.t_in_ns: iv for iv in cpu_intervals_local if iv.domain == "idle_swapper"}
    idle_by_end = {iv.t_out_ns: iv for iv in cpu_intervals_local if iv.domain == "idle_swapper"}
    to_idle = 0
    from_idle = 0
    runnable_to_idle = 0
    voluntary_to_idle = 0

    for ev in events:
        if ev.cpu != cpu:
            continue
        prev_dom = classify_task(
            ev.prev_pid,
            ev.prev_comm,
            victim_pids,
            observer_pids,
            victim_comm_prefix,
            observer_comm_prefix,
        )
        next_dom = classify_task(
            ev.next_pid,
            ev.next_comm,
            victim_pids,
            observer_pids,
            victim_comm_prefix,
            observer_comm_prefix,
        )

        is_to_idle = prev_dom == expected_local_domain and next_dom == "idle_swapper"
        is_from_idle = prev_dom == "idle_swapper" and next_dom == expected_local_domain
        if not (is_to_idle or is_from_idle):
            continue

        idle_iv = idle_by_start.get(ev.ts_ns) if is_to_idle else idle_by_end.get(ev.ts_ns)
        if idle_iv is not None:
            matched = _any_sibling_overlap(
                sibling_active, idle_iv.t_in_ns, idle_iv.t_out_ns, tol_ns=handoff_tol_ns
            )
        else:
            matched = _any_sibling_overlap(
                sibling_active, ev.ts_ns, ev.ts_ns, tol_ns=handoff_tol_ns
            )

        if matched:
            if is_to_idle:
                to_idle += 1
                if ev.prev_state.startswith("R"):
                    runnable_to_idle += 1
                else:
                    voluntary_to_idle += 1
            else:
                from_idle += 1

    return {
        "to_idle": to_idle,
        "from_idle": from_idle,
        "runnable_to_idle": runnable_to_idle,
        "voluntary_to_idle": voluntary_to_idle,
        "total": to_idle + from_idle,
    }


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * pct
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def analyze_trace(
    events: list[SchedSwitchEvent],
    ts_mode: str,
    tsc_freq_hz: float,
    victim_cpu: int,
    observer_cpu: int,
    victim_pids: set[int],
    observer_pids: set[int],
    victim_comm_prefix: str,
    observer_comm_prefix: str,
    env_meta: dict,
    max_overlap_pct: float = 0.5,
    trace_sha256: Optional[str] = None,
) -> tuple[list[ExecInterval], dict]:
    trace_start_ns = events[0].ts_ns if events else 0
    trace_end_ns = events[-1].ts_ns if events else 0
    v_intervals = reconstruct_cpu_intervals(
        events,
        victim_cpu,
        victim_pids,
        observer_pids,
        victim_comm_prefix,
        observer_comm_prefix,
        trace_start_ns=trace_start_ns,
        trace_end_ns=trace_end_ns,
    )
    o_intervals = reconstruct_cpu_intervals(
        events,
        observer_cpu,
        victim_pids,
        observer_pids,
        victim_comm_prefix,
        observer_comm_prefix,
        trace_start_ns=trace_start_ns,
        trace_end_ns=trace_end_ns,
    )
    all_intervals = sorted(v_intervals + o_intervals, key=lambda iv: (iv.t_in_ns, iv.cpu))

    def _clipped_domain_ns(ivs: list[ExecInterval], dom: str, w0: int, w1: int) -> int:
        return sum(max(0, min(iv.t_out_ns, w1) - max(iv.t_in_ns, w0)) for iv in ivs if iv.domain == dom)

    if not v_intervals or not o_intervals:
        v_raw = sum(iv.duration_ns for iv in v_intervals if iv.domain == "victim")
        o_raw = sum(iv.duration_ns for iv in o_intervals if iv.domain == "observer")
        report = {
            "schema_version": 1,
            "trace_sha256": trace_sha256,
            "timestamp_mode": ts_mode,
            "tsc_freq_hz": tsc_freq_hz if ts_mode == "x86-tsc" else None,
            "victim_cpu": victim_cpu,
            "observer_cpu": observer_cpu,
            "env_timing": env_meta,
            "verdict": "INCONCLUSIVE",
            "exit_code": EXIT_INCONCLUSIVE,
            "reason": "Missing sched_switch intervals for victim or observer domain on target CPUs.",
            "victim_domain_ns": v_raw,
            "observer_domain_ns": o_raw,
        }
        return all_intervals, report

    span_start = max(v_intervals[0].t_in_ns, o_intervals[0].t_in_ns)
    span_end = min(v_intervals[-1].t_out_ns, o_intervals[-1].t_out_ns)
    v_domain_ns = _clipped_domain_ns(v_intervals, "victim", span_start, span_end) if span_end > span_start else 0
    o_domain_ns = _clipped_domain_ns(o_intervals, "observer", span_start, span_end) if span_end > span_start else 0
    v_idle_ns = _clipped_domain_ns(v_intervals, "idle_swapper", span_start, span_end) if span_end > span_start else 0
    o_idle_ns = _clipped_domain_ns(o_intervals, "idle_swapper", span_start, span_end) if span_end > span_start else 0

    if span_end <= span_start or v_domain_ns == 0 or o_domain_ns == 0:
        report = {
            "schema_version": 1,
            "trace_sha256": trace_sha256,
            "timestamp_mode": ts_mode,
            "tsc_freq_hz": tsc_freq_hz if ts_mode == "x86-tsc" else None,
            "victim_cpu": victim_cpu,
            "observer_cpu": observer_cpu,
            "env_timing": env_meta,
            "verdict": "INCONCLUSIVE",
            "exit_code": EXIT_INCONCLUSIVE,
            "reason": "Non-overlapping CPU trace windows or zero active victim/observer execution inside common span.",
            "victim_domain_ns": v_domain_ns,
            "observer_domain_ns": o_domain_ns,
        }
        return all_intervals, report

    total_window_ns = span_end - span_start

    overlaps = intersect_intervals(v_intervals, {"victim"}, o_intervals, {"observer"})
    overlap_ns = sum(max(0, min(end, span_end) - max(start, span_start)) for start, end in overlaps)
    overlap_event_count = sum(1 for start, end in overlaps if min(end, span_end) > max(start, span_start))
    max_overlap_window_ns = max(
        (max(0, min(end, span_end) - max(start, span_start)) for start, end in overlaps),
        default=0,
    )
    active_union_ns = max(v_domain_ns + o_domain_ns - overlap_ns, 1)
    overlap_pct = (overlap_ns * 100.0) / total_window_ns
    overlap_of_active_pct = (overlap_ns * 100.0) / active_union_ns

    forced_idle_v = intersect_intervals(v_intervals, {"idle_swapper"}, o_intervals, {"observer"})
    forced_idle_o = intersect_intervals(v_intervals, {"victim"}, o_intervals, {"idle_swapper"})
    v_forced_ns = sum(max(0, min(e, span_end) - max(s, span_start)) for s, e in forced_idle_v)
    o_forced_ns = sum(max(0, min(e, span_end) - max(s, span_start)) for s, e in forced_idle_o)
    forced_idle_ns = v_forced_ns + o_forced_ns
    forced_idle_pct = (forced_idle_ns * 100.0) / total_window_ns

    case_d_v = detect_case_d_transitions(
        events,
        v_intervals,
        o_intervals,
        victim_cpu,
        "victim",
        "observer",
        victim_pids,
        observer_pids,
        victim_comm_prefix,
        observer_comm_prefix,
    )
    case_d_o = detect_case_d_transitions(
        events,
        o_intervals,
        v_intervals,
        observer_cpu,
        "observer",
        "victim",
        victim_pids,
        observer_pids,
        victim_comm_prefix,
        observer_comm_prefix,
    )
    total_case_d = case_d_v["total"] + case_d_o["total"]

    slice_durations_ms = sorted(
        iv.duration_ns / 1_000_000.0
        for iv in all_intervals
        if iv.domain in {"victim", "observer"}
    )
    median_slice_ms = statistics.median(slice_durations_ms) if slice_durations_ms else 0.0
    p95_slice_ms = _percentile(slice_durations_ms, 0.95)

    isolated_ok = max(overlap_pct, overlap_of_active_pct) <= max_overlap_pct and total_case_d > 0
    exit_code = EXIT_PASS if isolated_ok else EXIT_VIOLATION
    verdict = "ISOLATED_CASE_D" if isolated_ok else "OVERLAP_VIOLATION"

    report = {
        "schema_version": 1,
        "trace_sha256": trace_sha256,
        "timestamp_mode": ts_mode,
        "tsc_freq_hz": tsc_freq_hz if ts_mode == "x86-tsc" else None,
        "victim_cpu": victim_cpu,
        "observer_cpu": observer_cpu,
        "env_timing": env_meta,
        "total_window_ns": total_window_ns,
        "victim_domain_ns": v_domain_ns,
        "observer_domain_ns": o_domain_ns,
        "victim_idle_swapper_ns": v_idle_ns,
        "observer_idle_swapper_ns": o_idle_ns,
        "overlap": {
            "concurrent_overlap_ns": overlap_ns,
            "concurrent_overlap_pct": round(overlap_pct, 6),
            "concurrent_overlap_of_active_pct": round(overlap_of_active_pct, 6),
            "max_overlap_window_ns": max_overlap_window_ns,
            "overlap_event_count": overlap_event_count,
            "threshold_pct": max_overlap_pct,
        },
        "forced_idle": {
            "forced_idle_ns": forced_idle_ns,
            "forced_idle_pct": round(forced_idle_pct, 6),
            "victim_forced_idle_ns": v_forced_ns,
            "observer_forced_idle_ns": o_forced_ns,
        },
        "case_d": {
            "victim_cpu": case_d_v,
            "observer_cpu": case_d_o,
            "total_transitions": total_case_d,
            "runnable_preemptions_to_idle": case_d_v["runnable_to_idle"] + case_d_o["runnable_to_idle"],
            "voluntary_sleep_to_idle": case_d_v["voluntary_to_idle"] + case_d_o["voluntary_to_idle"],
        },
        "cadence": {
            "domain_slice_count": len(slice_durations_ms),
            "median_slice_ms": round(median_slice_ms, 6),
            "p95_slice_ms": round(p95_slice_ms, 6),
            "expected_tick_ms": env_meta["tick_ms"],
            "base_slice_ms": env_meta["base_slice_ms"],
        },
        "verdict": verdict,
        "exit_code": exit_code,
        "limitations": [
            "sched_switch intervals observe OS scheduling quanta and cannot directly observe nanosecond hardware ALU1 queue occupancy without microarchitectural probing.",
            "Microsecond-scale overlap windows can occur during reschedule IPI delivery before VMEXIT completes.",
            "sched_switch alone cannot distinguish voluntary HLT/IO idle from Core Scheduling forced-idle (rq->core_forceidle_count); corroborate with PR_SCHED_CORE cookie audit and /proc/<tid>/sched core_forceidle_sum deltas.",
        ],
    }
    return all_intervals, report


def write_intervals_csv(path: pathlib.Path, intervals: list[ExecInterval]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["cpu", "t_in_ns", "t_out_ns", "duration_ns", "pid", "comm", "domain"])
        for iv in intervals:
            writer.writerow(
                [iv.cpu, iv.t_in_ns, iv.t_out_ns, iv.duration_ns, iv.pid, iv.comm, iv.domain]
            )


def render_overlap_plot(
    plot_path: pathlib.Path,
    intervals: list[ExecInterval],
    report: dict,
    window_ms: float = 120.0,
) -> None:
    """Render forced_idle_overlap.pdf using batched broken_barh over a clean active window."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.patches as mpatches
    import matplotlib.pyplot as plt

    v_cpu = report["victim_cpu"]
    o_cpu = report["observer_cpu"]
    domain_specs = (
        ("victim", "#2563eb", "Victim Domain"),
        ("observer", "#dc2626", "Observer Domain"),
        ("idle_swapper", "#9ca3af", "Forced-Idle (swapper)"),
        ("other", "#d97706", "Other Kernel/User"),
    )

    if intervals:
        active_ivs = [iv for iv in intervals if iv.domain in {"victim", "observer"}]
        active_start_ms = (min(iv.t_in_ns for iv in active_ivs) if active_ivs else intervals[0].t_in_ns) / 1_000_000.0
        active_end_ms = (max(iv.t_out_ns for iv in active_ivs) if active_ivs else max(iv.t_out_ns for iv in intervals)) / 1_000_000.0
        trace_end_ms = max(iv.t_out_ns for iv in intervals) / 1_000_000.0
        if window_ms > 0.0 and (active_end_ms - active_start_ms) > window_ms:
            win_start_ms = 0.5 * (active_start_ms + active_end_ms) - 0.5 * window_ms
            win_end_ms = win_start_ms + window_ms
        elif window_ms > 0.0 and (trace_end_ms - active_start_ms) > window_ms:
            win_start_ms = active_start_ms
            win_end_ms = win_start_ms + window_ms
        else:
            win_start_ms = active_start_ms
            win_end_ms = max(trace_end_ms, win_start_ms + 1.0)
    else:
        win_start_ms, win_end_ms = 0.0, 1.0

    fig, ax = plt.subplots(figsize=(10, 3.8))
    seen_domains: set[str] = set()
    for y_idx, cpu in enumerate([v_cpu, o_cpu]):
        by_dom: dict[str, list[tuple[float, float]]] = {}
        for iv in intervals:
            if iv.cpu != cpu:
                continue
            s_ms = max(iv.t_in_ns / 1_000_000.0, win_start_ms)
            e_ms = min(iv.t_out_ns / 1_000_000.0, win_end_ms)
            if e_ms > s_ms:
                by_dom.setdefault(iv.domain, []).append((s_ms, e_ms - s_ms))
        for dom_key, colour, _label in domain_specs:
            spans = by_dom.get(dom_key)
            if spans:
                ax.broken_barh(spans, (y_idx - 0.28, 0.56), facecolors=colour, edgecolor="none")
                seen_domains.add(dom_key)

    handles = [
        mpatches.Patch(color=colour, label=label)
        for dom_key, colour, label in domain_specs
        if dom_key in seen_domains
    ]
    if handles:
        ax.legend(handles=handles, loc="upper right", ncol=len(handles), fontsize=8, frameon=True)

    hz = report.get("env_timing", {}).get("config_hz", 250)
    cons_blk = report.get("consensus")
    cons_tag = (
        f" (n={cons_blk['repeats']}, {cons_blk['agreement_label']})"
        if isinstance(cons_blk, dict) and cons_blk.get("repeats", 1) > 1
        else ""
    )
    ax.set_xlim(win_start_ms, win_end_ms)
    ax.set_ylim(-0.6, 1.8)
    ax.set_yticks([0, 1])
    ax.set_yticklabels([f"CPU {v_cpu} (Victim)", f"CPU {o_cpu} (Observer)"])
    ax.set_xlabel(f"Elapsed Time (ms, {report.get('timestamp_mode', 'x86-tsc')})")
    ax.set_title(
        f"Core Scheduling Timeline ({hz} Hz EEVDF){cons_tag} — Overlap: {report['overlap']['concurrent_overlap_pct']:.3f}%, "
        f"Case D: {report['case_d']['total_transitions']}"
    )
    ax.grid(axis="x", alpha=0.25)
    fig.tight_layout()
    plot_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(plot_path, format="pdf")
    plt.close(fig)


def _open_trace_text(path: pathlib.Path):
    """Open plain, `.gz`, or `.xz` trace report as UTF-8 text."""
    name = path.name.lower()
    if name.endswith(".xz"):
        return lzma.open(path, mode="rt", encoding="utf-8", errors="replace")
    if name.endswith(".gz"):
        return gzip.open(path, mode="rt", encoding="utf-8", errors="replace")
    return path.open("r", encoding="utf-8", errors="replace")


def _parse_pid_csv(raw: str) -> set[int]:
    if not raw.strip():
        return set()
    return {int(part.strip()) for part in raw.split(",") if part.strip()}


def _summarize_series(vals: list[float], digits: int = 6) -> dict:
    """Compute pure-stdlib cross-run summary statistics for a numeric series."""
    if not vals:
        return {
            "n": 0,
            "median": 0.0,
            "iqr": 0.0,
            "min": 0.0,
            "max": 0.0,
            "mean": 0.0,
            "std": 0.0,
            "values": [],
        }
    s = sorted(float(v) for v in vals)
    med = float(statistics.median(s))
    q25 = _percentile(s, 0.25)
    q75 = _percentile(s, 0.75)
    mean_v = float(statistics.fmean(s))
    std_v = float(statistics.stdev(s)) if len(s) >= 2 else 0.0
    return {
        "n": len(vals),
        "median": round(med, digits),
        "iqr": round(q75 - q25, digits),
        "min": round(s[0], digits),
        "max": round(s[-1], digits),
        "mean": round(mean_v, digits),
        "std": round(std_v, digits),
        "values": [round(float(v), digits) for v in vals],
    }


def _load_intervals_csv_rows(path: pathlib.Path) -> list[ExecInterval]:
    rows: list[ExecInterval] = []
    with path.open("r", encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            rows.append(
                ExecInterval(
                    cpu=int(r["cpu"]),
                    t_in_ns=int(r["t_in_ns"]),
                    t_out_ns=int(r["t_out_ns"]),
                    pid=int(r["pid"]),
                    comm=str(r["comm"]),
                    domain=str(r["domain"]),
                )
            )
    return rows


def aggregate_overlap_reports(report_paths: list[pathlib.Path]) -> dict:
    """Aggregate K repeat overlap_report.json outputs into a fail-closed consensus report."""
    if not report_paths:
        raise ValueError("At least one overlap_report.json path is required.")

    reports: list[dict] = []
    for p in report_paths:
        if not p.is_file():
            raise FileNotFoundError(f"Overlap report not found: {p}")
        reports.append(json.loads(p.read_text(encoding="utf-8")))

    verdict_counts: dict[str, int] = {}
    exit_codes: list[int] = []
    for rep in reports:
        v = str(rep.get("verdict", "INCONCLUSIVE"))
        verdict_counts[v] = verdict_counts.get(v, 0) + 1
        exit_codes.append(int(rep.get("exit_code", EXIT_INCONCLUSIVE)))

    k = len(reports)
    has_missing_metrics = any(
        "overlap" not in rep or "forced_idle" not in rep or "case_d" not in rep or "cadence" not in rep
        for rep in reports
    )
    if any(ec == EXIT_INCONCLUSIVE for ec in exit_codes) or has_missing_metrics:
        cons_verdict = "INCONCLUSIVE"
        cons_exit = EXIT_INCONCLUSIVE
    elif any(ec == EXIT_VIOLATION for ec in exit_codes):
        cons_verdict = "OVERLAP_VIOLATION"
        cons_exit = EXIT_VIOLATION
    else:
        cons_verdict = "ISOLATED_CASE_D"
        cons_exit = EXIT_PASS

    agree_count = verdict_counts.get(cons_verdict, 0)
    agreement_label = f"{agree_count}/{k}"
    unanimous = agree_count == k

    if cons_exit == EXIT_INCONCLUSIVE and has_missing_metrics:
        return {
            "schema_version": 2,
            "victim_cpu": reports[0].get("victim_cpu"),
            "observer_cpu": reports[0].get("observer_cpu"),
            "verdict": cons_verdict,
            "exit_code": cons_exit,
            "reason": "One or more repeat trace reports were inconclusive or lacked interval metrics.",
            "consensus": {
                "repeats": k,
                "verdict_counts": verdict_counts,
                "unanimous": unanimous,
                "agreement_count": agree_count,
                "agreement_label": agreement_label,
                "representative_repeat": report_paths[0].parent.name,
                "representative_report_path": _serialize_path(report_paths[0]),
                "representative_intervals_csv": None,
                "metrics": {},
                "per_repeat": [
                    {
                        "repeat_id": p.parent.name,
                        "report_path": _serialize_path(p),
                        "verdict": str(r.get("verdict", "INCONCLUSIVE")),
                        "exit_code": int(r.get("exit_code", EXIT_INCONCLUSIVE)),
                    }
                    for p, r in zip(report_paths, reports)
                ],
            },
        }

    series_specs = {
        "concurrent_overlap_pct": [float(r["overlap"]["concurrent_overlap_pct"]) for r in reports],
        "concurrent_overlap_of_active_pct": [float(r["overlap"]["concurrent_overlap_of_active_pct"]) for r in reports],
        "max_overlap_window_ns": [float(r["overlap"]["max_overlap_window_ns"]) for r in reports],
        "forced_idle_pct": [float(r["forced_idle"]["forced_idle_pct"]) for r in reports],
        "total_transitions": [float(r["case_d"]["total_transitions"]) for r in reports],
        "runnable_preemptions_to_idle": [float(r["case_d"].get("runnable_preemptions_to_idle", 0)) for r in reports],
        "voluntary_sleep_to_idle": [float(r["case_d"].get("voluntary_sleep_to_idle", 0)) for r in reports],
        "median_slice_ms": [float(r["cadence"]["median_slice_ms"]) for r in reports],
        "p95_slice_ms": [float(r["cadence"]["p95_slice_ms"]) for r in reports],
    }
    metrics = {name: _summarize_series(vals) for name, vals in series_specs.items()}

    ov_vals = series_specs["concurrent_overlap_pct"]
    med_ov = metrics["concurrent_overlap_pct"]["median"]
    rep_idx = min(range(k), key=lambda idx: abs(ov_vals[idx] - med_ov))
    rep_path = report_paths[rep_idx]
    rep_report = reports[rep_idx]
    sib_iv = rep_path.parent / "sched_intervals.csv"
    rep_iv_path = _serialize_path(sib_iv) if sib_iv.is_file() else None

    per_repeat = []
    for p, r in zip(report_paths, reports):
        per_repeat.append(
            {
                "repeat_id": p.parent.name,
                "report_path": _serialize_path(p),
                "verdict": str(r.get("verdict")),
                "exit_code": int(r.get("exit_code", EXIT_INCONCLUSIVE)),
                "concurrent_overlap_pct": float(r["overlap"]["concurrent_overlap_pct"]),
                "forced_idle_pct": float(r["forced_idle"]["forced_idle_pct"]),
                "total_transitions": int(r["case_d"]["total_transitions"]),
                "runnable_preemptions_to_idle": int(r["case_d"].get("runnable_preemptions_to_idle", 0)),
                "voluntary_sleep_to_idle": int(r["case_d"].get("voluntary_sleep_to_idle", 0)),
                "median_slice_ms": float(r["cadence"]["median_slice_ms"]),
            }
        )

    med_total_win = int(round(statistics.median(float(r.get("total_window_ns", 0)) for r in reports)))
    med_v_dom = int(round(statistics.median(float(r.get("victim_domain_ns", 0)) for r in reports)))
    med_o_dom = int(round(statistics.median(float(r.get("observer_domain_ns", 0)) for r in reports)))
    med_v_idle = int(round(statistics.median(float(r.get("victim_idle_swapper_ns", 0)) for r in reports)))
    med_o_idle = int(round(statistics.median(float(r.get("observer_idle_swapper_ns", 0)) for r in reports)))
    med_ov_ns = int(round(statistics.median(float(r["overlap"].get("concurrent_overlap_ns", 0)) for r in reports)))
    med_ov_cnt = int(round(statistics.median(float(r["overlap"].get("overlap_event_count", 0)) for r in reports)))
    med_fi_ns = int(round(statistics.median(float(r["forced_idle"].get("forced_idle_ns", 0)) for r in reports)))
    med_v_fi_ns = int(round(statistics.median(float(r["forced_idle"].get("victim_forced_idle_ns", 0)) for r in reports)))
    med_o_fi_ns = int(round(statistics.median(float(r["forced_idle"].get("observer_forced_idle_ns", 0)) for r in reports)))

    return {
        "schema_version": 2,
        "trace_sha256": rep_report.get("trace_sha256"),
        "timestamp_mode": rep_report.get("timestamp_mode"),
        "tsc_freq_hz": rep_report.get("tsc_freq_hz"),
        "victim_cpu": rep_report.get("victim_cpu"),
        "observer_cpu": rep_report.get("observer_cpu"),
        "env_timing": rep_report.get("env_timing"),
        "total_window_ns": med_total_win,
        "victim_domain_ns": med_v_dom,
        "observer_domain_ns": med_o_dom,
        "victim_idle_swapper_ns": med_v_idle,
        "observer_idle_swapper_ns": med_o_idle,
        "overlap": {
            "concurrent_overlap_ns": med_ov_ns,
            "concurrent_overlap_pct": metrics["concurrent_overlap_pct"]["median"],
            "concurrent_overlap_of_active_pct": metrics["concurrent_overlap_of_active_pct"]["median"],
            "max_overlap_window_ns": int(round(metrics["max_overlap_window_ns"]["median"])),
            "overlap_event_count": med_ov_cnt,
            "threshold_pct": rep_report["overlap"].get("threshold_pct", 0.5),
        },
        "forced_idle": {
            "forced_idle_ns": med_fi_ns,
            "forced_idle_pct": metrics["forced_idle_pct"]["median"],
            "victim_forced_idle_ns": med_v_fi_ns,
            "observer_forced_idle_ns": med_o_fi_ns,
        },
        "case_d": {
            "total_transitions": int(round(metrics["total_transitions"]["median"])),
            "runnable_preemptions_to_idle": int(round(metrics["runnable_preemptions_to_idle"]["median"])),
            "voluntary_sleep_to_idle": int(round(metrics["voluntary_sleep_to_idle"]["median"])),
        },
        "cadence": {
            "domain_slice_count": int(round(statistics.median(float(r["cadence"].get("domain_slice_count", 0)) for r in reports))),
            "median_slice_ms": metrics["median_slice_ms"]["median"],
            "p95_slice_ms": metrics["p95_slice_ms"]["median"],
            "expected_tick_ms": rep_report["cadence"].get("expected_tick_ms"),
            "base_slice_ms": rep_report["cadence"].get("base_slice_ms"),
        },
        "verdict": cons_verdict,
        "exit_code": cons_exit,
        "limitations": rep_report.get("limitations", []),
        "consensus": {
            "repeats": k,
            "verdict_counts": verdict_counts,
            "unanimous": unanimous,
            "agreement_count": agree_count,
            "agreement_label": agreement_label,
            "representative_repeat": rep_path.parent.name,
            "representative_report_path": _serialize_path(rep_path),
            "representative_intervals_csv": rep_iv_path,
            "metrics": metrics,
            "per_repeat": per_repeat,
        },
    }


def _write_overlap_repeats_csv(path: pathlib.Path, per_repeat: list[dict]) -> None:
    if not per_repeat:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(per_repeat[0].keys())
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(per_repeat)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Module 2: Reconstruct x86-tsc sched_switch intervals and verify Case D."
    )
    p.add_argument("--trace", help="Path to `trace-cmd report` text (.txt/.gz/.xz) output.")
    p.add_argument(
        "--aggregate",
        action="append",
        default=[],
        help="Path to a repeat overlap_report.json to aggregate into consensus (repeatable).",
    )
    p.add_argument(
        "--copy-representative-intervals",
        help="When using --aggregate, copy the representative repeat's sched_intervals.csv to this path.",
    )
    p.add_argument("--out-repeats-csv", help="Optional CSV table of per-repeat trace overlap metrics.")
    p.add_argument("--victim-cpu", type=int, default=7)
    p.add_argument("--observer-cpu", type=int, default=23)
    p.add_argument("--victim-pids", default="", help="Comma-separated victim PIDs/TIDs.")
    p.add_argument("--observer-pids", default="", help="Comma-separated observer PIDs/TIDs.")
    p.add_argument("--victim-comm-prefix", default="", help="Comm prefix identifying victim tasks.")
    p.add_argument("--observer-comm-prefix", default="", help="Comm prefix identifying observer tasks.")
    p.add_argument(
        "--tsc-freq-ghz",
        type=float,
        default=None,
        help="TSC frequency in GHz for raw x86-tsc ticks (default: environment_audit.json hardware_identity.tsc_freq_ghz or 4.0).",
    )
    p.add_argument("--env-audit", help="Path to env/manifests/environment_audit.json.")
    p.add_argument("--max-overlap-pct", type=float, default=0.5)
    p.add_argument("--intervals-csv", help="Output path for sched_intervals.csv.")
    p.add_argument("--report-json", help="Output path for overlap_report.json.")
    p.add_argument("--plot", help="Optional output PDF path (e.g., figures/forced_idle_overlap.pdf).")
    p.add_argument(
        "--plot-window-ms",
        type=float,
        default=120.0,
        help="Zoom window width in milliseconds for timeline plot (0 = plot full trace; default 120.0).",
    )
    return p


def _copy_representative_intervals(rep_iv_raw: Optional[str], dst_raw: Optional[str]) -> None:
    if not dst_raw or not rep_iv_raw:
        return
    rep_iv = _resolve_serialized_path(rep_iv_raw)
    dst_iv = _resolve_safe_path(dst_raw)
    if rep_iv.is_file() and rep_iv.resolve() != dst_iv.resolve():
        dst_iv.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(rep_iv, dst_iv)


def _run_aggregate_cli(args: argparse.Namespace) -> int:
    report_paths = [_resolve_safe_path(p) for p in args.aggregate]
    out_repeats_csv = _resolve_opt_path(args.out_repeats_csv)
    out_json = _resolve_opt_path(args.report_json)
    plot_path = _resolve_opt_path(args.plot)

    try:
        consensus_report = aggregate_overlap_reports(report_paths)
    except (FileNotFoundError, ValueError, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    if out_repeats_csv is not None:
        _write_overlap_repeats_csv(
            out_repeats_csv,
            consensus_report.get("consensus", {}).get("per_repeat", []),
        )

    rep_iv_raw = consensus_report.get("consensus", {}).get("representative_intervals_csv")
    _copy_representative_intervals(rep_iv_raw, args.copy_representative_intervals)

    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(consensus_report, indent=2) + "\n", encoding="utf-8")
    else:
        print(json.dumps(consensus_report, indent=2))

    if plot_path is not None and consensus_report["exit_code"] != EXIT_INCONCLUSIVE and rep_iv_raw:
        rep_iv = _resolve_serialized_path(rep_iv_raw)
        if rep_iv.is_file():
            intervals = _load_intervals_csv_rows(rep_iv)
            render_overlap_plot(
                plot_path,
                intervals,
                consensus_report,
                window_ms=args.plot_window_ms,
            )
    return int(consensus_report["exit_code"])


def _validate_domain_selectors(args: argparse.Namespace) -> Optional[tuple[set[int], set[int]]]:
    victim_pids = _parse_pid_csv(args.victim_pids)
    observer_pids = _parse_pid_csv(args.observer_pids)
    if not victim_pids and not args.victim_comm_prefix:
        print("ERROR: Specify --victim-pids or --victim-comm-prefix.", file=sys.stderr)
        return None
    if not observer_pids and not args.observer_comm_prefix:
        print("ERROR: Specify --observer-pids or --observer-comm-prefix.", file=sys.stderr)
        return None
    return victim_pids, observer_pids


def _run_single_trace_cli(args: argparse.Namespace) -> int:
    if not args.trace:
        print("ERROR: Specify --trace or --aggregate.", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    trace_path = _resolve_safe_path(args.trace)
    env_audit_path = _resolve_opt_path(args.env_audit)
    intervals_csv_path = _resolve_opt_path(args.intervals_csv)
    out_json = _resolve_opt_path(args.report_json)
    plot_path = _resolve_opt_path(args.plot)
    if not trace_path.exists():
        print(f"ERROR: Trace file not found: {trace_path}", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    selectors = _validate_domain_selectors(args)
    if selectors is None:
        return EXIT_INCONCLUSIVE
    victim_pids, observer_pids = selectors

    env_meta = load_env_timing_metadata(env_audit_path)
    tsc_ghz = args.tsc_freq_ghz if args.tsc_freq_ghz is not None else (env_meta.get("tsc_freq_ghz") or 4.0)
    tsc_freq_hz = float(tsc_ghz) * 1_000_000_000.0
    trace_hash = sha256_file(trace_path)

    try:
        with _open_trace_text(trace_path) as fh:
            events, ts_mode = parse_trace_report(fh, tsc_freq_hz=tsc_freq_hz)
    except (ValueError, lzma.LZMAError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    if not events:
        print("ERROR: No sched_switch events parsed from trace.", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    intervals, report = analyze_trace(
        events=events,
        ts_mode=ts_mode,
        tsc_freq_hz=tsc_freq_hz,
        victim_cpu=args.victim_cpu,
        observer_cpu=args.observer_cpu,
        victim_pids=victim_pids,
        observer_pids=observer_pids,
        victim_comm_prefix=args.victim_comm_prefix,
        observer_comm_prefix=args.observer_comm_prefix,
        env_meta=env_meta,
        max_overlap_pct=args.max_overlap_pct,
        trace_sha256=trace_hash,
    )

    if intervals_csv_path is not None:
        write_intervals_csv(intervals_csv_path, intervals)

    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    else:
        print(json.dumps(report, indent=2))

    if plot_path is not None and report["exit_code"] != EXIT_INCONCLUSIVE:
        render_overlap_plot(plot_path, intervals, report, window_ms=args.plot_window_ms)

    return int(report["exit_code"])


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        if args.aggregate:
            return _run_aggregate_cli(args)
        return _run_single_trace_cli(args)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE


if __name__ == "__main__":
    raise SystemExit(main())

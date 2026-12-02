"""Unit and synthetic trace tests for Module 2 (analysis/trace_overlap_verifier.py)."""

import csv
import json
import os
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "analysis"))

import trace_overlap_verifier as tov  # noqa: E402


def _make_tsc_line(cpu: int, tsc: int, prev_comm: str, prev_pid: int, next_comm: str, next_pid: int) -> str:
    return (
        f"  {prev_comm}-{prev_pid} [{cpu:03d}] {tsc}: sched_switch: "
        f"prev_comm={prev_comm} prev_pid={prev_pid} prev_prio=120 prev_state=S ==> "
        f"next_comm={next_comm} next_pid={next_pid} next_prio=120\n"
    )


class TestTraceOverlapVerifier(unittest.TestCase):
    def test_case_d_distinct_cookies_passes_with_zero_overlap(self) -> None:
        """Alternating 4.00 ms slices on CPU 7 & 23 with swapper idle yield 0% overlap and exit 0."""
        freq_hz = 4_000_000_000  # 4 ticks/ns -> 4 ms = 16_000_000 ticks
        step = 16_000_000
        lines = []
        t = 1_000_000_000
        for cycle in range(5):
            # Slice A: CPU 7 runs victim, CPU 23 forced idle (swapper/23)
            lines.append(_make_tsc_line(7, t, "swapper/7", 0, "CPU 0/KVM", 101))
            lines.append(_make_tsc_line(23, t, "CPU 0/KVM", 202, "swapper/23", 0))
            t += step
            # Slice B: CPU 7 forced idle (swapper/7), CPU 23 runs observer
            lines.append(_make_tsc_line(7, t, "CPU 0/KVM", 101, "swapper/7", 0))
            lines.append(_make_tsc_line(23, t, "swapper/23", 0, "CPU 0/KVM", 202))
            t += step
        # Close final intervals
        lines.append(_make_tsc_line(7, t, "swapper/7", 0, "kworker/7:0", 12))
        lines.append(_make_tsc_line(23, t, "CPU 0/KVM", 202, "swapper/23", 0))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            trace_file = tmp_dir / "case_d.txt"
            trace_file.write_text("".join(lines), encoding="utf-8")
            env_file = tmp_dir / "environment_audit.json"
            env_file.write_text(
                json.dumps(
                    {
                        "checks": {
                            "config_hz": {"passed": True, "actual": 250},
                            "base_slice_ns": {"passed": True, "actual": 2800000},
                        }
                    }
                ),
                encoding="utf-8",
            )
            csv_out = tmp_dir / "sched_intervals.csv"
            json_out = tmp_dir / "overlap_report.json"

            rc = tov.main(
                [
                    "--trace",
                    str(trace_file),
                    "--victim-pids",
                    "101",
                    "--observer-pids",
                    "202",
                    "--tsc-freq-ghz",
                    "4.0",
                    "--env-audit",
                    str(env_file),
                    "--intervals-csv",
                    str(csv_out),
                    "--report-json",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            report = json.loads(json_out.read_text())
            self.assertEqual(report["verdict"], "ISOLATED_CASE_D")
            self.assertEqual(report["timestamp_mode"], "x86-tsc")
            self.assertEqual(report["overlap"]["concurrent_overlap_ns"], 0)
            self.assertGreaterEqual(report["case_d"]["total_transitions"], 8)
            self.assertGreater(report["forced_idle"]["forced_idle_pct"], 80.0)
            self.assertEqual(report["env_timing"]["config_hz"], 250)
            self.assertEqual(report["env_timing"]["base_slice_ns"], 2800000)
            self.assertAlmostEqual(report["cadence"]["median_slice_ms"], 4.0, places=3)

            with csv_out.open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertGreaterEqual(len(rows), 10)

    def test_microsecond_ipi_delivery_window_stays_below_threshold(self) -> None:
        """A 2 us IPI transition overlap across a 40 ms run (0.005%) still passes."""
        # 4 GHz TSC: 1 us = 4_000 ticks, 4 ms = 16_000_000 ticks
        t = 5_000_000_000
        lines = [
            _make_tsc_line(7, t, "swapper/7", 0, "victim", 101),
            _make_tsc_line(23, t, "observer", 202, "swapper/23", 0),
            # CPU 23 wakes 2 us early before CPU 7 finishes its slice
            _make_tsc_line(23, t + 16_000_000 - 8_000, "swapper/23", 0, "observer", 202),
            _make_tsc_line(7, t + 16_000_000, "victim", 101, "swapper/7", 0),
            _make_tsc_line(7, t + 32_000_000, "swapper/7", 0, "victim", 101),
            _make_tsc_line(23, t + 32_000_000, "observer", 202, "swapper/23", 0),
            _make_tsc_line(7, t + 48_000_000, "victim", 101, "swapper/7", 0),
            _make_tsc_line(23, t + 48_000_000, "swapper/23", 0, "kworker/23:0", 13),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            trace_file = pathlib.Path(tmp) / "ipi_window.txt"
            trace_file.write_text("".join(lines), encoding="utf-8")
            json_out = pathlib.Path(tmp) / "report.json"
            rc = tov.main(
                [
                    "--trace",
                    str(trace_file),
                    "--victim-pids",
                    "101",
                    "--observer-pids",
                    "202",
                    "--tsc-freq-ghz",
                    "4.0",
                    "--report-json",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            report = json.loads(json_out.read_text())
            self.assertEqual(report["overlap"]["max_overlap_window_ns"], 2000)
            self.assertLess(report["overlap"]["concurrent_overlap_pct"], 0.1)

    def test_hostile_shared_cookie_concurrent_execution_returns_exit_1(self) -> None:
        """Simultaneous execution of victim and observer on CPU 7 & 23 must fail with exit 1."""
        lines = [
            "  victim-101 [007] 10.000000000: sched_switch: prev_comm=swapper/7 prev_pid=0 prev_prio=120 prev_state=S ==> next_comm=victim next_pid=101 next_prio=120\n",
            "  observer-202 [023] 10.000000000: sched_switch: prev_comm=swapper/23 prev_pid=0 prev_prio=120 prev_state=S ==> next_comm=observer next_pid=202 next_prio=120\n",
            "  victim-101 [007] 10.020000000: sched_switch: prev_comm=victim prev_pid=101 prev_prio=120 prev_state=R ==> next_comm=swapper/7 next_pid=0 next_prio=120\n",
            "  observer-202 [023] 10.020000000: sched_switch: prev_comm=observer prev_pid=202 prev_prio=120 prev_state=R ==> next_comm=swapper/23 next_pid=0 next_prio=120\n",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            trace_file = pathlib.Path(tmp) / "shared.txt"
            trace_file.write_text("".join(lines), encoding="utf-8")
            json_out = pathlib.Path(tmp) / "report.json"
            rc = tov.main(
                [
                    "--trace",
                    str(trace_file),
                    "--victim-pids",
                    "101",
                    "--observer-pids",
                    "202",
                    "--report-json",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 1)
            report = json.loads(json_out.read_text())
            self.assertEqual(report["verdict"], "OVERLAP_VIOLATION")
            self.assertGreater(report["overlap"]["concurrent_overlap_pct"], 95.0)

    def test_empty_or_missing_cpu_trace_returns_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_file = pathlib.Path(tmp) / "empty.txt"
            empty_file.write_text("# empty trace\n", encoding="utf-8")
            rc = tov.main(
                [
                    "--trace",
                    str(empty_file),
                    "--victim-pids",
                    "101",
                    "--observer-pids",
                    "202",
                ]
            )
            self.assertEqual(rc, 2)

    def test_latency_flags_and_shorthand_sched_switch_formats(self) -> None:
        """Real trace-cmd 3.3.1 latency flags (d..2.) and shorthand comm:pid [prio] formats parse cleanly."""
        lines = [
            "  swapper/7-0     [007] d..2. 1000000000: sched_switch: swapper/7:0 [120] R ==> CPU 0/KVM:101 [120]\n",
            "  CPU 0/KVM-202   [023] d..2. 1000000000: sched_switch: CPU 0/KVM:202 [120] S ==> swapper/23:0 [120]\n",
            "  CPU 0/KVM-101   [007] dNh1. 1016000000: sched_switch: CPU 0/KVM:101 [120] R ==> swapper/7:0 [120]\n",
            "  swapper/23-0    [023] ....  1016000000: sched_switch: swapper/23:0 [120] R ==> CPU 0/KVM:202 [120]\n",
            "  swapper/7-0     [007] d..2. 1032000000: sched_switch: swapper/7:0 [120] R ==> CPU 0/KVM:101 [120]\n",
            "  CPU 0/KVM-202   [023] d..2. 1032000000: sched_switch: CPU 0/KVM:202 [120] S ==> swapper/23:0 [120]\n",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            trace_file = pathlib.Path(tmp) / "shorthand.txt"
            trace_file.write_text("".join(lines), encoding="utf-8")
            json_out = pathlib.Path(tmp) / "report.json"
            rc = tov.main(
                [
                    "--trace",
                    str(trace_file),
                    "--victim-pids",
                    "101",
                    "--observer-pids",
                    "202",
                    "--tsc-freq-ghz",
                    "4.0",
                    "--report-json",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            rep = json.loads(json_out.read_text())
            self.assertEqual(rep["overlap"]["concurrent_overlap_ns"], 0)
            self.assertGreaterEqual(rep["case_d"]["total_transitions"], 2)

    def test_realistic_ipi_case_d_handoff_counts_transition(self) -> None:
        """Sibling wakeup 2 us before peer yields must still credit Case D rather than misreporting overlap."""
        t = 2_000_000_000
        lines = [
            _make_tsc_line(7, t, "swapper/7", 0, "CPU 0/KVM", 101),
            _make_tsc_line(23, t, "CPU 0/KVM", 202, "swapper/23", 0),
            # CPU 7 stops 2 us (8000 ticks @ 4 GHz) before CPU 23 leaves swapper: realistic reschedule IPI skew
            _make_tsc_line(7, t + 16_000_000, "CPU 0/KVM", 101, "swapper/7", 0),
            _make_tsc_line(23, t + 16_000_000 + 8_000, "swapper/23", 0, "CPU 0/KVM", 202),
            _make_tsc_line(7, t + 32_000_000, "swapper/7", 0, "CPU 0/KVM", 101),
            _make_tsc_line(23, t + 32_000_000, "CPU 0/KVM", 202, "swapper/23", 0),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            trace_file = pathlib.Path(tmp) / "ipi_handoff.txt"
            trace_file.write_text("".join(lines), encoding="utf-8")
            json_out = pathlib.Path(tmp) / "report.json"
            rc = tov.main(
                [
                    "--trace",
                    str(trace_file),
                    "--victim-pids",
                    "101",
                    "--observer-pids",
                    "202",
                    "--tsc-freq-ghz",
                    "4.0",
                    "--report-json",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            rep = json.loads(json_out.read_text())
            self.assertEqual(rep["verdict"], "ISOLATED_CASE_D")
            self.assertGreaterEqual(rep["case_d"]["total_transitions"], 3)

    def test_single_event_unclosed_trailing_interval_detected(self) -> None:
        """Trailing open interval on one CPU extending to global trace end catches simultaneous execution."""
        lines = [
            "  swapper/7-0   [007] 10.000000000: sched_switch: prev_comm=swapper/7 prev_pid=0 prev_prio=120 prev_state=R ==> next_comm=victim next_pid=101 next_prio=120\n",
            "  swapper/23-0  [023] 10.005000000: sched_switch: prev_comm=swapper/23 prev_pid=0 prev_prio=120 prev_state=R ==> next_comm=observer next_pid=202 next_prio=120\n",
            "  observer-202  [023] 10.020000000: sched_switch: prev_comm=observer prev_pid=202 prev_prio=120 prev_state=R ==> next_comm=swapper/23 prev_pid=0 next_prio=120\n".replace("next_comm=swapper/23 prev_pid=0", "next_comm=swapper/23 next_pid=0"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            trace_file = pathlib.Path(tmp) / "trailing.txt"
            trace_file.write_text("".join(lines), encoding="utf-8")
            json_out = pathlib.Path(tmp) / "report.json"
            rc = tov.main(
                [
                    "--trace",
                    str(trace_file),
                    "--victim-pids",
                    "101",
                    "--observer-pids",
                    "202",
                    "--report-json",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 1)
            rep = json.loads(json_out.read_text())
            self.assertEqual(rep["verdict"], "OVERLAP_VIOLATION")
            self.assertGreater(rep["overlap"]["concurrent_overlap_ns"], 10_000_000)

    def test_sched_deadline_negative_prio_and_linux_612_flags(self) -> None:
        """Negative SCHED_DEADLINE prio (-1) and 5-char Linux 6.12 latency flags must parse cleanly."""
        lines = [
            "  swapper/7-0   [007] dN.1. 1000000000: sched_switch: swapper/7:0 [120] R ==> CPU 0/KVM:101 [-1]\n",
            "  CPU 0/KVM-202 [023] .N.h2 1000000000: sched_switch: CPU 0/KVM:202 [-1] S ==> swapper/23:0 [120]\n",
            "  CPU 0/KVM-101 [007] d..2. 1016000000: sched_switch: CPU 0/KVM:101 [-1] R ==> swapper/7:0 [120]\n",
            "  swapper/23-0  [023] ..... 1016000000: sched_switch: swapper/23:0 [120] R ==> CPU 0/KVM:202 [-1]\n",
            "  CPU 0/KVM-202 [023] d..2. 1032000000: sched_switch: CPU 0/KVM:202 [-1] R ==> swapper/23:0 [120]\n",
            "  swapper/7-0   [007] ..... 1032000000: sched_switch: swapper/7:0 [120] R ==> CPU 0/KVM:101 [-1]\n",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            trace_file = pathlib.Path(tmp) / "dl.txt"
            trace_file.write_text("".join(lines), encoding="utf-8")
            json_out = pathlib.Path(tmp) / "report.json"
            rc = tov.main(
                [
                    "--trace",
                    str(trace_file),
                    "--victim-pids",
                    "101",
                    "--observer-pids",
                    "202",
                    "--tsc-freq-ghz",
                    "4.0",
                    "--report-json",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            rep = json.loads(json_out.read_text())
            self.assertEqual(rep["verdict"], "ISOLATED_CASE_D")

    def test_render_overlap_plot_uses_broken_barh_and_zoom_window(self) -> None:
        import types
        from unittest import mock

        plot_calls: list[dict] = []

        class FakeAx:
            def broken_barh(self, spans, yr, **_kw):
                plot_calls.append({"spans": list(spans), "yr": yr})

            def legend(self, *_a, **_kw):
                plot_calls.append({"legend": True})

            def set_xlim(self, lo, hi):
                plot_calls.append({"xlim": (lo, hi)})

            def set_ylim(self, *_a, **_kw):
                pass

            def set_yticks(self, *_a, **_kw):
                pass

            def set_yticklabels(self, *_a, **_kw):
                pass

            def set_xlabel(self, *_a, **_kw):
                pass

            def set_title(self, *_a, **_kw):
                pass

            def grid(self, *_a, **_kw):
                pass

        class FakeFig:
            def tight_layout(self):
                pass

            def savefig(self, path, format="pdf"):
                pathlib.Path(path).write_bytes(b"%PDF-1.4\n%fake\n")

        plt_mod = types.ModuleType("matplotlib.pyplot")
        plt_mod.subplots = lambda **_kw: (FakeFig(), FakeAx())
        plt_mod.close = lambda _fig: None
        patches_mod = types.ModuleType("matplotlib.patches")
        patches_mod.Patch = lambda **_kw: object()
        mpl_mod = types.ModuleType("matplotlib")
        mpl_mod.use = lambda _backend: None
        mpl_mod.pyplot = plt_mod
        mpl_mod.patches = patches_mod

        ivs = [
            tov.ExecInterval(7, 10_000_000, 14_000_000, 101, "victim", "victim"),
            tov.ExecInterval(23, 10_000_000, 14_000_000, 0, "swapper/23", "idle_swapper"),
            tov.ExecInterval(7, 14_000_000, 500_000_000, 0, "swapper/7", "idle_swapper"),
        ]
        rep = {
            "victim_cpu": 7,
            "observer_cpu": 23,
            "timestamp_mode": "x86-tsc",
            "env_timing": {"config_hz": 250},
            "overlap": {"concurrent_overlap_pct": 0.0},
            "case_d": {"total_transitions": 2},
        }
        with tempfile.TemporaryDirectory() as tmp:
            pdf = pathlib.Path(tmp) / "fig2.pdf"
            with mock.patch.dict(
                sys.modules,
                {"matplotlib": mpl_mod, "matplotlib.pyplot": plt_mod, "matplotlib.patches": patches_mod},
            ):
                tov.render_overlap_plot(pdf, ivs, rep, window_ms=50.0)
            self.assertTrue(pdf.is_file())
            self.assertTrue(any("spans" in c for c in plot_calls))
            self.assertTrue(any(c.get("legend") for c in plot_calls))
            xlim = [c["xlim"] for c in plot_calls if "xlim" in c][0]
            self.assertAlmostEqual(xlim[0], 10.0, places=3)
            self.assertAlmostEqual(xlim[1], 60.0, places=3)

            # Long active span should centre zoom window in the steady-state midpoint.
            plot_calls.clear()
            long_ivs = [
                tov.ExecInterval(7, 10_000_000, 210_000_000, 101, "victim", "victim"),
                tov.ExecInterval(23, 10_000_000, 210_000_000, 0, "swapper/23", "idle_swapper"),
            ]
            with mock.patch.dict(
                sys.modules,
                {"matplotlib": mpl_mod, "matplotlib.pyplot": plt_mod, "matplotlib.patches": patches_mod},
            ):
                tov.render_overlap_plot(pdf, long_ivs, rep, window_ms=50.0)
            xlim_mid = [c["xlim"] for c in plot_calls if "xlim" in c][0]
            self.assertAlmostEqual(xlim_mid[0], 85.0, places=3)
            self.assertAlmostEqual(xlim_mid[1], 135.0, places=3)

    def test_env_audit_tsc_freq_clipped_forced_idle_and_limitations(self) -> None:
        # 5.0 GHz TSC: 4 ms = 20_000_000 ticks
        t = 1_000_000_000
        step = 20_000_000
        lines = [
            _make_tsc_line(7, t, "swapper/7", 0, "victim", 101),
            _make_tsc_line(23, t, "observer", 202, "swapper/23", 0),
            _make_tsc_line(7, t + step, "victim", 101, "swapper/7", 0),
            _make_tsc_line(23, t + step, "swapper/23", 0, "observer", 202),
            _make_tsc_line(7, t + 2 * step, "swapper/7", 0, "victim", 101),
            _make_tsc_line(23, t + 2 * step, "observer", 202, "swapper/23", 0),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            trace_file = tmp_dir / "tsc5g.txt"
            trace_file.write_text("".join(lines), encoding="utf-8")
            env_file = tmp_dir / "environment_audit.json"
            env_file.write_text(
                json.dumps(
                    {
                        "hardware_identity": {"tsc_freq_ghz": 5.0},
                        "checks": {"config_hz": {"actual": 250}, "base_slice_ns": {"actual": 700000}},
                    }
                ),
                encoding="utf-8",
            )
            json_out = tmp_dir / "report.json"
            rc = tov.main(
                [
                    "--trace",
                    str(trace_file),
                    "--victim-pids",
                    "101",
                    "--observer-pids",
                    "202",
                    "--env-audit",
                    str(env_file),
                    "--report-json",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            rep = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(rep["tsc_freq_hz"], 5_000_000_000.0)
            self.assertAlmostEqual(rep["cadence"]["median_slice_ms"], 4.0, places=3)
            self.assertEqual(
                rep["forced_idle"]["victim_forced_idle_ns"] + rep["forced_idle"]["observer_forced_idle_ns"],
                rep["forced_idle"]["forced_idle_ns"],
            )
            self.assertTrue(any("voluntary HLT/IO idle" in msg for msg in rep["limitations"]))

    def test_trace_cmd_331_abutted_flags_and_13digit_tsc(self) -> None:
        """Real trace-cmd 3.3.1 abutted 5-char Linux 6.12 flags + 13-digit x86-tsc timestamps parse without stolen digits."""
        # Real Debian 13.8.0 trace-cmd report -t output omits whitespace once TSC >= 13 digits;
        # also cover a digit-ending 5-char flag token (`d..21`) abutted against a 13-digit TSC.
        lines = [
            "cpus=32\n",
            "          <idle>-0     [007] d..2.1293160260160: sched_switch:         swapper/7:0 [120] R ==> CPU 0/KVM:1146 [120]\n",
            "       CPU 0/KVM-1173  [023] d..2.1293160273000: sched_switch:         CPU 0/KVM:1173 [120] R ==> swapper/23:0 [120]\n",
            "       CPU 0/KVM-1146  [007] d..211293160667720: sched_switch:         CPU 0/KVM:1146 [120] S ==> swapper/7:0 [120]\n",
            "          <idle>-0     [023] d..2.1293160677320: sched_switch:         swapper/23:0 [120] R ==> CPU 0/KVM:1173 [120]\n",
            "          <idle>-0     [007] d..2.1293160737520: sched_switch:         swapper/7:0 [120] R ==> CPU 0/KVM:1146 [120]\n",
            "       CPU 0/KVM-1173  [023] d..2.1293160744280: sched_switch:         CPU 0/KVM:1173 [120] R ==> swapper/23:0 [120]\n",
            "       CPU 0/KVM-1146  [007] d..2.1293176000000: sched_switch:         CPU 0/KVM:1146 [120] R ==> swapper/7:0 [120]\n",
            "          <idle>-0     [023] d..2.1293176010000: sched_switch:         swapper/23:0 [120] R ==> CPU 0/KVM:1173 [120]\n",
        ]
        events, ts_mode = tov.parse_trace_report(lines, tsc_freq_hz=4_000_000_000.0)
        self.assertEqual(ts_mode, "x86-tsc")
        self.assertEqual(len(events), 8)
        # Verify the `d..21` digit was NOT merged into `1293160667720` (delta = 407560 cycles @ 4 GHz = 101890 ns).
        self.assertEqual(events[2].ts_ns, 101_890)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            trace_file = tmp_dir / "abutted.txt"
            trace_file.write_text("".join(lines), encoding="utf-8")
            json_out = tmp_dir / "report.json"
            rc = tov.main(
                [
                    "--trace",
                    str(trace_file),
                    "--victim-cpu",
                    "7",
                    "--observer-cpu",
                    "23",
                    "--victim-pids",
                    "1146",
                    "--observer-pids",
                    "1173",
                    "--tsc-freq-ghz",
                    "4.0",
                    "--report-json",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            rep = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(rep["verdict"], "ISOLATED_CASE_D")
            self.assertEqual(rep["timestamp_mode"], "x86-tsc")
            self.assertLessEqual(rep["overlap"]["concurrent_overlap_pct"], 0.5)
            self.assertGreater(rep["case_d"]["total_transitions"], 0)

    def test_case_d_separates_runnable_preemptions_from_voluntary_sleep(self) -> None:
        """prev_state=R/R+ to swapper increments runnable_preemptions_to_idle; prev_state=S increments voluntary."""
        freq_hz = 4_000_000_000.0
        step = 16_000_000
        t = 1_000_000_000
        # Two cycles: Cycle 0 uses shorthand `R` (victim) and verbose `R+` (observer) -> runnable;
        # Cycle 1 uses shorthand `S` (victim) and verbose `D` (observer) -> voluntary.
        lines = [
            f"  <idle>-0 [007] {t}: sched_switch: swapper/7:0 [120] R ==> CPU 0/KVM:101 [120]\n",
            f"  CPU 0/KVM-202 [023] {t}: sched_switch: prev_comm=CPU 0/KVM prev_pid=202 prev_prio=120 prev_state=R+ ==> next_comm=swapper/23 next_pid=0 next_prio=120\n",
            f"  CPU 0/KVM-101 [007] {t + step}: sched_switch: CPU 0/KVM:101 [120] R ==> swapper/7:0 [120]\n",
            f"  <idle>-0 [023] {t + step}: sched_switch: swapper/23:0 [120] R ==> CPU 0/KVM:202 [120]\n",
            f"  <idle>-0 [007] {t + 2 * step}: sched_switch: swapper/7:0 [120] R ==> CPU 0/KVM:101 [120]\n",
            f"  CPU 0/KVM-202 [023] {t + 2 * step}: sched_switch: prev_comm=CPU 0/KVM prev_pid=202 prev_prio=120 prev_state=D ==> next_comm=swapper/23 next_pid=0 next_prio=120\n",
            f"  CPU 0/KVM-101 [007] {t + 3 * step}: sched_switch: CPU 0/KVM:101 [120] S ==> swapper/7:0 [120]\n",
            f"  <idle>-0 [023] {t + 3 * step}: sched_switch: swapper/23:0 [120] R ==> CPU 0/KVM:202 [120]\n",
            f"  <idle>-0 [007] {t + 4 * step}: sched_switch: swapper/7:0 [120] R ==> kworker/7:0:12 [120]\n",
            f"  CPU 0/KVM-202 [023] {t + 4 * step}: sched_switch: CPU 0/KVM:202 [120] S ==> swapper/23:0 [120]\n",
        ]
        events, _ = tov.parse_trace_report(lines, tsc_freq_hz=freq_hz)
        self.assertEqual(events[1].prev_state, "R+")
        self.assertEqual(events[2].prev_state, "R")
        _, rep = tov.analyze_trace(
            events,
            "x86-tsc",
            freq_hz,
            7,
            23,
            {101},
            {202},
            "",
            "",
            {"config_hz": 250, "tick_ms": 4.0, "base_slice_ms": 2.8},
        )
        self.assertEqual(rep["verdict"], "ISOLATED_CASE_D")
        self.assertEqual(rep["case_d"]["victim_cpu"]["runnable_to_idle"], 1)
        self.assertEqual(rep["case_d"]["victim_cpu"]["voluntary_to_idle"], 1)
        self.assertEqual(rep["case_d"]["observer_cpu"]["runnable_to_idle"], 1)
        self.assertEqual(rep["case_d"]["observer_cpu"]["voluntary_to_idle"], 1)
        self.assertEqual(rep["case_d"]["runnable_preemptions_to_idle"], 2)
        self.assertEqual(rep["case_d"]["voluntary_sleep_to_idle"], 2)

    def test_aggregate_overlap_reports_consensus_and_fail_closed_violation(self) -> None:
        """Aggregating 5 repeat overlap reports computes medians/IQR/range and fails closed on 1 violation."""
        import lzma
        import types
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            rep_paths: list[pathlib.Path] = []
            for idx, (ov_pct, fi_pct, cd_tot, r_to_idle, med_ms) in enumerate(
                [
                    (0.0004, 99.92, 4940, 2440, 3.9970),
                    (0.0005, 99.95, 4952, 2452, 3.9979),
                    (0.0007, 99.94, 4960, 2460, 3.9985),
                    (0.0006, 99.93, 4950, 2450, 3.9981),
                    (0.0003, 99.96, 4948, 2448, 3.9975),
                ],
                start=1,
            ):
                rdir = tmp_dir / f"b6_r{idx:02d}"
                rdir.mkdir()
                rp = rdir / "overlap_report.json"
                rp.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "trace_sha256": f"hash{idx}",
                            "timestamp_mode": "x86-tsc",
                            "tsc_freq_hz": 3992498000.0,
                            "victim_cpu": 7,
                            "observer_cpu": 23,
                            "env_timing": {"config_hz": 250, "tick_ms": 4.0, "base_slice_ms": 2.8},
                            "total_window_ns": 9_800_000_000,
                            "victim_domain_ns": 4_870_000_000,
                            "observer_domain_ns": 4_930_000_000,
                            "victim_idle_swapper_ns": 4_930_000_000,
                            "observer_idle_swapper_ns": 4_870_000_000,
                            "overlap": {
                                "concurrent_overlap_ns": int(ov_pct * 100_000),
                                "concurrent_overlap_pct": ov_pct,
                                "concurrent_overlap_of_active_pct": ov_pct,
                                "max_overlap_window_ns": 2500,
                                "overlap_event_count": 20 + idx,
                                "threshold_pct": 0.5,
                            },
                            "forced_idle": {
                                "forced_idle_ns": 9_795_000_000,
                                "forced_idle_pct": fi_pct,
                                "victim_forced_idle_ns": 4_925_000_000,
                                "observer_forced_idle_ns": 4_870_000_000,
                            },
                            "case_d": {
                                "total_transitions": cd_tot,
                                "runnable_preemptions_to_idle": r_to_idle,
                                "voluntary_sleep_to_idle": 20,
                            },
                            "cadence": {
                                "domain_slice_count": 2480,
                                "median_slice_ms": med_ms,
                                "p95_slice_ms": 4.0001,
                                "expected_tick_ms": 4.0,
                                "base_slice_ms": 2.8,
                            },
                            "verdict": "ISOLATED_CASE_D",
                            "exit_code": 0,
                            "limitations": ["test note"],
                        }
                    ),
                    encoding="utf-8",
                )
                (rdir / "sched_intervals.csv").write_text(
                    "cpu,t_in_ns,t_out_ns,duration_ns,pid,comm,domain\n"
                    f"7,0,4000000,4000000,{100 + idx},CPU 0/KVM,victim\n"
                    "23,0,4000000,4000000,0,swapper/23,idle_swapper\n",
                    encoding="utf-8",
                )
                rep_paths.append(rp)

            cons_json = tmp_dir / "consensus_overlap.json"
            rep_iv = tmp_dir / "consensus_intervals.csv"
            rep_csv = tmp_dir / "overlap_repeats.csv"
            fig_pdf = tmp_dir / "consensus_overlap.pdf"

            class FakeAx:
                def broken_barh(self, *_a, **_kw):
                    pass

                def legend(self, *_a, **_kw):
                    pass

                def set_xlim(self, *_a, **_kw):
                    pass

                def set_ylim(self, *_a, **_kw):
                    pass

                def set_yticks(self, *_a, **_kw):
                    pass

                def set_yticklabels(self, *_a, **_kw):
                    pass

                def set_xlabel(self, *_a, **_kw):
                    pass

                def set_title(self, *_a, **_kw):
                    pass

                def grid(self, *_a, **_kw):
                    pass

            class FakeFig:
                def tight_layout(self):
                    pass

                def savefig(self, path, format="pdf"):
                    pathlib.Path(path).write_bytes(b"%PDF-1.4\n%fake\n")

            plt_mod = types.ModuleType("matplotlib.pyplot")
            plt_mod.subplots = lambda **_kw: (FakeFig(), FakeAx())
            plt_mod.close = lambda _fig: None
            patches_mod = types.ModuleType("matplotlib.patches")
            patches_mod.Patch = lambda **_kw: object()
            mpl_mod = types.ModuleType("matplotlib")
            mpl_mod.use = lambda _backend: None
            mpl_mod.pyplot = plt_mod
            mpl_mod.patches = patches_mod

            cli_args = [arg for p in rep_paths for arg in ("--aggregate", str(p))] + [
                "--report-json",
                str(cons_json),
                "--copy-representative-intervals",
                str(rep_iv),
                "--out-repeats-csv",
                str(rep_csv),
                "--plot",
                str(fig_pdf),
            ]
            with mock.patch.dict(
                sys.modules,
                {"matplotlib": mpl_mod, "matplotlib.pyplot": plt_mod, "matplotlib.patches": patches_mod},
            ):
                rc = tov.main(cli_args)
            self.assertEqual(rc, 0)
            cons = json.loads(cons_json.read_text(encoding="utf-8"))
            self.assertEqual(cons["verdict"], "ISOLATED_CASE_D")
            self.assertEqual(cons["consensus"]["repeats"], 5)
            self.assertEqual(cons["consensus"]["agreement_label"], "5/5")
            self.assertTrue(cons["consensus"]["unanimous"])
            self.assertEqual(cons["consensus"]["representative_repeat"], "b6_r02")
            self.assertAlmostEqual(cons["overlap"]["concurrent_overlap_pct"], 0.0005, places=6)
            self.assertEqual(cons["case_d"]["total_transitions"], 4950)
            self.assertTrue(rep_iv.is_file())
            self.assertIn("102,CPU 0/KVM,victim", rep_iv.read_text(encoding="utf-8"))
            self.assertTrue(fig_pdf.is_file())
            with rep_csv.open(encoding="utf-8") as fh:
                self.assertEqual(len(list(csv.DictReader(fh))), 5)

            # Fail closed if 1 of 5 repeats has OVERLAP_VIOLATION.
            r5 = json.loads(rep_paths[4].read_text(encoding="utf-8"))
            r5["verdict"] = "OVERLAP_VIOLATION"
            r5["exit_code"] = 1
            r5["overlap"]["concurrent_overlap_pct"] = 98.5
            rep_paths[4].write_text(json.dumps(r5), encoding="utf-8")
            rc_fail = tov.main(
                [arg for p in rep_paths for arg in ("--aggregate", str(p))] + ["--report-json", str(cons_json)]
            )
            self.assertEqual(rc_fail, 1)
            cons_fail = json.loads(cons_json.read_text(encoding="utf-8"))
            self.assertEqual(cons_fail["verdict"], "OVERLAP_VIOLATION")
            self.assertFalse(cons_fail["consensus"]["unanimous"])

            # Fail closed with exit 2 if any repeat is inconclusive.
            r4 = json.loads(rep_paths[3].read_text(encoding="utf-8"))
            r4["verdict"] = "INCONCLUSIVE"
            r4["exit_code"] = 2
            rep_paths[3].write_text(json.dumps(r4), encoding="utf-8")
            self.assertEqual(tov.aggregate_overlap_reports(rep_paths)["exit_code"], 2)

            # Verify .txt.xz trace report reading works cleanly.
            xz_trace = tmp_dir / "trace.txt.xz"
            t = 1_000_000_000
            step = 16_000_000
            with lzma.open(xz_trace, "wt", encoding="utf-8") as fh:
                fh.write(_make_tsc_line(7, t, "swapper/7", 0, "victim", 101))
                fh.write(_make_tsc_line(23, t, "observer", 202, "swapper/23", 0))
                fh.write(_make_tsc_line(7, t + step, "victim", 101, "swapper/7", 0))
                fh.write(_make_tsc_line(23, t + step, "swapper/23", 0, "observer", 202))
                fh.write(_make_tsc_line(7, t + 2 * step, "swapper/7", 0, "victim", 101))
                fh.write(_make_tsc_line(23, t + 2 * step, "observer", 202, "swapper/23", 0))
            self.assertEqual(
                tov.main(["--trace", str(xz_trace), "--victim-pids", "101", "--observer-pids", "202", "--tsc-freq-ghz", "4.0"]),
                0,
            )

    def test_serialize_path_and_resolve_serialized_path_across_cwds(self) -> None:
        env_audit = tov.REPO_ROOT / "env" / "manifests" / "environment_audit.json"
        rel_env = tov._serialize_path(env_audit)
        self.assertEqual(rel_env, "env/manifests/environment_audit.json")
        self.assertFalse(rel_env.startswith("/"))

        sample_rel = tov._serialize_path(tov.REPO_ROOT / "Makefile")
        self.assertEqual(sample_rel, "Makefile")
        orig_cwd = os.getcwd()
        try:
            os.chdir(tempfile.gettempdir())
            resolved = tov._resolve_serialized_path(sample_rel)
            self.assertEqual(resolved, (tov.REPO_ROOT / "Makefile").resolve())
        finally:
            os.chdir(orig_cwd)

    def test_cli_rejects_paths_outside_allowed_roots(self) -> None:
        with self.assertRaises(ValueError):
            tov._resolve_safe_path("/etc/hosts")
        self.assertEqual(tov.main(["--trace", "/etc/hosts", "--victim-pids", "1", "--observer-pids", "2"]), 2)
        self.assertEqual(tov.main(["--aggregate", "/etc/hosts"]), 2)


if __name__ == "__main__":
    unittest.main()

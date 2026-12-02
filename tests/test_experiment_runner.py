"""Offline unit tests for analysis/experiment_runner.py helpers and safety gates."""

import json
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "analysis"))

import experiment_runner as er  # noqa: E402


class TestExperimentRunner(unittest.TestCase):
    def test_os_safety_gate_refuses_non_debian_and_accepts_debian_trixie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            etc_other = pathlib.Path(tmp) / "other_etc"
            etc_other.mkdir()
            (etc_other / "os-release").write_text(
                'NAME="ExampleOS"\nID=exampleos\nVERSION_ID="1.0"\n',
                encoding="utf-8",
            )
            ok_g, msg_g = er.ensure_debian_trixie_host(etc_other)
            self.assertFalse(ok_g)
            self.assertIn("debian/trixie", msg_g)

            etc_deb = pathlib.Path(tmp) / "debian_etc"
            etc_deb.mkdir()
            (etc_deb / "os-release").write_text(
                'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nID=debian\nVERSION_CODENAME=trixie\n',
                encoding="utf-8",
            )
            ok_d, _ = er.ensure_debian_trixie_host(etc_deb)
            self.assertTrue(ok_d)

    def test_seal_run_dir_hashes_csv_and_skips_dat_binaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = pathlib.Path(tmp) / "b6_test_run"
            run_dir.mkdir()
            (run_dir / "observer_raw.csv").write_text("sample_id,t_ns,delta_aperf\n0,100,45\n", encoding="utf-8")
            (run_dir / "trace.dat").write_bytes(b"\x00\x01\x02binarytrace")

            manifest = er.seal_run_dir(run_dir, {"policy": "distinct_cookies"})
            self.assertEqual(manifest["run_id"], "b6_test_run")
            self.assertIn("observer_raw.csv", manifest["files"])
            self.assertNotIn("trace.dat", manifest["files"])
            self.assertIn("trace.dat", manifest["excluded_binaries"])
            self.assertTrue((run_dir / "manifest.json").is_file())
            loaded = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(loaded["files"]["observer_raw.csv"], manifest["files"]["observer_raw.csv"])

    def test_parse_perf_stat_stderr_extracts_counters(self) -> None:
        sample_stderr = (
            "138250000,ns,duration_time,138250000,100.00,,\n"
            "142.50,msec,task-clock,142500000,100.00,0.99,CPUs utilized\n"
            "18,,context-switches,142500000,100.00,0.126,K/sec\n"
            "2,,cpu-migrations,142500000,100.00,0.014,K/sec\n"
            "570123456,,cycles,142500000,100.00,4.001,GHz\n"
            "<not counted>,,instructions,0,100.00,,\n"
        )
        parsed = er.parse_perf_stat_stderr(sample_stderr, wall_duration_ms=250.0)
        self.assertAlmostEqual(parsed["duration_ms"], 138.25, places=2)
        self.assertAlmostEqual(parsed["task_clock_ms"], 142.50, places=2)
        self.assertEqual(parsed["context_switches"], 18.0)
        self.assertEqual(parsed["cpu_migrations"], 2.0)
        self.assertEqual(parsed["cycles"], 570123456.0)
        self.assertEqual(parsed["instructions"], 0.0)

    def test_load_lab_toml_ssh_clock_and_trace_helpers(self) -> None:
        cfg = er.load_lab_toml()
        self.assertEqual(cfg["cpu"]["observer_presets"]["same_l3"], 6)
        ssh_cmd = er.build_ssh_base_cmd("~/.ssh/id_ed25519", "root", 2221)
        self.assertEqual(ssh_cmd[0], "ssh")
        self.assertIn("2221", ssh_cmd)
        self.assertEqual(ssh_cmd[-1], "root@127.0.0.1")
        self.assertEqual(
            er.build_trace_start_cmd("00800080"),
            ["sudo", "trace-cmd", "start", "-b", "16384", "-C", "x86-tsc", "-M", "00800080", "-e", "sched:sched_switch"],
        )
        self.assertEqual(
            er.build_trace_extract_cmd(pathlib.Path("trace.dat")),
            ["sudo", "trace-cmd", "extract", "-o", "trace.dat"],
        )
        self.assertEqual(
            er.build_trace_report_cmd(pathlib.Path("trace.dat")),
            ["sudo", "trace-cmd", "report", "-t", "trace.dat"],
        )
        up_cmd = er.build_scp_upload_cmd("~/.ssh/id_ed25519", "root", 2221, [pathlib.Path("src.c")], "/root/src.c")
        self.assertEqual(up_cmd[0], "scp")
        self.assertEqual(up_cmd[-1], "root@127.0.0.1:/root/src.c")
        dn_cmd = er.build_scp_download_cmd("~/.ssh/id_ed25519", "root", 2222, "/root/out.csv", pathlib.Path("out.csv"))
        self.assertEqual(dn_cmd[-2], "root@127.0.0.1:/root/out.csv")
        sync_cmd = er.build_clock_sync_cmd("~/.ssh/id_ed25519", "root", 2222, "@1795650000.0")
        self.assertIn("date -u -s @1795650000.0 >/dev/null", sync_cmd[-1])

    def test_spawn_paused_and_resume_process_no_deadlock(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "marker.txt"
            proc = er.spawn_paused(
                [
                    "python3",
                    "-c",
                    f"import pathlib; pathlib.Path({str(marker)!r}).write_text('PAUSED_OK', encoding='utf-8')",
                ]
            )
            try:
                pid, _ = os.waitpid(proc.pid, os.WNOHANG)
                self.assertEqual(pid, 0)
                self.assertFalse(marker.exists())
                er.resume_process(proc.pid)
                proc.wait(timeout=5)
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(marker.read_text(encoding="utf-8"), "PAUSED_OK")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_cli_defaults_and_scope_thread_native_rejection(self) -> None:
        import contextlib
        import io
        from unittest import mock

        parser = er.build_arg_parser()
        exp_args = parser.parse_args(
            ["run-experiment", "--run-id", "test", "--regime", "kvm", "--policy", "distinct_cookies"]
        )
        self.assertEqual(exp_args.n_muls, 18)
        self.assertEqual(exp_args.timer, "auto")
        self.assertEqual(exp_args.trials, 1000)
        self.assertEqual(exp_args.window_agg, "median")
        perf_args = parser.parse_args(["run-perf-policies"])
        self.assertEqual(perf_args.n_muls, 18)
        self.assertEqual(perf_args.timer, "auto")
        self.assertEqual(perf_args.repeats, 30)
        self.assertEqual(perf_args.samples, 150000)
        src_text = pathlib.Path(er.__file__).read_text(encoding="utf-8")
        self.assertNotIn("os.getpid())", src_text)

        stderr_buf = io.StringIO()
        with mock.patch.object(er, "_require_debian_gate", return_value=True), contextlib.redirect_stderr(stderr_buf):
            bad_rc = er.main(
                [
                    "run-experiment",
                    "--run-id",
                    "bad_native_scope",
                    "--regime",
                    "native",
                    "--policy",
                    "scope_thread",
                ]
            )
        self.assertEqual(bad_rc, 2)
        self.assertIn("--policy scope_thread requires multi-threaded KVM/QEMU guests", stderr_buf.getvalue())

    def test_plan_suite_outputs_experiments_and_compare_runs(self) -> None:
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = er.main(["plan-suite"])
        self.assertEqual(rc, 0)
        text = buf.getvalue()
        for expected in (
            "b1_calibration_n1_30",
            "b4_kvm_smt_unisolated",
            "b5_kvm_h1_scope_thread",
            "b6_kvm_smt_distinct",
            "b8a_kvm_same_l3 --regime kvm --topology same_l3 --smp 1 --policy unisolated",
            "b8b_kvm_cross_ccx --regime kvm --topology cross_ccx --smp 1 --policy unisolated",
            "b9_perf_4policy",
            "setpriv --reuid=",
            "compare-runs",
            "B5 KVM H1 (--scope thread)",
            "KVM Same-L3",
            "KVM Cross-CCX",
            "--out-full-csv data/processed/experiment_full_metrics.csv",
        ):
            self.assertIn(expected, text)

    def test_guest_vcpu_tids_matches_strict_cpu_n_kvm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = pathlib.Path(tmp) / "proc"
            for tid, comm in ((100, "qemu-system-x86"), (102, "CPU 1/KVM"), (101, "CPU 0/KVM"), (103, "worker/KVM")):
                tdir = proc_root / "999" / "task" / str(tid)
                tdir.mkdir(parents=True)
                (tdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
            self.assertEqual(er._guest_vcpu_tids(999, proc_root=proc_root), ["101", "102"])

    def test_sync_guest_clocks_prepends_sbin_path_for_modprobe(self) -> None:
        import subprocess
        from unittest import mock

        cfg = er.load_lab_toml()
        seen_cmds: list[list[str]] = []

        def fake_subproc_run(cmd, **_kw):
            seen_cmds.append(list(cmd))
            if "date +%s%N" in cmd[-1]:
                return subprocess.CompletedProcess(cmd, 0, "1795650000000000000\n", "")
            return subprocess.CompletedProcess(cmd, 0, "ptp_synced=true\n", "")

        with mock.patch.object(er.subprocess, "run", side_effect=fake_subproc_run):
            meta = er.sync_guest_clocks(cfg)
        self.assertEqual(meta["sync_mode"], "ptp_kvm")
        ptp_cmds = [c[-1] for c in seen_cmds if "modprobe ptp_kvm" in c[-1]]
        self.assertEqual(len(ptp_cmds), 2)
        for cmd_str in ptp_cmds:
            self.assertIn("PATH=/usr/sbin:/sbin:$PATH modprobe ptp_kvm", cmd_str)
            self.assertIn("/dev/ptp0", cmd_str)
            self.assertNotIn("2>/dev/null", cmd_str)

    def test_run_checked_and_main_fail_closed_with_exit_2(self) -> None:
        import contextlib
        import io
        from unittest import mock

        with self.assertRaises(RuntimeError) as ctx:
            er._run_checked([sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(255)"])
        self.assertIn("exit=255", str(ctx.exception))
        self.assertIn("boom", str(ctx.exception))

        stderr_buf = io.StringIO()
        with mock.patch.object(er, "cmd_sync_guests", side_effect=RuntimeError("ssh timeout")), contextlib.redirect_stderr(stderr_buf):
            rc = er.main(["sync-guests"])
        self.assertEqual(rc, 2)
        self.assertIn("ssh timeout", stderr_buf.getvalue())

    def test_experiment_summary_and_allow_unequal_victim_time_flag(self) -> None:
        parser = er.build_arg_parser()
        default_args = parser.parse_args(
            ["run-experiment", "--run-id", "b4", "--regime", "kvm", "--policy", "unisolated"]
        )
        self.assertFalse(default_args.allow_unequal_victim_time)
        override_args = parser.parse_args(
            ["run-experiment", "--run-id", "b4", "--regime", "kvm", "--policy", "unisolated", "--allow-unequal-victim-time"]
        )
        self.assertTrue(override_args.allow_unequal_victim_time)

        summary = er.format_experiment_summary(
            "b6_kvm_smt_distinct",
            {
                "verdict": "ISOLATION_VERIFIED",
                "welch_dudect": {"max_abs_welch_t": 1.12},
                "alignment_diagnostics": {"victim_equal_time_check": {"max_abs_welch_t": 0.45}},
            },
            {
                "verdict": "ISOLATED_CASE_D",
                "overlap": {"concurrent_overlap_pct": 0.002},
                "case_d": {"total_transitions": 420},
            },
            {
                "resolved_timer": "rdtsc",
                "victim_core_forceidle_delta_ms": 120.5,
                "observer_core_forceidle_delta_ms": 118.25,
            },
            rc=0,
        )
        for token in (
            "run_id=b6_kvm_smt_distinct",
            "exit=0",
            "verdict=ISOLATION_VERIFIED",
            "timer=rdtsc",
            "max|t|=1.12",
            "victim_eq|t|=0.45",
            "trace=ISOLATED_CASE_D",
            "case_d=420",
            "forceidle_ms=(120.5,118.25)",
        ):
            self.assertIn(token, summary)

    def test_sync_guest_clocks_fails_closed_unless_ssh_fallback_allowed(self) -> None:
        import subprocess
        from unittest import mock

        cfg = er.load_lab_toml()

        def failing_ptp(cmd, **_kw):
            if "ptp_sync" in cmd[-1]:
                return subprocess.CompletedProcess(cmd, 2, "", "No /dev/ptp0")
            return subprocess.CompletedProcess(cmd, 0, "1795650000000000000\n", "")

        with mock.patch.object(er.subprocess, "run", side_effect=failing_ptp):
            with self.assertRaises(RuntimeError):
                er.sync_guest_clocks(cfg, allow_ssh_fallback=False)
            meta = er.sync_guest_clocks(cfg, allow_ssh_fallback=True)
        self.assertEqual(meta["sync_mode"], "ssh_epoch_fallback")

    def test_read_core_forceidle_sum_ms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = pathlib.Path(tmp) / "proc"
            (proc_root / "101").mkdir(parents=True)
            (proc_root / "102").mkdir(parents=True)
            (proc_root / "101" / "sched").write_text("se.exec_start : 12.34\ncore_forceidle_sum : 41.250\n", encoding="utf-8")
            (proc_root / "102" / "sched").write_text("core_forceidle_sum : 8.750\n", encoding="utf-8")
            self.assertAlmostEqual(er._read_core_forceidle_sum_ms(["101", "102"], proc_root=proc_root), 50.0, places=4)
            self.assertIsNone(er._read_core_forceidle_sum_ms(["999"], proc_root=proc_root))

    def test_multi_repeat_cli_calibration_and_experiment_orchestration(self) -> None:
        """Multi-repeat calibration & experiment invoke child _r01.._r0K runs and aggregate consensus."""
        import contextlib
        import io
        from unittest import mock

        parser = er.build_arg_parser()
        cal_args = parser.parse_args(["run-calibration", "--repeats", "5", "--cooldown-sec", "0.5"])
        self.assertEqual(cal_args.repeats, 5)
        self.assertEqual(cal_args.cooldown_sec, 0.5)
        exp_args = parser.parse_args(
            ["run-experiment", "--run-id", "b6", "--regime", "kvm", "--policy", "distinct_cookies", "--repeats", "5"]
        )
        self.assertEqual(exp_args.repeats, 5)
        self.assertEqual(exp_args.cooldown_sec, 1.0)
        plan_args = parser.parse_args(["plan-suite"])
        self.assertEqual(plan_args.repeats, 10)

        # Invalid --repeats 0 must fail closed with exit 2.
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            self.assertEqual(
                er.main(["run-experiment", "--run-id", "bad", "--regime", "kvm", "--policy", "distinct_cookies", "--repeats", "0"]),
                2,
            )
            self.assertEqual(er.main(["run-calibration", "--repeats", "0"]), 2)

        # Verify plan-suite embeds 10-repeat consensus flags and preserves topology substrings.
        plan_buf = io.StringIO()
        with contextlib.redirect_stdout(plan_buf):
            self.assertEqual(er.main(["plan-suite", "--repeats", "10"]), 0)
        plan_txt = plan_buf.getvalue()
        self.assertIn("--repeats 10 --window-agg mean --compress-raw", plan_txt)
        self.assertIn("--run-id b1_calibration_n1_30 --samples 1000 --repeats 10 --plot", plan_txt)

        # Verify consensus summary formatting includes repeats=5/5.
        cons_summary = er.format_experiment_summary(
            "b6_kvm_smt_distinct",
            {
                "verdict": "ISOLATION_VERIFIED",
                "welch_dudect": {"max_abs_welch_t": 1.49},
                "consensus": {"repeats": 5, "agreement_label": "5/5"},
            },
            {"verdict": "ISOLATED_CASE_D", "overlap": {"concurrent_overlap_pct": 0.0005}, "case_d": {"total_transitions": 4952}},
            {"resolved_timer": "rdtsc"},
            rc=0,
        )
        self.assertIn("repeats=5/5", cons_summary)

        # Mocked 3-repeat calibration & experiment flow writes child _r01.._r03 and invokes aggregators.
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = pathlib.Path(tmp)
            fake_bin = fake_root / "bin"
            fake_bin.mkdir(parents=True)
            (fake_bin / "squip_probe").write_text("", encoding="utf-8")
            (fake_root / "env" / "manifests").mkdir(parents=True)
            (fake_root / "env" / "manifests" / "environment_audit.json").write_text("{}", encoding="utf-8")
            cfg = er.load_lab_toml()

            cal_calls: list[tuple[str, dict | None]] = []
            subproc_cmds: list[list[str]] = []

            def fake_single_cal(_cfg, _args, run_id, emit_plot, extra_meta=None):
                cal_calls.append((run_id, extra_meta))
                pdir = fake_root / "data" / "processed" / run_id
                pdir.mkdir(parents=True, exist_ok=True)
                (pdir / "calibration_summary.json").write_text(
                    json.dumps({"detected_knee_n_muls": 23, "expected_zen3_knee_match": True}),
                    encoding="utf-8",
                )
                return 0

            def fake_subproc_run(cmd, **_kw):
                subproc_cmds.append(list(cmd))
                if "aggregate-calibrations" in cmd:
                    out_j = pathlib.Path(cmd[cmd.index("--out-json") + 1])
                    out_j.parent.mkdir(parents=True, exist_ok=True)
                    out_j.write_text(
                        json.dumps({"detected_knee_n_muls": 23, "expected_zen3_knee_match": True, "consensus": {"agreement_label": "3/3"}}),
                        encoding="utf-8",
                    )
                elif "--aggregate" in cmd:
                    out_j = pathlib.Path(cmd[cmd.index("--report-json") + 1])
                    out_j.parent.mkdir(parents=True, exist_ok=True)
                    out_j.write_text(
                        json.dumps({"verdict": "ISOLATED_CASE_D", "exit_code": 0, "overlap": {"concurrent_overlap_pct": 0.0005}, "case_d": {"total_transitions": 4950}}),
                        encoding="utf-8",
                    )
                elif "aggregate-evals" in cmd:
                    out_j = pathlib.Path(cmd[cmd.index("--out-json") + 1])
                    out_j.parent.mkdir(parents=True, exist_ok=True)
                    out_j.write_text(
                        json.dumps({"verdict": "ISOLATION_VERIFIED", "exit_code": 0, "welch_dudect": {"max_abs_welch_t": 1.3}, "consensus": {"repeats": 3, "agreement_label": "3/3"}}),
                        encoding="utf-8",
                    )
                return mock.Mock(returncode=0)

            exp_calls: list[tuple[str, dict | None]] = []

            def fake_single_exp(_cfg, _args, run_id, emit_plot, extra_meta=None):
                exp_calls.append((run_id, extra_meta))
                rdir = fake_root / "data" / "raw" / "local_runs" / run_id
                pdir = fake_root / "data" / "processed" / run_id
                rdir.mkdir(parents=True, exist_ok=True)
                pdir.mkdir(parents=True, exist_ok=True)
                (rdir / "manifest.json").write_text(json.dumps({"metadata": {"resolved_timer": "rdtsc"}}), encoding="utf-8")
                (pdir / "eval.json").write_text(json.dumps({"verdict": "ISOLATION_VERIFIED", "exit_code": 0}), encoding="utf-8")
                (pdir / "overlap_report.json").write_text(json.dumps({"verdict": "ISOLATED_CASE_D", "exit_code": 0}), encoding="utf-8")
                return 0

            with (
                mock.patch.object(er, "REPO_ROOT", fake_root),
                mock.patch.object(er, "_require_debian_gate", return_value=True),
                mock.patch.object(er, "_check_native_slice_cpus", return_value=True),
                mock.patch.object(er, "_run_single_calibration", side_effect=fake_single_cal),
                mock.patch.object(er, "_run_single_experiment", side_effect=fake_single_exp),
                mock.patch.object(er.subprocess, "run", side_effect=fake_subproc_run),
                mock.patch.object(er.time, "sleep"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc_c = er.cmd_run_calibration(
                    cfg,
                    parser.parse_args(["run-calibration", "--run-id", "b1_test", "--repeats", "3", "--cooldown-sec", "0", "--plot"]),
                )
                rc_e = er.cmd_run_experiment(
                    cfg,
                    parser.parse_args(
                        [
                            "run-experiment",
                            "--run-id",
                            "b6_test",
                            "--regime",
                            "kvm",
                            "--policy",
                            "distinct_cookies",
                            "--repeats",
                            "3",
                            "--cooldown-sec",
                            "0",
                            "--with-trace",
                            "--plot",
                        ]
                    ),
                )

            self.assertEqual(rc_c, 0)
            self.assertEqual(rc_e, 0)
            self.assertEqual([c[0] for c in cal_calls], ["b1_test_r01", "b1_test_r02", "b1_test_r03"])
            self.assertEqual(cal_calls[1][1], {"parent_run_id": "b1_test", "repeat_index": 2, "repeats_total": 3})
            self.assertEqual([e[0] for e in exp_calls], ["b6_test_r01", "b6_test_r02", "b6_test_r03"])
            self.assertTrue(any("aggregate-calibrations" in cmd and "--plot" in cmd for cmd in subproc_cmds))
            self.assertTrue(any("--aggregate" in cmd and "--copy-representative-intervals" in cmd for cmd in subproc_cmds))
            self.assertTrue(any("aggregate-evals" in cmd and "--out-repeats-csv" in cmd for cmd in subproc_cmds))

    def test_cmd_run_perf_policies_uses_args_run_id_and_rejects_bad_repeats(self) -> None:
        import contextlib
        import io
        from unittest import mock

        cfg = er.load_lab_toml()
        parser = er.build_arg_parser()
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = pathlib.Path(tmp)
            (fake_root / "bin").mkdir()
            (fake_root / "analysis").mkdir()
            (fake_root / "figures").mkdir()

            def fake_spawn(cmd, capture_stderr=False):
                proc = mock.Mock()
                proc.pid = 4242 if capture_stderr else 4141
                proc.returncode = 0
                if capture_stderr:
                    proc.communicate.return_value = (
                        "",
                        "100000000,ns,duration_time\n99.5,msec,task-clock\n2,,context-switches\n0,,cpu-migrations\n400000000,,cycles\n400000000,,instructions\n",
                    )
                else:
                    proc.wait.return_value = 0
                return proc

            with (
                mock.patch.object(er, "REPO_ROOT", fake_root),
                mock.patch.object(er, "_require_debian_gate", return_value=True),
                mock.patch.object(er, "_check_native_slice_cpus", return_value=True),
                mock.patch.object(er.shutil, "which", return_value="/usr/bin/perf"),
                mock.patch.object(er, "spawn_paused", side_effect=fake_spawn),
                mock.patch.object(er, "resume_process"),
                mock.patch.object(er.subprocess, "run", return_value=mock.Mock(returncode=0)),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                bad_rc = er.cmd_run_perf_policies(cfg, parser.parse_args(["run-perf-policies", "--repeats", "0"]))
                self.assertEqual(bad_rc, 2)

                ok_rc = er.cmd_run_perf_policies(
                    cfg,
                    parser.parse_args(["run-perf-policies", "--run-id", "b9_unit_test", "--repeats", "1"]),
                )
            self.assertEqual(ok_rc, 0)
            self.assertTrue((fake_root / "data" / "raw" / "local_runs" / "b9_unit_test" / "perf_policies.csv").is_file())
            self.assertTrue((fake_root / "data" / "raw" / "local_runs" / "b9_unit_test" / "manifest.json").is_file())
            self.assertTrue((fake_root / "data" / "processed" / "b9_unit_test").is_dir())

    def test_timer_normalization_and_start_kvm_observer_allowlist(self) -> None:
        from unittest import mock

        for choice in ("auto", "rdpru", "rdtsc"):
            self.assertEqual(er._normalize_timer_choice(choice), choice)
        for bad_timer in ("rdtsc; uname", "auto' && id", "tsc", ""):
            with self.assertRaises(ValueError):
                er._normalize_timer_choice(bad_timer)

        with (
            mock.patch.object(er.subprocess, "run") as mock_run,
            mock.patch.object(er.subprocess, "Popen") as mock_popen,
        ):
            with self.assertRaises(ValueError):
                er._start_kvm_observer(["ssh", "host"], 18, "rdtsc; uname")
            with self.assertRaises(ValueError):
                er._start_kvm_observer(["ssh", "host"], 0, "rdtsc")
            mock_run.assert_not_called()
            mock_popen.assert_not_called()

            mock_run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            fake_proc = mock.Mock()
            fake_proc.poll.return_value = None
            mock_popen.return_value = fake_proc

            proc = er._start_kvm_observer(["ssh", "host"], 18, "rdpru")
            self.assertIs(proc, fake_proc)
            popen_cmd = mock_popen.call_args[0][0]
            self.assertEqual(popen_cmd[:2], ["ssh", "host"])
            self.assertIn("--n 18 --timer rdpru --clock realtime", popen_cmd[2])


if __name__ == "__main__":
    unittest.main()

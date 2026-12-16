#!/usr/bin/env python3
# Copyright (c) 2026, The casual project. All rights reserved.
#
# This software is licensed under the MIT license, https://opensource.org/licenses/MIT
"""Chaos and soak test harness for Casual Quarkus.

Runs continuous 2PC transactional load against front-app while repeatedly stopping and
restarting backend applications, samples JVM/OS telemetry, verifies all integrity gates,
and writes a self-contained HTML report (report.html) with inline SVG charts.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from casual_topology import (
    DRAIN_TIMEOUT_RE,
    LOG_ERROR_RE,
    MANAGED_CONNECTION_CLASS,
    NETTY_LEAK_RE,
    TRACKED_HISTOGRAM_CLASSES,
    XA_PREPARE_ERROR_RE,
    HarnessError,
    HistogramSample,
    NativeMemorySample,
    PerfCounterSample,
    ThreadDumpSummary,
    Topology,
    install_signal_handlers,
    log_info,
    parse_duration_seconds,
    query_counter,
    read_os_process_metrics,
    sample_class_histogram,
    sample_native_memory,
    sample_perf_counters,
    sample_thread_dump,
    scan_logs,
)
from report_generator import generate_html_report

GREEN = "\033[0;32m"
RED = "\033[0;31m"
RESET = "\033[0m"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run Casual Quarkus chaos and soak tests with 2PC verification and HTML reporting."
    )
    parser.add_argument(
        "duration",
        nargs="?",
        default="2h",
        help="wrk load duration, e.g. 2m, 10m, 1h, 2h (default: 2h)",
    )
    parser.add_argument(
        "concurrency",
        nargs="?",
        type=int,
        default=50,
        help="Number of concurrent HTTP connections (default: 50)",
    )
    parser.add_argument(
        "chaos_interval",
        nargs="?",
        type=int,
        default=60,
        help="Seconds between chaos events (default: 60)",
    )
    parser.add_argument(
        "grace_period",
        nargs="?",
        type=int,
        default=30,
        help="Seconds to wait after SIGTERM before SIGKILL (default: 30)",
    )
    parser.add_argument(
        "mode",
        nargs="?",
        choices=("none", "random-node", "all"),
        default="random-node",
        help="Chaos mode: none (steady-state load only), random-node, or all (default: random-node)",
    )
    parser.add_argument(
        "--restart-pause",
        type=int,
        default=int(os.environ.get("RESTART_PAUSE", "5")),
        help="Seconds to wait between process exit and restart (default: $RESTART_PAUSE or 5)",
    )
    parser.add_argument(
        "--pool-churn",
        action="store_true",
        default=os.environ.get("POOL_CHURN", "").lower() in ("1", "true", "yes"),
        help="Activate the churn JCA pool profile (min-size=0, idle-timeout-minutes=1) and verify idle eviction",
    )
    parser.add_argument(
        "--idle-timeout-minutes",
        type=int,
        default=int(os.environ["IDLE_TIMEOUT_MINUTES"]) if os.environ.get("IDLE_TIMEOUT_MINUTES") else None,
        help="Override IronJacamar pool idle-timeout-minutes for front and node pools (default: 1 in --pool-churn mode)",
    )
    parser.add_argument(
        "--idle-eviction-wait",
        type=int,
        default=int(os.environ["IDLE_EVICTION_WAIT"]) if os.environ.get("IDLE_EVICTION_WAIT") else None,
        help="Max seconds to poll with zero load after wrk in --pool-churn mode (default: 2 * idle_timeout_minutes * 60 + 30)",
    )
    parser.add_argument(
        "--max-error-rate-pct",
        type=float,
        default=float(os.environ["MAX_ERROR_RATE_PCT"]) if os.environ.get("MAX_ERROR_RATE_PCT") else None,
        help="Maximum allowed non-2xx percentage during load (default: 0.0 for mode=none, 1.0 otherwise)",
    )
    parser.add_argument(
        "--max-live-heap-growth-mb",
        type=float,
        default=float(os.environ["MAX_LIVE_HEAP_GROWTH_MB"]) if os.environ.get("MAX_LIVE_HEAP_GROWTH_MB") else None,
        help="Optional fail gate: max post-GC live heap growth in MiB for non-restarted apps (default: informational only)",
    )
    parser.add_argument(
        "--fsync",
        action="store_true",
        default=os.environ.get("OBJECT_STORE_FSYNC", "").lower() in ("1", "true", "yes"),
        help="Enable Narayana ObjectStore disk fsync (disabled by default; in-doubt files remain visible on disk)",
    )
    args = parser.parse_args()

    if args.max_error_rate_pct is None:
        args.max_error_rate_pct = 0.0 if args.mode == "none" else 1.0
    if args.pool_churn and args.idle_timeout_minutes is None:
        args.idle_timeout_minutes = 1
    if args.idle_eviction_wait is None:
        effective_timeout_min = args.idle_timeout_minutes if args.idle_timeout_minutes is not None else 1
        args.idle_eviction_wait = effective_timeout_min * 120 + 30

    parse_duration_seconds(args.duration)
    for name, value in (
        ("concurrency", args.concurrency),
        ("chaos_interval", args.chaos_interval),
        ("grace_period", args.grace_period),
        ("restart_pause", args.restart_pause),
        ("idle_eviction_wait", args.idle_eviction_wait),
    ):
        if value <= 0:
            raise HarnessError(f"{name} must be a positive integer (got {value}).")
    if args.idle_timeout_minutes is not None and args.idle_timeout_minutes <= 0:
        raise HarnessError(f"idle_timeout_minutes must be a positive integer (got {args.idle_timeout_minutes}).")
    if args.max_error_rate_pct < 0.0:
        raise HarnessError(f"max_error_rate_pct must be non-negative (got {args.max_error_rate_pct}).")
    if args.max_live_heap_growth_mb is not None and args.max_live_heap_growth_mb <= 0.0:
        raise HarnessError(f"max_live_heap_growth_mb must be positive (got {args.max_live_heap_growth_mb}).")
    return args


def parse_wrk_metrics(wrk_output: str) -> dict[str, str]:
    metrics: dict[str, str] = {}
    for line in wrk_output.splitlines():
        match = re.match(r"^(WRK_[A-Z0-9_]+):(.*)$", line.strip())
        if match:
            metrics[match.group(1)] = match.group(2).strip()
    return metrics


def format_mib(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "n/a"
    return f"{num_bytes / (1024 * 1024):.1f} MiB"


def status_tag(passed: bool) -> str:
    return f"{GREEN}[PASS]{RESET}" if passed else f"{RED}[FAIL]{RESET}"


def _serialize_histogram(sample: HistogramSample) -> dict[str, Any]:
    return {
        "mc_instances": sample.instances,
        "mc_bytes": sample.bytes_used,
        "total_live_instances": sample.total_live_instances,
        "total_live_bytes": sample.total_live_bytes,
        "rss_bytes": sample.os_metrics.rss_bytes,
        "os_threads": sample.os_metrics.os_threads,
        "fd_count": sample.os_metrics.fd_count,
        "cpu_seconds": sample.os_metrics.cpu_seconds,
        "tracked_classes": {
            cls: {"instances": entry.instances, "bytes_used": entry.bytes_used}
            for cls, entry in sample.tracked_classes.items()
        },
        "top_classes": [
            {"class_name": e.class_name, "instances": e.instances, "bytes_used": e.bytes_used}
            for e in sample.top_classes
        ],
    }


def main() -> int:
    args = parse_args()
    script_dir = Path(__file__).resolve().parent
    base_dir = script_dir.parent
    lua_script = script_dir / "soak-post.lua"
    if not lua_script.is_file():
        raise HarnessError(f"Missing load script: {lua_script}")

    topology = Topology(
        base_dir=base_dir,
        run_prefix="chaos",
        node_name_prefix="chaos",
        grace_period=args.grace_period,
        pool_churn=args.pool_churn,
        idle_timeout_minutes=args.idle_timeout_minutes,
        enable_nmt=True,
        fsync=args.fsync,
        required_executables=("wrk", "java", "jcmd"),
    )
    install_signal_handlers(topology.cleanup_remaining)

    restart_times_file = topology.log_dir / "restart-times.csv"
    with restart_times_file.open("w", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerow(["timestamp", "application", "http_ready_ms", "transactional_ready_ms"])

    jvm_csv_file = topology.log_dir / "jvm-metrics.csv"
    with jvm_csv_file.open("w", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerow(
            [
                "timestamp",
                "elapsed_s",
                "phase",
                "application",
                "pid",
                "rss_bytes",
                "fd_count",
                "os_threads",
                "cpu_seconds",
                "live_heap_bytes",
                "mc_instances",
                "young_gc_count",
                "young_gc_ms",
                "full_gc_count",
                "full_gc_ms",
                "safepoint_ms",
            ]
        )

    print("========================================================")
    print("  CASUAL QUARKUS CHAOS SOAK TEST")
    print("========================================================")
    print(f"Run ID:            {topology.run_id}")
    print(f"Base Directory:    {base_dir}")
    print(f"Log Directory:     {topology.log_dir}")
    print(f"Duration:          {args.duration}")
    print(f"Concurrency:       {args.concurrency}")
    print(f"Chaos Interval:    {args.chaos_interval}s")
    print(f"Grace Period:      {args.grace_period}s")
    print(f"Chaos Mode:        {args.mode}")
    print(f"Restart Pause:     {args.restart_pause}s")
    print(f"Pool Churn Mode:   {args.pool_churn}")
    if args.idle_timeout_minutes is not None:
        print(f"Pool Idle Timeout: {args.idle_timeout_minutes}m (eviction poll limit: {args.idle_eviction_wait}s)")
    print(f"Max Error Rate:    {args.max_error_rate_pct}%")
    if args.max_live_heap_growth_mb is not None:
        print(f"Max Heap Growth:   {args.max_live_heap_growth_mb:.1f} MiB")
    print(f"Object Stores:     {topology.store_root} (fsync={'on' if args.fsync else 'off'})")
    print("========================================================", flush=True)

    probe_success_count = 0
    run_origin = time.monotonic()
    timeseries_rows: list[dict[str, Any]] = []
    restart_events: list[dict[str, Any]] = []
    peak_rss: dict[str, int] = {}
    peak_fds: dict[str, int] = {}
    peak_threads: dict[str, int] = {}

    def track_peaks(key: str, rss: int | None, fds: int | None, threads: int | None) -> None:
        if rss is not None:
            peak_rss[key] = max(peak_rss.get(key, 0), rss)
        if fds is not None:
            peak_fds[key] = max(peak_fds.get(key, 0), fds)
        if threads is not None:
            peak_threads[key] = max(peak_threads.get(key, 0), threads)

    def append_timeseries(
        phase: str,
        key: str,
        pid: int,
        rss: int | None,
        fds: int | None,
        threads: int | None,
        cpu_s: float | None,
        live_heap: int | None,
        mc_instances: int | None,
        perf: PerfCounterSample | None,
    ) -> None:
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        elapsed = round(time.monotonic() - run_origin, 2)
        track_peaks(key, rss, fds, threads)
        row = {
            "timestamp": ts,
            "elapsed_s": elapsed,
            "phase": phase,
            "application": key,
            "pid": pid,
            "rss_bytes": rss,
            "fd_count": fds,
            "os_threads": threads,
            "cpu_seconds": round(cpu_s, 3) if cpu_s is not None else None,
            "live_heap_bytes": live_heap,
            "mc_instances": mc_instances,
            "young_gc_count": perf.young_gc_count if perf else None,
            "young_gc_ms": round(perf.young_gc_ms, 2) if perf else None,
            "full_gc_count": perf.full_gc_count if perf else None,
            "full_gc_ms": round(perf.full_gc_ms, 2) if perf else None,
            "safepoint_ms": round(perf.safepoint_ms, 2) if perf else None,
        }
        timeseries_rows.append(row)
        with jvm_csv_file.open("a", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerow(
                ["" if row[col] is None else row[col] for col in row]
            )

    def record_full_histograms(
        phase: str, keys: tuple[str, ...] = Topology.APP_ORDER
    ) -> tuple[dict[str, HistogramSample], dict[str, PerfCounterSample]]:
        hist_samples: dict[str, HistogramSample] = {}
        perf_samples: dict[str, PerfCounterSample] = {}
        for key in keys:
            proc = topology.processes[key]
            # Sample read-only PerfCounters BEFORE GC.class_histogram so we don't inflate full_gc_count with our own diagnostic GC
            perf = sample_perf_counters(proc.pid)
            hist = sample_class_histogram(proc.pid, MANAGED_CONNECTION_CLASS)
            hist_samples[key] = hist
            perf_samples[key] = perf
            append_timeseries(
                phase=phase,
                key=key,
                pid=proc.pid,
                rss=hist.os_metrics.rss_bytes,
                fds=hist.os_metrics.fd_count,
                threads=hist.os_metrics.os_threads,
                cpu_s=hist.os_metrics.cpu_seconds,
                live_heap=hist.total_live_bytes,
                mc_instances=hist.instances,
                perf=perf,
            )
        return hist_samples, perf_samples

    def record_lightweight_telemetry(phase: str, keys: tuple[str, ...] = Topology.APP_ORDER) -> None:
        """Captures /proc metrics + read-only PerfCounters with zero JVM stop-the-world pause."""
        for key in keys:
            proc = topology.processes.get(key)
            if proc is None or not proc.is_running():
                continue
            osm = read_os_process_metrics(proc.pid)
            try:
                perf = sample_perf_counters(proc.pid)
            except HarnessError:
                perf = None
            append_timeseries(
                phase=phase,
                key=key,
                pid=proc.pid,
                rss=osm.rss_bytes,
                fds=osm.fd_count,
                threads=osm.os_threads,
                cpu_s=osm.cpu_seconds,
                live_heap=None,
                mc_instances=None,
                perf=perf,
            )

    def restart_and_wait(app_key: str) -> None:
        nonlocal probe_success_count
        spec = topology.specs[app_key]
        started = time.monotonic()
        elapsed_at_restart = round(started - run_origin, 2)
        topology.start(app_key)
        topology.wait_for_http_listener(spec.http_port)
        http_ready_ms = int((time.monotonic() - started) * 1000)
        topology.wait_for_endpoint()
        probe_success_count += 1
        tx_ready_ms = int((time.monotonic() - started) * 1000)
        log_info(
            f"[CHAOS] {spec.display_name} HTTP listener became ready in "
            f"{http_ready_ms // 1000}.{http_ready_ms % 1000:03d} seconds; "
            f"transactional readiness passed in {tx_ready_ms // 1000}.{tx_ready_ms % 1000:03d} seconds."
        )
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        restart_events.append(
            {
                "timestamp": ts,
                "elapsed_s": elapsed_at_restart,
                "application": spec.display_name,
                "http_ready_ms": http_ready_ms,
                "transactional_ready_ms": tx_ready_ms,
            }
        )
        with restart_times_file.open("a", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerow([ts, spec.display_name, http_ready_ms, tx_ready_ms])

    try:
        # 1. Start full reverse-outbound topology and verify initial cold-start request
        print("\n--- Starting Reverse Outbound Topology ---", flush=True)
        topology.start_all()
        topology.wait_for_initial_topology(wait_for_registered_entries=True)

        cold_code = topology.send_transactional_request(timeout=5.0)
        if cold_code != 200:
            raise HarnessError(
                f"First cold-start transactional request returned HTTP {cold_code} (expected 200); "
                f"inspect {topology.log_dir}."
            )
        log_info("Initial cold-start transactional request succeeded (HTTP 200).")

        # Snapshot baseline committed counters and full JVM/OS metrics before load starts
        run_origin = time.monotonic()
        pre_front = query_counter(8080)
        pre_db1 = query_counter(8083)
        pre_db2 = query_counter(8084)
        baseline_pids = {k: topology.processes[k].pid for k in Topology.APP_ORDER}
        baseline_hist, baseline_perf = record_full_histograms("baseline", Topology.APP_ORDER)
        baseline_nmt: dict[str, NativeMemorySample | None] = {
            k: sample_native_memory(topology.processes[k].pid) for k in Topology.APP_ORDER
        }

        # 2. Launch wrk load generator
        print(f"\n--- Starting Load Generator (wrk: {args.concurrency} connections for {args.duration}) ---", flush=True)
        wrk_out_path = topology.log_dir / "wrk.log"
        wrk_err_path = topology.log_dir / "wrk_errors.log"
        threads = min(args.concurrency, 4)
        wrk_env = os.environ.copy()
        wrk_env["WRK_BODY_FILE"] = str(topology.data_file)
        wrk_env["WRK_ERROR_FILE"] = str(wrk_err_path)

        wrk_log_fh = wrk_out_path.open("wb")
        wrk_proc = subprocess.Popen(
            [
                "wrk",
                f"-t{threads}",
                f"-c{args.concurrency}",
                f"-d{args.duration}",
                "--timeout",
                "10s",
                "-s",
                str(lua_script),
                "http://localhost:8080/casualcallersync/counter",
            ],
            cwd=base_dir,
            env=wrk_env,
            stdout=wrk_log_fh,
            stderr=subprocess.STDOUT,
        )
        topology.aux_processes.append(wrk_proc)

        # 3. Chaos / telemetry loop while wrk is running
        if args.mode == "none":
            print(
                f"\n--- Steady-State Load Mode (no chaos restarts; sampling telemetry every {args.chaos_interval}s) ---",
                flush=True,
            )
        else:
            print(f"\n--- Initiating Chaos Events every {args.chaos_interval}s (Mode: {args.mode}) ---", flush=True)
        step = 0
        while wrk_proc.poll() is None:
            sleep_until = time.monotonic() + args.chaos_interval
            while time.monotonic() < sleep_until and wrk_proc.poll() is None:
                time.sleep(min(0.5, max(0.0, sleep_until - time.monotonic())))
            if wrk_proc.poll() is not None:
                break

            topology.assert_all_running()
            step += 1

            if args.mode == "none":
                record_lightweight_telemetry(f"sample-{step}")
                continue
            elif args.mode == "random-node":
                target = random.choice(("node1", "node2"))
                label = topology.specs[target].display_name
                log_info(f"=== Chaos Event #{step}: Terminate & Restart {label} ===")
                topology.stop(target)
                time.sleep(args.restart_pause)
                restart_and_wait(target)
            else:
                action = step % 5
                if action in (1, 2, 3, 4):
                    target = ("node1", "node2", "db1", "db2")[action - 1]
                    label = topology.specs[target].display_name
                    log_info(f"=== Chaos Event #{step}: Terminate & Restart {label} ===")
                    topology.stop(target)
                    time.sleep(args.restart_pause)
                    restart_and_wait(target)
                else:
                    log_info(f"=== Chaos Event #{step}: Rolling restart of both Nodes ===")
                    topology.stop("node1")
                    time.sleep(4)
                    restart_and_wait("node1")
                    topology.stop("node2")
                    time.sleep(4)
                    restart_and_wait("node2")

            # Record zero-STW OS + PerfCounter snapshot after each chaos cycle
            record_lightweight_telemetry(f"chaos-step-{step}")

        wrk_status = wrk_proc.wait()
        wrk_log_fh.close()
        if wrk_status != 0:
            raise HarnessError(f"wrk exited with status {wrk_status}; inspect {wrk_out_path}.")
        if args.mode != "none" and step <= 0:
            raise HarnessError("No chaos events occurred; increase duration or reduce chaos interval.")

        wrk_text = wrk_out_path.read_text(encoding="utf-8", errors="replace")
        metrics = parse_wrk_metrics(wrk_text)
        if "WRK_SUCCESS" not in metrics or "WRK_TOTAL" not in metrics:
            raise HarnessError(f"wrk did not emit machine-readable metrics; inspect {wrk_out_path}.")

        wrk_success = int(metrics["WRK_SUCCESS"])
        wrk_total = int(metrics["WRK_TOTAL"])
        wrk_rps = float(metrics.get("WRK_RPS", "0.0"))
        wrk_sock_err = int(metrics.get("WRK_SOCK_ERR", "0"))
        if wrk_success <= 0:
            raise HarnessError("No successful responses were recorded under load.")

        # Allow any final in-flight request from wrk teardown to finish committing
        time.sleep(1.0)
        post_front = query_counter(8080)
        post_db1 = query_counter(8083)
        post_db2 = query_counter(8084)

        # Sample full post-load histograms + PerfCounters
        post_load_hist, post_load_perf = record_full_histograms("post-load", Topology.APP_ORDER)

        if args.pool_churn:
            mc_limits = {"front": 2, "node1": 2, "node2": 2}
        else:
            mc_limits = {"front": 10050, "node1": 5050, "node2": 5050}

        final_hist = dict(post_load_hist)
        final_perf = dict(post_load_perf)
        idle_cpu_pct: dict[str, float | None] = {k: None for k in Topology.APP_ORDER}

        if args.pool_churn:
            log_info(
                f"Pool churn verification: polling up to {args.idle_eviction_wait}s with zero traffic "
                "for IronJacamar idle eviction..."
            )
            idle_start_wall = time.monotonic()
            idle_start_cpu = {k: read_os_process_metrics(topology.processes[k].pid).cpu_seconds for k in Topology.APP_ORDER}
            eviction_deadline = idle_start_wall + args.idle_eviction_wait
            while time.monotonic() < eviction_deadline:
                if all(final_hist[k].instances <= mc_limits[k] for k in ("front", "node1", "node2")):
                    break
                time.sleep(min(10.0, max(0.0, eviction_deadline - time.monotonic())))
                topology.assert_all_running()
                poll_h, poll_p = record_full_histograms("idle-eviction-poll", ("front", "node1", "node2"))
                final_hist.update(poll_h)
                final_perf.update(poll_p)
            idle_wall_elapsed = max(time.monotonic() - idle_start_wall, 0.001)
            for k in Topology.APP_ORDER:
                end_cpu = read_os_process_metrics(topology.processes[k].pid).cpu_seconds
                start_cpu = idle_start_cpu[k]
                if start_cpu is not None and end_cpu is not None and end_cpu >= start_cpu:
                    idle_cpu_pct[k] = round(((end_cpu - start_cpu) / idle_wall_elapsed) * 100.0, 2)
            db_h, db_p = record_full_histograms("post-idle-eviction", ("db1", "db2"))
            final_hist.update(db_h)
            final_perf.update(db_p)

        final_pids = {k: topology.processes[k].pid for k in Topology.APP_ORDER}
        final_nmt: dict[str, NativeMemorySample | None] = {
            k: sample_native_memory(topology.processes[k].pid) for k in Topology.APP_ORDER
        }
        final_threads: dict[str, ThreadDumpSummary] = {
            k: sample_thread_dump(topology.processes[k].pid) for k in Topology.APP_ORDER
        }

        # 4. Orderly shutdown of topology
        print("\n--- Performing Orderly Shutdown of Topology ---", flush=True)
        topology.stop_all_orderly()

        # 5. Verification & Report
        print("\n========================================================")
        print("  TEST RESULTS & TRANSACTION INTEGRITY VERIFICATION")
        print("========================================================")

        gates: list[dict[str, Any]] = []

        in_doubt_files = topology.collect_in_doubt_files()
        in_doubt_ok = len(in_doubt_files) == 0
        gates.append(
            {
                "name": "ObjectStore In-Doubt Transactions",
                "passed": in_doubt_ok,
                "detail": "0 in-doubt files" if in_doubt_ok else f"{len(in_doubt_files)} in-doubt files remain",
            }
        )
        if in_doubt_ok:
            print(f"{status_tag(True)} Zero in-doubt transactions detected in ObjectStore!")
        else:
            print(f"{status_tag(False)} Found {len(in_doubt_files)} in-doubt transactions in ObjectStore:")
            for f in in_doubt_files:
                print(f"  {f}")

        # Reverse outbound multi-client distribution
        db_total_hits = post_db1 + post_db2
        db_dist_ok = post_db1 > 0 and post_db2 > 0
        db1_pct = (post_db1 * 100) // db_total_hits if db_total_hits > 0 else 0
        db2_pct = (post_db2 * 100) // db_total_hits if db_total_hits > 0 else 0
        print("\n--- Reverse Outbound Multi-Client Verification ---")
        db_dist_detail = f"db1={post_db1} (~{db1_pct}%), db2={post_db2} (~{db2_pct}%), total={db_total_hits}"
        gates.append({"name": "Reverse Outbound Multi-Client", "passed": db_dist_ok, "detail": db_dist_detail})
        print(f"{status_tag(db_dist_ok)} {db_dist_detail}")

        # 2PC Commit Accounting Verification
        print("\n--- 2PC Commit Accounting Verification ---")
        expected_min = wrk_success + probe_success_count
        expected_max = expected_min + args.concurrency
        front_delta = post_front - pre_front
        db_delta = (post_db1 - pre_db1) + (post_db2 - pre_db2)
        front_bounds_ok = expected_min <= front_delta <= expected_max
        if args.mode in ("random-node", "none"):
            atomic_2pc_ok = post_front == db_total_hits
            accounting_ok = front_bounds_ok and atomic_2pc_ok
            accounting_detail = (
                f"front={post_front}, db1+db2={db_total_hits} "
                f"(delta={front_delta}, wrk_success+probes={expected_min}, allowed_max={expected_max})"
            )
        else:
            accounting_ok = front_bounds_ok
            accounting_detail = (
                f"front_delta={front_delta} (wrk_success+probes={expected_min}, allowed_max={expected_max}; "
                f"db_delta={db_delta})"
            )
        gates.append({"name": "2PC Commit Accounting", "passed": accounting_ok, "detail": accounting_detail})
        print(f"{status_tag(accounting_ok)} {accounting_detail}")

        # ManagedConnection / ErrorInformer leak verification
        print("\n--- ManagedConnection Retention Verification ---")
        mc_ok = all(final_hist[k].instances <= mc_limits[k] for k in ("front", "node1", "node2"))
        summary_parts = [
            f"{k}={final_hist[k].instances} (limit={mc_limits[k]}, post-load={post_load_hist[k].instances})"
            for k in ("front", "node1", "node2")
        ]
        mc_detail = ", ".join(summary_parts)
        gates.append({"name": "ManagedConnection Retention", "passed": mc_ok, "detail": mc_detail})
        print(f"{status_tag(mc_ok)} Live {MANAGED_CONNECTION_CLASS} instances: {mc_detail}")

        # Memory, FD, Thread & Idle CPU summary
        print("\n--- JVM & OS Telemetry Summary ---")
        heap_growth_ok = True
        heap_violations: list[str] = []
        for key in Topology.SHUTDOWN_ORDER:
            base = baseline_hist[key]
            fin = final_hist[key]
            pc = final_perf[key]
            restarted = baseline_pids[key] != final_pids[key]
            delta_mb = (fin.total_live_bytes - base.total_live_bytes) / (1024 * 1024)
            tag = " (restarted)" if restarted else ""
            idle_str = f" | idleCPU={idle_cpu_pct[key]:.2f}%" if idle_cpu_pct[key] is not None else ""
            print(
                f"  {key:5s}: heap {format_mib(base.total_live_bytes)} -> {format_mib(fin.total_live_bytes)} "
                f"({delta_mb:+.1f} MiB) | RSS {format_mib(base.rss_bytes)} -> {format_mib(fin.rss_bytes)} "
                f"(peak {format_mib(peak_rss.get(key))}) | FDs {base.os_metrics.fd_count}->{fin.os_metrics.fd_count} "
                f"(peak {peak_fds.get(key)}) | thr {base.os_metrics.os_threads}->{fin.os_metrics.os_threads} "
                f"| YGC {pc.young_gc_count} ({pc.young_gc_ms:.0f}ms) FGC {pc.full_gc_count} ({pc.full_gc_ms:.0f}ms)"
                f"{idle_str}{tag}"
            )
            if (
                args.max_live_heap_growth_mb is not None
                and not restarted
                and delta_mb > args.max_live_heap_growth_mb
            ):
                heap_growth_ok = False
                heap_violations.append(f"{key} (+{delta_mb:.1f} MiB > {args.max_live_heap_growth_mb:.1f} MiB)")
        if args.max_live_heap_growth_mb is not None:
            heap_detail = (
                f"All non-restarted apps within +{args.max_live_heap_growth_mb:.1f} MiB"
                if heap_growth_ok
                else ", ".join(heap_violations)
            )
            gates.append({"name": "Live Heap Growth", "passed": heap_growth_ok, "detail": heap_detail})
            print(f"{status_tag(heap_growth_ok)} {heap_detail}")

        # Thread deadlock check
        print("\n--- Thread Deadlock Verification ---")
        total_deadlocks = sum(final_threads[k].deadlock_count for k in Topology.APP_ORDER)
        deadlocks_ok = total_deadlocks == 0
        blocked_summary = ", ".join(
            f"{k}={final_threads[k].state_counts.get('BLOCKED', 0)}" for k in Topology.SHUTDOWN_ORDER
        )
        dl_detail = f"deadlocks={total_deadlocks}; BLOCKED threads at idle: {blocked_summary}"
        gates.append({"name": "Thread Deadlocks", "passed": deadlocks_ok, "detail": dl_detail})
        print(f"{status_tag(deadlocks_ok)} {dl_detail}")

        # Graceful shutdown & drain timeout verification
        print("\n--- Graceful Shutdown Verification ---")
        drain_timeouts = scan_logs(topology.log_dir, DRAIN_TIMEOUT_RE)
        shutdown_ok = topology.hard_kill_count == 0 and len(drain_timeouts) == 0
        shutdown_detail = f"hard_kills={topology.hard_kill_count}, drain_timeouts={len(drain_timeouts)}"
        gates.append({"name": "Graceful Shutdown & Drain", "passed": shutdown_ok, "detail": shutdown_detail})
        print(f"{status_tag(shutdown_ok)} {shutdown_detail}")
        for finding in drain_timeouts[:10]:
            print(f"  {finding.log_name}:{finding.line_number}: {finding.line}")

        # Netty Resource Leak Verification
        print("\n--- Netty Resource Leak Verification ---")
        leaks = scan_logs(topology.log_dir, NETTY_LEAK_RE)
        leaks_ok = len(leaks) == 0
        gates.append(
            {
                "name": "Netty Resource Leaks",
                "passed": leaks_ok,
                "detail": "0 leak warnings" if leaks_ok else f"{len(leaks)} leak warnings",
            }
        )
        print(f"{status_tag(leaks_ok)} Found {len(leaks)} Netty resource leak warnings")
        for finding in leaks[:10]:
            print(f"  {finding.log_name}:{finding.line_number}: {finding.line}")

        # XA Prepare/Commit Error Verification
        print("\n--- XA Prepare/Commit Error Verification ---")
        xa_errors = scan_logs(topology.log_dir, XA_PREPARE_ERROR_RE)
        xa_ok = len(xa_errors) == 0
        gates.append(
            {
                "name": "XA Prepare/Commit Errors",
                "passed": xa_ok,
                "detail": "0 unexpected XA errors" if xa_ok else f"{len(xa_errors)} XA errors",
            }
        )
        print(f"{status_tag(xa_ok)} Found {len(xa_errors)} unexpected XA prepare/commit errors")
        for finding in xa_errors[:10]:
            print(f"  {finding.log_name}:{finding.line_number}: {finding.line}")

        # Application Log Error / Unexpected Exception Verification
        print("\n--- Application Log Error Verification ---")
        log_errors = scan_logs(topology.log_dir, LOG_ERROR_RE)
        log_errors_ok = len(log_errors) == 0
        gates.append(
            {
                "name": "Application Log Errors",
                "passed": log_errors_ok,
                "detail": "0 ERROR/SEVERE/exception lines" if log_errors_ok else f"{len(log_errors)} error lines",
            }
        )
        print(f"{status_tag(log_errors_ok)} Found {len(log_errors)} ERROR/SEVERE/exception log lines")
        for finding in log_errors[:10]:
            print(f"  {finding.log_name}:{finding.line_number}: {finding.line}")

        # HTTP Error & Socket Error Verification
        print("\n--- HTTP & Load Error Verification ---")
        non_2xx_lines: list[str] = []
        if wrk_err_path.is_file():
            non_2xx_lines = wrk_err_path.read_text(encoding="utf-8", errors="replace").splitlines()
        non_2xx_count = len(non_2xx_lines)
        http_500_lines = [line for line in non_2xx_lines if line.startswith("HTTP 500:")]
        http_500_count = len(http_500_lines)
        error_rate_pct = (non_2xx_count * 100.0 / wrk_total) if wrk_total > 0 else 0.0
        http_ok = wrk_sock_err == 0 and http_500_count == 0 and error_rate_pct <= args.max_error_rate_pct
        http_detail = (
            f"wrk_sock_err={wrk_sock_err}, http_500={http_500_count}, "
            f"non_2xx={non_2xx_count}/{wrk_total} ({error_rate_pct:.4f}%, limit={args.max_error_rate_pct:.2f}%)"
        )
        gates.append({"name": "HTTP & Load Errors", "passed": http_ok, "detail": http_detail})
        print(f"{status_tag(http_ok)} {http_detail}")
        if http_500_lines:
            print("Sample HTTP 500 errors:")
            for line in http_500_lines[:5]:
                print(f"  {line}")

        all_passed = all(g["passed"] for g in gates)

        # Persist metrics.json and generate self-contained HTML report
        apps_payload: dict[str, Any] = {}
        for key in Topology.SHUTDOWN_ORDER:
            apps_payload[key] = {
                "restarted": baseline_pids[key] != final_pids[key],
                "baseline_pid": baseline_pids[key],
                "final_pid": final_pids[key],
                "baseline": _serialize_histogram(baseline_hist[key]),
                "post_load": _serialize_histogram(post_load_hist[key]),
                "final": _serialize_histogram(final_hist[key]),
                "perf_baseline": dataclasses.asdict(baseline_perf[key]),
                "perf_final": dataclasses.asdict(final_perf[key]),
                "nmt_baseline": dataclasses.asdict(baseline_nmt[key]) if baseline_nmt[key] else None,
                "nmt_final": dataclasses.asdict(final_nmt[key]) if final_nmt[key] else None,
                "threads_final": dataclasses.asdict(final_threads[key]),
                "peak_rss_bytes": peak_rss.get(key),
                "peak_fd_count": peak_fds.get(key),
                "peak_os_threads": peak_threads.get(key),
                "idle_cpu_pct": idle_cpu_pct[key],
            }

        report_payload = {
            "overall_passed": all_passed,
            "run": {
                "run_id": topology.run_id,
                "duration": args.duration,
                "concurrency": args.concurrency,
                "chaos_interval": args.chaos_interval,
                "grace_period": args.grace_period,
                "mode": args.mode,
                "restart_pause": args.restart_pause,
                "pool_churn": args.pool_churn,
                "idle_timeout_minutes": args.idle_timeout_minutes,
                "chaos_events": step,
            },
            "wrk": {
                "success": wrk_success,
                "total": wrk_total,
                "rps": wrk_rps,
                "sock_err": wrk_sock_err,
                "http_500": http_500_count,
                "non_2xx": non_2xx_count,
                "error_rate_pct": error_rate_pct,
                "raw_output": wrk_text,
            },
            "counters": {
                "pre_front": pre_front,
                "post_front": post_front,
                "pre_db1": pre_db1,
                "post_db1": post_db1,
                "pre_db2": pre_db2,
                "post_db2": post_db2,
                "db1_pct": db1_pct,
                "db2_pct": db2_pct,
                "probe_successes": probe_success_count,
            },
            "gates": gates,
            "tracked_classes": list(TRACKED_HISTOGRAM_CLASSES),
            "apps": apps_payload,
            "restarts": restart_events,
            "timeseries": timeseries_rows,
        }
        metrics_json_path = topology.log_dir / "metrics.json"
        metrics_json_path.write_text(json.dumps(report_payload, indent=2), encoding="utf-8")
        report_html_path = generate_html_report(report_payload, topology.log_dir / "report.html")

        print("\n--- wrk Load Summary ---")
        print(wrk_text.rstrip("\r\n"))

        if non_2xx_lines:
            print(f"\nRecorded {non_2xx_count} non-2xx responses during failure windows (see {wrk_err_path}).")
            print("Sample errors:")
            for line in non_2xx_lines[:5]:
                print(f"  {line}")

        print(f"\nHTML report:       {report_html_path}")
        print(f"Logs preserved at: {topology.log_dir}")
        print("========================================================")

        return 0 if all_passed else 1
    finally:
        topology.cleanup_remaining()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except HarnessError as err:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)

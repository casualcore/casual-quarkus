#!/usr/bin/env python3
# Copyright (c) 2026, The casual project. All rights reserved.
#
# This software is licensed under the MIT license, https://opensource.org/licenses/MIT
"""Stepped-concurrency load test harness for Casual Quarkus.

Launches the 5-application reverse-outbound topology (front + 2 nodes + 2 dbs), runs wrk across
configured concurrency levels, samples JVM/OS telemetry without pausing load, verifies 2PC commit
accounting and integrity gates, and writes a self-contained HTML report (report.html) with inline
SVG scaling and telemetry charts.

Pass --attach to run the same concurrency ramp and HTML report against an already-running topology
without launching or stopping applications.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from casual_topology import (
    DRAIN_TIMEOUT_RE,
    LOG_ERROR_RE,
    NETTY_LEAK_RE,
    TRACKED_HISTOGRAM_CLASSES,
    XA_PREPARE_ERROR_RE,
    HarnessError,
    HistogramSample,
    PerfCounterSample,
    ThreadDumpSummary,
    Topology,
    install_signal_handlers,
    log_info,
    parse_duration_seconds,
    query_counter,
    read_os_process_metrics,
    sample_class_histogram,
    sample_perf_counters,
    sample_thread_dump,
    scan_logs,
)
from report_generator import generate_load_html_report

GREEN = "\033[0;32m"
RED = "\033[0;31m"
RESET = "\033[0m"

DEFAULT_CONCURRENCY_LEVELS = (10, 50, 100, 200, 300, 500, 1000)
LATENCY_LINE_RE = re.compile(r"^\s*Latency\s+(\S+)\s+(\S+)\s+(\S+)", re.MULTILINE)
DURATION_VAL_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(us|ms|s|m)$")


def status_tag(passed: bool) -> str:
    return f"{GREEN}[PASS]{RESET}" if passed else f"{RED}[FAIL]{RESET}"


def parse_latency_ms(raw: str | None) -> float | None:
    if not raw:
        return None
    match = DURATION_VAL_RE.match(raw.strip())
    if not match:
        return None
    val = float(match.group(1))
    unit = match.group(2)
    if unit == "us":
        return round(val / 1000.0, 3)
    if unit == "ms":
        return round(val, 3)
    if unit == "s":
        return round(val * 1000.0, 3)
    return round(val * 60000.0, 3)


def parse_concurrency_levels(raw: str) -> list[int]:
    levels: list[int] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            value = int(token)
        except ValueError as exc:
            raise HarnessError(f"Invalid concurrency level {token!r}; expected positive integer.") from exc
        if value <= 0:
            raise HarnessError(f"Concurrency level must be positive (got {value}).")
        levels.append(value)
    if not levels:
        raise HarnessError("At least one concurrency level must be specified.")
    return levels


def parse_wrk_metrics(wrk_output: str) -> dict[str, str]:
    metrics: dict[str, str] = {}
    for line in wrk_output.splitlines():
        if line.startswith("WRK_") and ":" in line:
            key, val = line.split(":", 1)
            metrics[key.strip()] = val.strip()
    match = LATENCY_LINE_RE.search(wrk_output)
    if match:
        metrics["LATENCY_AVG"] = match.group(1)
        metrics["LATENCY_STDEV"] = match.group(2)
        metrics["LATENCY_MAX"] = match.group(3)
    return metrics


def _serialize_histogram(sample: HistogramSample) -> dict[str, Any]:
    return {
        "instances": sample.instances,
        "bytes_used": sample.bytes_used,
        "total_live_instances": sample.total_live_instances,
        "total_live_bytes": sample.total_live_bytes,
        "rss_bytes": sample.rss_bytes,
        "os_threads": sample.os_metrics.os_threads,
        "fd_count": sample.os_metrics.fd_count,
        "cpu_seconds": sample.os_metrics.cpu_seconds,
        "tracked_classes": {k: dataclasses.asdict(v) for k, v in sample.tracked_classes.items()},
        "top_classes": [dataclasses.asdict(c) for c in sample.top_classes],
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run stepped-concurrency load tests on the Casual Quarkus 5-app topology with HTML reporting."
    )
    parser.add_argument(
        "duration",
        nargs="?",
        default="5s",
        help="wrk load duration per concurrency level, e.g. 5s, 30s, 1m (default: 5s)",
    )
    parser.add_argument(
        "--concurrency",
        default=",".join(str(c) for c in DEFAULT_CONCURRENCY_LEVELS),
        help="Comma-separated concurrency levels (default: 10,50,100,200,300,500,1000)",
    )
    parser.add_argument(
        "--service",
        default="counter",
        help="Target service name under /casualcallersync/ (default: counter)",
    )
    parser.add_argument(
        "--data-file",
        default=None,
        help="Path to binary request payload (default: example/curl-data)",
    )
    parser.add_argument(
        "--timeout",
        default="10s",
        help="wrk per-request socket timeout (default: 10s)",
    )
    parser.add_argument(
        "--pause",
        type=float,
        default=2.0,
        help="Seconds to pause between concurrency levels (default: 2)",
    )
    parser.add_argument(
        "--grace-period",
        type=int,
        default=30,
        help="Seconds to wait after SIGTERM before SIGKILL in managed mode (default: 30)",
    )
    parser.add_argument(
        "--attach",
        action="store_true",
        help="Run against an already-running topology on localhost:8080 instead of starting/stopping apps",
    )
    parser.add_argument(
        "--fsync",
        action="store_true",
        help="Enable Narayana ObjectStore disk fsync in managed mode (disabled by default for local load tests)",
    )
    args = parser.parse_args()

    parse_duration_seconds(args.duration)
    parse_duration_seconds(args.timeout)
    args.concurrency_levels = parse_concurrency_levels(args.concurrency)
    if args.pause < 0:
        raise HarnessError(f"--pause must be non-negative (got {args.pause}).")
    if args.grace_period <= 0:
        raise HarnessError(f"--grace-period must be positive (got {args.grace_period}).")
    return args


def probe_endpoint(url: str, data_file: Path, timeout: float = 5.0) -> int:
    payload = data_file.read_bytes()
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/casual-x-octet"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)
    except (urllib.error.URLError, OSError) as exc:
        raise HarnessError(f"Endpoint not reachable at {url}: {exc}") from exc


def run_step(
    *,
    concurrency: int,
    duration: str,
    timeout: str,
    url: str,
    data_file: Path,
    lua_script: Path,
    base_dir: Path,
    log_dir: Path,
) -> dict[str, Any]:
    threads = min(concurrency, 4)
    wrk_log = log_dir / f"wrk-c{concurrency}.log"
    err_log = log_dir / f"wrk-errors-c{concurrency}.log"

    wrk_env = os.environ.copy()
    wrk_env["WRK_BODY_FILE"] = str(data_file)
    wrk_env["WRK_ERROR_FILE"] = str(err_log)

    proc = subprocess.run(
        [
            "wrk",
            f"-t{threads}",
            f"-c{concurrency}",
            f"-d{duration}",
            "--timeout",
            timeout,
            "-s",
            str(lua_script),
            url,
        ],
        cwd=base_dir,
        env=wrk_env,
        capture_output=True,
        text=True,
        check=False,
    )
    wrk_output = proc.stdout + proc.stderr
    wrk_log.write_text(wrk_output, encoding="utf-8")

    metrics = parse_wrk_metrics(wrk_output)
    total_req = int(metrics.get("WRK_TOTAL", "0"))
    success_req = int(metrics.get("WRK_SUCCESS", "0"))
    rps = float(metrics.get("WRK_RPS", "0.0"))
    duration_s = float(metrics.get("WRK_DURATION", "0.0"))
    sock_err = int(metrics.get("WRK_SOCK_ERR", "0"))
    avg_lat = metrics.get("LATENCY_AVG", "n/a")
    stdev_lat = metrics.get("LATENCY_STDEV", "n/a")
    max_lat = metrics.get("LATENCY_MAX", "n/a")

    non_2xx = 0
    if err_log.is_file():
        non_2xx = len(err_log.read_text(encoding="utf-8", errors="replace").splitlines())

    passed = proc.returncode == 0 and total_req > 0 and non_2xx == 0 and sock_err == 0
    return {
        "concurrency": concurrency,
        "threads": threads,
        "exit_code": proc.returncode,
        "passed": passed,
        "total_req": total_req,
        "success_req": success_req,
        "rps": rps,
        "duration_s": duration_s,
        "avg_latency": avg_lat,
        "stdev_latency": stdev_lat,
        "max_latency": max_lat,
        "avg_latency_ms": parse_latency_ms(avg_lat),
        "max_latency_ms": parse_latency_ms(max_lat),
        "non_2xx": non_2xx,
        "sock_err": sock_err,
        "raw_output": wrk_output,
    }


def run_load_ramp(
    *,
    args: argparse.Namespace,
    url: str,
    data_file: Path,
    lua_script: Path,
    base_dir: Path,
    log_dir: Path,
    topology: Topology | None,
    on_step_done: Any = None,
) -> list[dict[str, Any]]:
    results_csv = log_dir / "load-results.csv"
    with results_csv.open("w", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerow(
            [
                "concurrency",
                "threads",
                "passed",
                "total_req",
                "success_req",
                "rps",
                "duration_s",
                "avg_latency",
                "stdev_latency",
                "max_latency",
                "non_2xx",
                "sock_err",
            ]
        )

    results: list[dict[str, Any]] = []
    for idx, concurrency in enumerate(args.concurrency_levels):
        if topology is not None:
            topology.assert_all_running()

        res = run_step(
            concurrency=concurrency,
            duration=args.duration,
            timeout=args.timeout,
            url=url,
            data_file=data_file,
            lua_script=lua_script,
            base_dir=base_dir,
            log_dir=log_dir,
        )
        results.append(res)
        with results_csv.open("a", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerow(
                [
                    res["concurrency"],
                    res["threads"],
                    res["passed"],
                    res["total_req"],
                    res["success_req"],
                    f"{res['rps']:.2f}",
                    f"{res['duration_s']:.3f}",
                    res["avg_latency"],
                    res["stdev_latency"],
                    res["max_latency"],
                    res["non_2xx"],
                    res["sock_err"],
                ]
            )

        tag = status_tag(bool(res["passed"]))
        print(
            f"  c={concurrency:<4d} {tag}  "
            f"{res['rps']:8.2f} req/s | avg={str(res['avg_latency']):<8s} max={str(res['max_latency']):<8s} | "
            f"reqs={res['total_req']} non_2xx={res['non_2xx']} sock_err={res['sock_err']}",
            flush=True,
        )

        if on_step_done is not None:
            on_step_done(concurrency)

        if idx < len(args.concurrency_levels) - 1 and args.pause > 0:
            time.sleep(args.pause)

    return results


def main() -> int:
    args = parse_args()
    base_dir = Path(__file__).resolve().parent.parent
    lua_script = base_dir / "scripts" / "soak-post.lua"
    data_file = Path(args.data_file).resolve() if args.data_file else (base_dir / "curl-data")
    url = f"http://localhost:8080/casualcallersync/{args.service}"

    if not lua_script.is_file():
        raise HarnessError(f"Lua script not found: {lua_script}")
    if not data_file.is_file():
        raise HarnessError(f"Payload file not found: {data_file}")

    if args.attach:
        if shutil.which("wrk") is None:
            raise HarnessError("Required executable 'wrk' not found in PATH.")
        logs_root = base_dir / "logs"
        logs_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        run_id = f"load-attach-{stamp}"
        log_dir = Path(tempfile.mkdtemp(prefix=f"{run_id}-", dir=logs_root))

        print("========================================================")
        print("  CASUAL QUARKUS LOAD TEST (ATTACH MODE)")
        print("========================================================")
        print(f"Endpoint:      {url}")
        print(f"Payload:       {data_file} ({data_file.stat().st_size} bytes)")
        print(f"Duration:      {args.duration} per concurrency level")
        print(f"Concurrency:   {', '.join(str(c) for c in args.concurrency_levels)}")
        print(f"Log Directory: {log_dir}")
        print("========================================================", flush=True)

        code = probe_endpoint(url, data_file)
        if code >= 400:
            raise HarnessError(f"Endpoint probe returned HTTP {code}.")
        log_info(f"Endpoint probe succeeded (HTTP {code}).")

        print("\n--- Running Concurrency Ramp ---", flush=True)
        results = run_load_ramp(
            args=args,
            url=url,
            data_file=data_file,
            lua_script=lua_script,
            base_dir=base_dir,
            log_dir=log_dir,
            topology=None,
        )
        passed_steps = sum(1 for r in results if r["passed"])
        all_ok = passed_steps == len(results)
        total_wrk_success = sum(int(r["success_req"]) for r in results)
        gates = [
            {
                "name": "Concurrency Ramp",
                "passed": all_ok,
                "detail": f"{passed_steps}/{len(results)} passed ({total_wrk_success:,} total HTTP 200)",
            }
        ]
        metrics_payload = {
            "report_type": "load",
            "overall_passed": all_ok,
            "run": {
                "run_id": run_id,
                "mode": "attach",
                "service": args.service,
                "duration": args.duration,
                "concurrency_levels": args.concurrency_levels,
                "log_dir": str(log_dir),
            },
            "steps": results,
            "gates": gates,
            "counters": None,
            "timeseries": [],
            "step_markers": [],
            "apps": {},
            "tracked_classes": [],
        }
        (log_dir / "metrics.json").write_text(json.dumps(metrics_payload, indent=2), encoding="utf-8")
        report_path = generate_load_html_report(metrics_payload, log_dir / "report.html")

        print("\n========================================================")
        print(f"  SUMMARY: {passed_steps}/{len(results)} concurrency levels passed")
        print(f"  HTML report:       {report_path}")
        print(f"  Logs preserved at: {log_dir}")
        print("========================================================")
        return 0 if all_ok else 1

    # Managed 5-app topology mode (front + 2 nodes + 2 dbs)
    topology = Topology(
        base_dir=base_dir,
        run_prefix="load-test",
        node_name_prefix="load",
        grace_period=args.grace_period,
        enable_nmt=False,
        fsync=args.fsync,
        required_executables=("java", "jcmd", "wrk"),
    )
    install_signal_handlers(topology.cleanup_remaining)

    jvm_metrics_csv = topology.log_dir / "jvm-metrics.csv"
    with jvm_metrics_csv.open("w", newline="", encoding="utf-8") as fh:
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
                "total_live_bytes",
                "young_gc_count",
                "young_gc_ms",
                "full_gc_count",
                "full_gc_ms",
                "safepoint_count",
                "safepoint_ms",
                "loaded_classes",
            ]
        )

    timeseries: list[dict[str, Any]] = []
    step_markers: list[dict[str, Any]] = []
    peak_rss: dict[str, int] = {}
    peak_fds: dict[str, int] = {}
    peak_threads: dict[str, int] = {}
    run_origin = time.monotonic()

    def append_timeseries(
        *,
        phase: str,
        key: str,
        pid: int,
        rss: int | None,
        fds: int | None,
        threads: int | None,
        cpu_s: float | None,
        live_heap: int | None,
        perf: PerfCounterSample | None,
    ) -> None:
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        elapsed = round(time.monotonic() - run_origin, 2)
        if rss is not None:
            peak_rss[key] = max(peak_rss.get(key, 0), rss)
        if fds is not None:
            peak_fds[key] = max(peak_fds.get(key, 0), fds)
        if threads is not None:
            peak_threads[key] = max(peak_threads.get(key, 0), threads)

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
            "total_live_bytes": live_heap,
            "young_gc_count": perf.young_gc_count if perf else None,
            "young_gc_ms": round(perf.young_gc_ms, 2) if perf else None,
            "full_gc_count": perf.full_gc_count if perf else None,
            "full_gc_ms": round(perf.full_gc_ms, 2) if perf else None,
            "safepoint_count": perf.safepoint_count if perf else None,
            "safepoint_ms": round(perf.safepoint_ms, 2) if perf else None,
            "loaded_classes": perf.loaded_classes if perf else None,
        }
        timeseries.append(row)
        with jvm_metrics_csv.open("a", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerow(
                [
                    row["timestamp"],
                    row["elapsed_s"],
                    row["phase"],
                    row["application"],
                    row["pid"],
                    "" if rss is None else rss,
                    "" if fds is None else fds,
                    "" if threads is None else threads,
                    "" if row["cpu_seconds"] is None else row["cpu_seconds"],
                    "" if live_heap is None else live_heap,
                    "" if row["young_gc_count"] is None else row["young_gc_count"],
                    "" if row["young_gc_ms"] is None else row["young_gc_ms"],
                    "" if row["full_gc_count"] is None else row["full_gc_count"],
                    "" if row["full_gc_ms"] is None else row["full_gc_ms"],
                    "" if row["safepoint_count"] is None else row["safepoint_count"],
                    "" if row["safepoint_ms"] is None else row["safepoint_ms"],
                    "" if row["loaded_classes"] is None else row["loaded_classes"],
                ]
            )

    def record_full_histograms(phase: str) -> tuple[dict[str, HistogramSample], dict[str, PerfCounterSample]]:
        hists: dict[str, HistogramSample] = {}
        perfs: dict[str, PerfCounterSample] = {}
        for key in Topology.APP_ORDER:
            pid = topology.processes[key].pid
            hist = sample_class_histogram(pid)
            perf = sample_perf_counters(pid)
            hists[key] = hist
            perfs[key] = perf
            append_timeseries(
                phase=phase,
                key=key,
                pid=pid,
                rss=hist.rss_bytes,
                fds=hist.os_metrics.fd_count,
                threads=hist.os_metrics.os_threads,
                cpu_s=hist.os_metrics.cpu_seconds,
                live_heap=hist.total_live_bytes,
                perf=perf,
            )
        return hists, perfs

    def record_step_telemetry(concurrency: int) -> None:
        """Captures lightweight /proc + PerfCounter telemetry between steps (zero STW pause)."""
        elapsed = round(time.monotonic() - run_origin, 2)
        step_markers.append({"elapsed_s": elapsed, "label": f"c={concurrency}"})
        for key in Topology.APP_ORDER:
            proc = topology.processes.get(key)
            if proc is None or not proc.is_running():
                continue
            osm = read_os_process_metrics(proc.pid)
            try:
                perf = sample_perf_counters(proc.pid)
            except HarnessError:
                perf = None
            append_timeseries(
                phase=f"after-c{concurrency}",
                key=key,
                pid=proc.pid,
                rss=osm.rss_bytes,
                fds=osm.fd_count,
                threads=osm.os_threads,
                cpu_s=osm.cpu_seconds,
                live_heap=None,
                perf=perf,
            )

    try:
        print("========================================================")
        print("  CASUAL QUARKUS LOAD TEST (5-APP REVERSE TOPOLOGY)")
        print("========================================================")
        print(f"Run ID:        {topology.run_id}")
        print(f"Endpoint:      {url}")
        print(f"Payload:       {data_file} ({data_file.stat().st_size} bytes)")
        print(f"Duration:      {args.duration} per concurrency level")
        print(f"Concurrency:   {', '.join(str(c) for c in args.concurrency_levels)}")
        print(f"ObjectStore:   file-system (fsync={'on' if args.fsync else 'off'})")
        print(f"Log Directory: {topology.log_dir}")
        print("========================================================", flush=True)

        print("\n--- Starting Reverse Outbound Topology (front + 2 nodes + 2 dbs) ---", flush=True)
        topology.start_all()
        topology.wait_for_initial_topology(wait_for_registered_entries=True)

        cold_code = probe_endpoint(url, data_file)
        if cold_code != 200:
            raise HarnessError(
                f"Initial cold-start request returned HTTP {cold_code} (expected 200); inspect {topology.log_dir}."
            )
        log_info("Initial cold-start transactional request succeeded (HTTP 200).")

        run_origin = time.monotonic()
        pre_front = query_counter(8080)
        pre_db1 = query_counter(8083)
        pre_db2 = query_counter(8084)
        baseline_pids = {k: topology.processes[k].pid for k in Topology.APP_ORDER}
        baseline_hist, baseline_perf = record_full_histograms("baseline")

        print("\n--- Running Concurrency Ramp ---", flush=True)
        results = run_load_ramp(
            args=args,
            url=url,
            data_file=data_file,
            lua_script=lua_script,
            base_dir=base_dir,
            log_dir=topology.log_dir,
            topology=topology,
            on_step_done=record_step_telemetry,
        )

        # Allow any final in-flight request from wrk teardown to finish committing
        time.sleep(1.0)
        post_front = query_counter(8080)
        post_db1 = query_counter(8083)
        post_db2 = query_counter(8084)

        final_hist, final_perf = record_full_histograms("final")
        final_threads: dict[str, ThreadDumpSummary] = {
            k: sample_thread_dump(topology.processes[k].pid) for k in Topology.APP_ORDER
        }

        print("\n--- Performing Orderly Shutdown of Topology ---", flush=True)
        topology.stop_all_orderly(verbose=False)

        passed_steps = sum(1 for r in results if r["passed"])
        steps_ok = passed_steps == len(results)
        total_wrk_success = sum(int(r["success_req"]) for r in results)
        max_inflight_across_steps = sum(args.concurrency_levels)

        in_doubt = topology.collect_in_doubt_files()
        drain_timeouts = scan_logs(topology.log_dir, DRAIN_TIMEOUT_RE)
        leaks = scan_logs(topology.log_dir, NETTY_LEAK_RE)
        xa_errors = scan_logs(topology.log_dir, XA_PREPARE_ERROR_RE)
        log_errors = scan_logs(topology.log_dir, LOG_ERROR_RE)

        db_total = post_db1 + post_db2
        db1_pct = (post_db1 * 100) // db_total if db_total > 0 else 0
        db2_pct = (post_db2 * 100) // db_total if db_total > 0 else 0
        db_dist_ok = (post_db1 > 0 and post_db2 > 0) if args.service == "counter" else True

        front_delta = post_front - pre_front
        accounting_ok = True
        if args.service == "counter":
            accounting_ok = (
                post_front == db_total
                and total_wrk_success <= front_delta <= total_wrk_success + max_inflight_across_steps
            )

        total_deadlocks = sum(final_threads[k].deadlock_count for k in Topology.APP_ORDER)
        deadlocks_ok = total_deadlocks == 0
        in_doubt_ok = len(in_doubt) == 0
        shutdown_ok = topology.hard_kill_count == 0 and len(drain_timeouts) == 0
        leaks_ok = len(leaks) == 0
        xa_ok = len(xa_errors) == 0
        log_errors_ok = len(log_errors) == 0

        gates: list[dict[str, Any]] = [
            {
                "name": "Concurrency Ramp",
                "passed": steps_ok,
                "detail": f"{passed_steps}/{len(results)} levels passed ({total_wrk_success:,} HTTP 200)",
            }
        ]
        if args.service == "counter":
            gates.append(
                {
                    "name": "Reverse Outbound Multi-Client",
                    "passed": db_dist_ok,
                    "detail": f"db1={post_db1:,} (~{db1_pct}%), db2={post_db2:,} (~{db2_pct}%), total={db_total:,}",
                }
            )
            gates.append(
                {
                    "name": "2PC Commit Accounting",
                    "passed": accounting_ok,
                    "detail": f"front={post_front:,}, db1+db2={db_total:,} (delta={front_delta:,}, wrk_success={total_wrk_success:,})",
                }
            )
        gates.extend(
            [
                {
                    "name": "ObjectStore In-Doubt Transactions",
                    "passed": in_doubt_ok,
                    "detail": "0 in-doubt files" if in_doubt_ok else f"{len(in_doubt)} in-doubt files remain",
                },
                {
                    "name": "Thread Deadlocks",
                    "passed": deadlocks_ok,
                    "detail": f"deadlocks={total_deadlocks}",
                },
                {
                    "name": "Graceful Shutdown & Drain",
                    "passed": shutdown_ok,
                    "detail": f"hard_kills={topology.hard_kill_count}, drain_timeouts={len(drain_timeouts)}",
                },
                {
                    "name": "Netty Resource Leaks",
                    "passed": leaks_ok,
                    "detail": "0 leak warnings" if leaks_ok else f"{len(leaks)} leak warnings",
                },
                {
                    "name": "XA Prepare/Commit Errors",
                    "passed": xa_ok,
                    "detail": "0 unexpected XA errors" if xa_ok else f"{len(xa_errors)} XA errors",
                },
                {
                    "name": "Application Log Errors",
                    "passed": log_errors_ok,
                    "detail": "0 ERROR/SEVERE/exception lines" if log_errors_ok else f"{len(log_errors)} error lines",
                },
            ]
        )

        all_ok = all(g["passed"] for g in gates)

        apps_payload: dict[str, Any] = {}
        for key in Topology.SHUTDOWN_ORDER:
            apps_payload[key] = {
                "pid": baseline_pids[key],
                "baseline": _serialize_histogram(baseline_hist[key]),
                "final": _serialize_histogram(final_hist[key]),
                "perf_baseline": dataclasses.asdict(baseline_perf[key]),
                "perf_final": dataclasses.asdict(final_perf[key]),
                "threads_final": dataclasses.asdict(final_threads[key]),
                "peak_rss_bytes": peak_rss.get(key),
                "peak_fd_count": peak_fds.get(key),
                "peak_os_threads": peak_threads.get(key),
            }

        metrics_payload = {
            "report_type": "load",
            "overall_passed": all_ok,
            "run": {
                "run_id": topology.run_id,
                "mode": "5-app-reverse",
                "service": args.service,
                "duration": args.duration,
                "concurrency_levels": args.concurrency_levels,
                "fsync": args.fsync,
                "log_dir": str(topology.log_dir),
            },
            "steps": results,
            "gates": gates,
            "counters": (
                {
                    "pre_front": pre_front,
                    "post_front": post_front,
                    "pre_db1": pre_db1,
                    "post_db1": post_db1,
                    "pre_db2": pre_db2,
                    "post_db2": post_db2,
                    "db1_pct": db1_pct,
                    "db2_pct": db2_pct,
                }
                if args.service == "counter"
                else None
            ),
            "timeseries": timeseries,
            "step_markers": step_markers,
            "apps": apps_payload,
            "tracked_classes": list(TRACKED_HISTOGRAM_CLASSES),
        }
        (topology.log_dir / "metrics.json").write_text(json.dumps(metrics_payload, indent=2), encoding="utf-8")
        report_path = generate_load_html_report(metrics_payload, topology.log_dir / "report.html")

        print("\n========================================================")
        print("  LOAD TEST VERIFICATION RESULTS")
        print("========================================================")
        print(f"{status_tag(steps_ok)} Concurrency ramp: {passed_steps}/{len(results)} passed ({total_wrk_success} total HTTP 200)")
        if args.service == "counter":
            print(f"{status_tag(db_dist_ok)} Reverse outbound distribution: db1={post_db1} (~{db1_pct}%), db2={post_db2} (~{db2_pct}%)")
            print(
                f"{status_tag(accounting_ok)} 2PC commit accounting: front={post_front}, db1+db2={db_total} "
                f"(delta={front_delta}, wrk_success={total_wrk_success})"
            )
        print(f"{status_tag(in_doubt_ok)} ObjectStore in-doubt files: {len(in_doubt)}")
        print(f"{status_tag(deadlocks_ok)} Thread deadlocks: {total_deadlocks}")
        print(f"{status_tag(shutdown_ok)} Graceful shutdown: hard_kills={topology.hard_kill_count}, drain_timeouts={len(drain_timeouts)}")
        print(f"{status_tag(leaks_ok)} Netty resource leaks: {len(leaks)}")
        print(f"{status_tag(xa_ok)} Unexpected XA errors: {len(xa_errors)}")
        print(f"{status_tag(log_errors_ok)} Application log errors: {len(log_errors)}")
        print(f"Results CSV:       {topology.log_dir / 'load-results.csv'}")
        print(f"HTML report:       {report_path}")
        print(f"Logs preserved at: {topology.log_dir}")
        print("========================================================")
        return 0 if all_ok else 1
    finally:
        topology.cleanup_remaining()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except HarnessError as err:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)

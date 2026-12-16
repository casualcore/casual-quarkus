# Copyright (c) 2026, The casual project. All rights reserved.
#
# This software is licensed under the MIT license, https://opensource.org/licenses/MIT
"""Shared topology, process management, JVM/OS telemetry, and verification helpers."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, Callable

NATIVE_ACCESS_OPTION = "--enable-native-access=ALL-UNNAMED"
NMT_OPTION = "-XX:NativeMemoryTracking=summary"
SHUTDOWN_LOG_OPTS = [
    '-Dquarkus.log.category."se.laz.casual.network.outbound.DomainDisconnectHandler".level=INFO',
    '-Dquarkus.log.category."se.laz.casual.network.outbound.NettyNetworkConnection".level=INFO',
    '-Dquarkus.log.category."se.laz.casual.quarkus.CasualShutdownDelayHandler".level=INFO',
]

MANAGED_CONNECTION_CLASS = "se.laz.casual.jca.CasualManagedConnection"
TRACKED_HISTOGRAM_CLASSES: tuple[str, ...] = (
    "se.laz.casual.jca.CasualManagedConnection",
    "se.laz.casual.jca.CasualXAResource",
    "se.laz.casual.network.outbound.NettyNetworkConnection",
    "se.laz.casual.network.outbound.ErrorInformer",
    "io.netty.buffer.PooledUnsafeDirectByteBuf",
    "java.nio.DirectByteBuffer",
    "com.arjuna.ats.internal.jta.transaction.arjunacore.TransactionImple",
    "com.arjuna.ats.internal.jta.transaction.arjunacore.subordinate.jca.TransactionImple",
)

HISTOGRAM_LINE_RE = re.compile(r"^\s*\d+:\s+(\d+)\s+(\d+)\s+(\S+)")
HISTOGRAM_TOTAL_RE = re.compile(r"^Total\s+(\d+)\s+(\d+)\s*$")
PROC_VMRSS_RE = re.compile(r"^VmRSS:\s+(\d+)\s+kB\s*$")
PROC_THREADS_RE = re.compile(r"^Threads:\s+(\d+)\s*$")
NMT_TOTAL_RE = re.compile(r"^Total:\s+reserved=(\d+)KB,\s+committed=(\d+)KB")
NMT_CATEGORY_RE = re.compile(r"^-\s+([A-Za-z ]+?)\s+\(reserved=(\d+)KB,\s+committed=(\d+)KB\)")
THREAD_STATE_RE = re.compile(r"^\s+java\.lang\.Thread\.State:\s+([A-Z_]+)")
DEADLOCK_RE = re.compile(r"Found\s+(\d+)\s+Java-level deadlock")

XA_PREPARE_ERROR_RE = re.compile(
    r"ARJUNA016041|ARJUNA016039|No subordinate transaction to drive prepare"
)
XA_COLD_START_ERROR_RE = re.compile(
    r"ARJUNA016041|ARJUNA016039|ARJUNA016045|No subordinate transaction to drive"
)
DRAIN_TIMEOUT_RE = re.compile(r"Drain timeout reached")
NETTY_LEAK_RE = re.compile(r"LEAK:")
LOG_ERROR_RE = re.compile(
    r" ERROR | SEVERE |NullPointerException|ConcurrentModificationException|OutOfMemoryError"
)


class HarnessError(RuntimeError):
    """Raised when a harness precondition, startup check, or runtime invariant fails."""


@dataclass(frozen=True)
class AppSpec:
    """Static definition of an example Quarkus application instance."""

    key: str
    display_name: str
    jar_rel: str
    config_rel: str
    http_port: int
    base_profiles: tuple[str, ...]
    node_name_suffix: str
    startup_banner: str


@dataclass
class ManagedProcess:
    """Tracks a running subprocess and its open log handle."""

    spec: AppSpec
    popen: subprocess.Popen[bytes]
    log_handle: IO[bytes]

    @property
    def pid(self) -> int:
        return self.popen.pid

    def is_running(self) -> bool:
        return self.popen.poll() is None

    def close_log(self) -> None:
        try:
            self.log_handle.close()
        except OSError:
            pass


@dataclass(frozen=True)
class LogFinding:
    """Represents a matching line from an application log."""

    log_name: str
    line_number: int
    line: str


@dataclass(frozen=True)
class OsProcessMetrics:
    """Lightweight OS-level process telemetry from /proc (zero JVM STW pause)."""

    rss_bytes: int | None
    os_threads: int | None
    fd_count: int | None
    cpu_seconds: float | None


@dataclass(frozen=True)
class PerfCounterSample:
    """Read-only JVM GC, safepoint, thread, and classloading counters from jcmd PerfCounter.print."""

    young_gc_count: int
    young_gc_ms: float
    full_gc_count: int
    full_gc_ms: float
    concurrent_gc_count: int
    concurrent_gc_ms: float
    safepoint_count: int
    safepoint_ms: float
    live_threads: int
    daemon_threads: int
    peak_threads: int
    loaded_classes: int


@dataclass(frozen=True)
class ClassCountEntry:
    """One row from jcmd GC.class_histogram."""

    class_name: str
    instances: int
    bytes_used: int


@dataclass(frozen=True)
class HistogramSample:
    """Live JVM heap, tracked classes, top classes, and OS metrics."""

    instances: int
    bytes_used: int
    total_live_instances: int
    total_live_bytes: int
    rss_bytes: int | None
    os_metrics: OsProcessMetrics
    tracked_classes: dict[str, ClassCountEntry] = field(default_factory=dict)
    top_classes: tuple[ClassCountEntry, ...] = ()


@dataclass(frozen=True)
class NativeMemorySample:
    """Native Memory Tracking summary breakdown (bytes) from jcmd VM.native_memory summary."""

    total_reserved_bytes: int
    total_committed_bytes: int
    categories_committed_bytes: dict[str, int]


@dataclass(frozen=True)
class ThreadDumpSummary:
    """Deadlock and thread-state summary from jcmd Thread.print."""

    deadlock_count: int
    state_counts: dict[str, int]


def now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


def log_info(message: str) -> None:
    print(f"[{now_hms()}] {message}", flush=True)


def parse_duration_seconds(spec: str) -> float:
    """Parses wrk-style duration strings (e.g. 30s, 10m, 2h) into seconds."""
    match = re.fullmatch(r"([1-9][0-9]*)([smh]?)", spec.strip())
    if not match:
        raise HarnessError(f"Invalid duration '{spec}' (expected positive integer with optional s, m, or h suffix).")
    value = int(match.group(1))
    unit = match.group(2) or "s"
    multiplier = {"s": 1, "m": 60, "h": 3600}[unit]
    return float(value * multiplier)


def build_default_app_specs() -> dict[str, AppSpec]:
    """Returns the standard 5-process reverse-outbound example topology."""
    return {
        "node1": AppSpec(
            key="node1",
            display_name="Node 1",
            jar_rel="node-app/build/quarkus-app/quarkus-run.jar",
            config_rel="config/casual-config-node-one-reverse.json",
            http_port=8081,
            base_profiles=("reverse",),
            node_name_suffix="node1",
            startup_banner="Starting Node 1 (reverse outbound port 7785, inbound 7771)...",
        ),
        "node2": AppSpec(
            key="node2",
            display_name="Node 2",
            jar_rel="node-app/build/quarkus-app/quarkus-run.jar",
            config_rel="config/casual-config-node-two-reverse.json",
            http_port=8082,
            base_profiles=("reverse", "two"),
            node_name_suffix="node2",
            startup_banner="Starting Node 2 (reverse outbound port 7786, inbound 7772)...",
        ),
        "db1": AppSpec(
            key="db1",
            display_name="Database App 1",
            jar_rel="db-app/build/quarkus-app/quarkus-run.jar",
            config_rel="config/casual-config-db-reverse.json",
            http_port=8083,
            base_profiles=(),
            node_name_suffix="db1",
            startup_banner="Starting Database App 1 (HTTP 8083, reverse inbound to 7785 & 7786)...",
        ),
        "db2": AppSpec(
            key="db2",
            display_name="Database App 2",
            jar_rel="db-app/build/quarkus-app/quarkus-run.jar",
            config_rel="config/casual-config-db-two-reverse.json",
            http_port=8084,
            base_profiles=("two",),
            node_name_suffix="db2",
            startup_banner="Starting Database App 2 (HTTP 8084, reverse inbound to 7785 & 7786)...",
        ),
        "front": AppSpec(
            key="front",
            display_name="Front App",
            jar_rel="front-app/build/quarkus-app/quarkus-run.jar",
            config_rel="config/casual-config-front.json",
            http_port=8080,
            base_profiles=(),
            node_name_suffix="front",
            startup_banner="Starting Front App (HTTP 8080)...",
        ),
    }


def http_get_status(url: str, timeout: float = 2.0) -> int | None:
    """Returns the HTTP status code for a GET request, or None on connection failure."""
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as err:
        return err.code
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def http_post_bytes(url: str, payload: bytes, content_type: str, timeout: float = 5.0) -> int | None:
    """Returns the HTTP status code for a POST request, or None on connection failure."""
    request = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": content_type},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read()
            return response.status
    except urllib.error.HTTPError as err:
        try:
            err.read()
        except OSError:
            pass
        return err.code
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def query_counter(port: int, timeout: float = 5.0) -> int:
    """Queries GET /counter on the given localhost port and returns the integer value."""
    url = f"http://localhost:{port}/counter"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            body = response.read().decode("utf-8").strip()
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise HarnessError(f"Failed to query committed counter on {url}: {err}") from err
    if not re.fullmatch(r"[0-9]+", body):
        raise HarnessError(f"Invalid counter response from {url}: '{body}'")
    return int(body)


def count_log_matches(log_path: Path, substring: str) -> int:
    """Counts lines containing substring in log_path (returns 0 if file does not exist yet)."""
    if not log_path.exists():
        return 0
    count = 0
    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if substring in line:
                count += 1
    return count


def scan_logs(log_dir: Path, pattern: re.Pattern[str]) -> list[LogFinding]:
    """Scans all application *.log files (excluding wrk logs) for lines matching pattern."""
    findings: list[LogFinding] = []
    for log_path in sorted(log_dir.glob("*.log")):
        if log_path.name in ("wrk.log", "wrk_errors.log"):
            continue
        with log_path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh, start=1):
                if pattern.search(line):
                    findings.append(LogFinding(log_path.name, idx, line.rstrip("\r\n")))
    return findings


def read_os_process_metrics(pid: int) -> OsProcessMetrics:
    """Reads VmRSS, OS thread count, open FD count, and cumulative CPU seconds from /proc."""
    rss_bytes: int | None = None
    os_threads: int | None = None
    fd_count: int | None = None
    cpu_seconds: float | None = None

    try:
        with Path(f"/proc/{pid}/status").open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if rss_bytes is None:
                    match = PROC_VMRSS_RE.match(line)
                    if match:
                        rss_bytes = int(match.group(1)) * 1024
                        continue
                if os_threads is None:
                    tmatch = PROC_THREADS_RE.match(line)
                    if tmatch:
                        os_threads = int(tmatch.group(1))
    except OSError:
        pass

    try:
        fd_count = len(os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        pass

    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rparen = stat_text.rfind(")")
        if rparen != -1:
            fields = stat_text[rparen + 2 :].split()
            # After ')', fields[0] is field 3 (state); utime is field 14 (index 11), stime is field 15 (index 12)
            if len(fields) > 12:
                clk_tck = os.sysconf("SC_CLK_TCK")
                cpu_seconds = (int(fields[11]) + int(fields[12])) / float(clk_tck)
    except (OSError, ValueError):
        pass

    return OsProcessMetrics(
        rss_bytes=rss_bytes,
        os_threads=os_threads,
        fd_count=fd_count,
        cpu_seconds=cpu_seconds,
    )


def read_process_rss_bytes(pid: int) -> int | None:
    """Reads resident set size (VmRSS) in bytes from /proc/<pid>/status, or None if unavailable."""
    return read_os_process_metrics(pid).rss_bytes


def _run_jcmd(pid: int, *jcmd_args: str, timeout: float = 30.0) -> str:
    proc = subprocess.run(
        ["jcmd", str(pid), *jcmd_args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise HarnessError(
            f"jcmd {' '.join(jcmd_args)} failed for PID {pid} (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    return proc.stdout


def sample_perf_counters(pid: int) -> PerfCounterSample:
    """Reads GC, safepoint, thread, and loaded-class counters via jcmd PerfCounter.print (no STW pause)."""
    output = _run_jcmd(pid, "PerfCounter.print")
    raw: dict[str, str] = {}
    for line in output.splitlines():
        if "=" in line:
            key, _, val = line.partition("=")
            raw[key.strip()] = val.strip()

    def get_int(key: str) -> int:
        val = raw.get(key)
        if val is None:
            return 0
        try:
            return int(val)
        except ValueError:
            return 0

    freq = get_int("sun.os.hrt.frequency") or 1_000_000_000

    def ticks_to_ms(ticks: int) -> float:
        return (ticks * 1000.0) / float(freq)

    return PerfCounterSample(
        young_gc_count=get_int("sun.gc.collector.0.invocations"),
        young_gc_ms=ticks_to_ms(get_int("sun.gc.collector.0.time")),
        full_gc_count=get_int("sun.gc.collector.1.invocations"),
        full_gc_ms=ticks_to_ms(get_int("sun.gc.collector.1.time")),
        concurrent_gc_count=get_int("sun.gc.collector.2.invocations"),
        concurrent_gc_ms=ticks_to_ms(get_int("sun.gc.collector.2.time")),
        safepoint_count=get_int("sun.rt.safepoints"),
        safepoint_ms=ticks_to_ms(get_int("sun.rt.safepointTime")),
        live_threads=get_int("java.threads.live"),
        daemon_threads=get_int("java.threads.daemon"),
        peak_threads=get_int("java.threads.livePeak"),
        loaded_classes=get_int("java.cls.loadedClasses") or get_int("sun.cls.loadedClasses"),
    )


def sample_native_memory(pid: int) -> NativeMemorySample | None:
    """Samples VM.native_memory summary (requires -XX:NativeMemoryTracking=summary); returns None if disabled."""
    output = _run_jcmd(pid, "VM.native_memory", "summary")
    if "Native memory tracking is not enabled" in output:
        return None
    total_reserved = 0
    total_committed = 0
    categories: dict[str, int] = {}
    for line in output.splitlines():
        total_match = NMT_TOTAL_RE.match(line.strip())
        if total_match:
            total_reserved = int(total_match.group(1)) * 1024
            total_committed = int(total_match.group(2)) * 1024
            continue
        cat_match = NMT_CATEGORY_RE.match(line.strip())
        if cat_match:
            cat_name = cat_match.group(1).strip()
            categories[cat_name] = int(cat_match.group(3)) * 1024
    return NativeMemorySample(
        total_reserved_bytes=total_reserved,
        total_committed_bytes=total_committed,
        categories_committed_bytes=categories,
    )


def sample_thread_dump(pid: int) -> ThreadDumpSummary:
    """Runs jcmd Thread.print and summarizes deadlocks and Java thread states."""
    output = _run_jcmd(pid, "Thread.print")
    deadlocks = 0
    states: dict[str, int] = {}
    for line in output.splitlines():
        dmatch = DEADLOCK_RE.search(line)
        if dmatch:
            deadlocks += int(dmatch.group(1))
        smatch = THREAD_STATE_RE.match(line)
        if smatch:
            state = smatch.group(1)
            states[state] = states.get(state, 0) + 1
    return ThreadDumpSummary(deadlock_count=deadlocks, state_counts=states)


def sample_class_histogram(
    pid: int,
    class_name: str = MANAGED_CONNECTION_CLASS,
    tracked_classes: tuple[str, ...] = TRACKED_HISTOGRAM_CLASSES,
    top_n: int = 15,
) -> HistogramSample:
    """Runs jcmd GC.class_histogram (live objects after full GC) and returns heap + class metrics."""
    output = _run_jcmd(pid, "GC.class_histogram")
    tracked_set = set(tracked_classes) | {class_name}
    tracked: dict[str, ClassCountEntry] = {
        cls: ClassCountEntry(cls, 0, 0) for cls in tracked_set
    }
    top_entries: list[ClassCountEntry] = []
    total_instances = 0
    total_bytes = 0

    for line in output.splitlines():
        match = HISTOGRAM_LINE_RE.match(line)
        if match:
            instances = int(match.group(1))
            num_bytes = int(match.group(2))
            cls = match.group(3)
            entry = ClassCountEntry(cls, instances, num_bytes)
            if len(top_entries) < top_n:
                top_entries.append(entry)
            if cls in tracked_set:
                tracked[cls] = entry
            continue
        total_match = HISTOGRAM_TOTAL_RE.match(line)
        if total_match:
            total_instances = int(total_match.group(1))
            total_bytes = int(total_match.group(2))

    os_metrics = read_os_process_metrics(pid)
    primary = tracked[class_name]
    return HistogramSample(
        instances=primary.instances,
        bytes_used=primary.bytes_used,
        total_live_instances=total_instances,
        total_live_bytes=total_bytes,
        rss_bytes=os_metrics.rss_bytes,
        os_metrics=os_metrics,
        tracked_classes=tracked,
        top_classes=tuple(top_entries),
    )


class Topology:
    """Manages the five Casual Quarkus example applications and their logs and transaction stores."""

    APP_ORDER = ("node1", "node2", "db1", "db2", "front")
    SHUTDOWN_ORDER = ("front", "node1", "node2", "db1", "db2")

    def __init__(
        self,
        base_dir: Path,
        run_prefix: str,
        node_name_prefix: str,
        grace_period: int,
        extra_jvm_opts: list[str] | None = None,
        pool_churn: bool = False,
        idle_timeout_minutes: int | None = None,
        enable_nmt: bool = True,
        fsync: bool = False,
        required_executables: tuple[str, ...] = ("java", "jcmd"),
    ) -> None:
        self.base_dir = base_dir
        self.specs = build_default_app_specs()
        self.node_name_prefix = node_name_prefix
        self.grace_period = grace_period
        self.pool_churn = pool_churn
        self.idle_timeout_minutes = idle_timeout_minutes
        self.enable_nmt = enable_nmt
        self.fsync = fsync
        self.extra_jvm_opts = list(extra_jvm_opts or [])
        java_opts_env = os.environ.get("JAVA_OPTS", "").strip()
        if java_opts_env:
            self.extra_jvm_opts.extend(shlex.split(java_opts_env))

        self.field_table_file = base_dir / "config" / "casual-fields.json"
        self.caller_config_file = base_dir / "config" / "caller-config.json"
        self.data_file = base_dir / "curl-data"

        self._validate_prerequisites(required_executables)

        logs_root = base_dir / "logs"
        logs_root.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.run_id = f"{run_prefix}-{timestamp}"
        self.log_dir = Path(tempfile.mkdtemp(prefix=f"{self.run_id}-", dir=logs_root))
        self.store_root = self.log_dir / "ObjectStore"
        for key in self.APP_ORDER:
            (self.store_root / key).mkdir(parents=True, exist_ok=True)

        if not self.data_file.exists():
            self.data_file.write_bytes(b"Bazinga!")
        self.payload = self.data_file.read_bytes()

        self.processes: dict[str, ManagedProcess] = {}
        self.aux_processes: list[subprocess.Popen[bytes]] = []
        self.hard_kill_count = 0

    def _validate_prerequisites(self, required_executables: tuple[str, ...]) -> None:
        for exe in required_executables:
            if shutil.which(exe) is None:
                raise HarnessError(f"Required executable not found: {exe}")
        for jar_rel in {spec.jar_rel for spec in self.specs.values()}:
            jar_path = self.base_dir / jar_rel
            if not jar_path.is_file():
                raise HarnessError(f"Missing packaged application JAR: {jar_path} (build example/ first).")
        if not self.field_table_file.is_file():
            raise HarnessError(f"Missing field table: {self.field_table_file}")
        if not self.caller_config_file.is_file():
            raise HarnessError(f"Missing caller config: {self.caller_config_file}")

    def log_path(self, key: str) -> Path:
        return self.log_dir / f"{key}.log"

    def _profiles_for(self, spec: AppSpec) -> str:
        profiles = list(spec.base_profiles)
        if self.pool_churn and spec.key in ("front", "node1", "node2"):
            profiles.append("churn")
        return ",".join(profiles)

    def _app_pool_opts(self, key: str) -> list[str]:
        if self.idle_timeout_minutes is None:
            return []
        if key == "front":
            return [
                f"-Dquarkus.ironjacamar.casual.ra.cm.pool.config.idle-timeout-minutes={self.idle_timeout_minutes}",
                f"-Dquarkus.ironjacamar.node-two.ra.cm.pool.config.idle-timeout-minutes={self.idle_timeout_minutes}",
            ]
        if key in ("node1", "node2"):
            return [
                f"-Dquarkus.ironjacamar.casual.ra.cm.pool.config.idle-timeout-minutes={self.idle_timeout_minutes}",
            ]
        return []

    def start(self, key: str) -> ManagedProcess:
        spec = self.specs[key]
        log_info(spec.startup_banner)

        env = os.environ.copy()
        profile_str = self._profiles_for(spec)
        if profile_str:
            env["QUARKUS_PROFILE"] = profile_str
        else:
            env.pop("QUARKUS_PROFILE", None)
        env["CASUAL_CALLER_CONFIG_FILE"] = str(self.caller_config_file)
        env["CASUAL_CONFIG_FILE"] = str(self.base_dir / spec.config_rel)
        env["CASUAL_FIELD_TABLE"] = str(self.field_table_file)

        nmt_opts = [NMT_OPTION] if self.enable_nmt else []
        fsync_opts = [] if self.fsync else ["-DObjectStoreEnvironmentBean.objectStoreSync=false"]
        cmd = [
            "java",
            NATIVE_ACCESS_OPTION,
            *nmt_opts,
            *SHUTDOWN_LOG_OPTS,
            *self._app_pool_opts(key),
            *fsync_opts,
            *self.extra_jvm_opts,
            "-Dquarkus.transaction-manager.object-store.type=file-system",
            f"-Dquarkus.transaction-manager.object-store.directory={self.store_root / key}",
            f"-Dquarkus.transaction-manager.node-name={self.node_name_prefix}-{spec.node_name_suffix}",
            "-jar",
            str(self.base_dir / spec.jar_rel),
        ]
        log_handle = self.log_path(key).open("ab")
        popen = subprocess.Popen(
            cmd,
            cwd=self.base_dir,
            env=env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        managed = ManagedProcess(spec=spec, popen=popen, log_handle=log_handle)
        self.processes[key] = managed
        return managed

    def start_all(self) -> None:
        for key in self.APP_ORDER:
            self.start(key)

    def assert_all_running(self) -> None:
        for key in self.APP_ORDER:
            proc = self.processes.get(key)
            if proc is None or not proc.is_running():
                rc = None if proc is None else proc.popen.returncode
                raise HarnessError(
                    f"Application {key} exited unexpectedly (exit code {rc}); inspect {self.log_dir}."
                )

    def stop(self, key: str, grace_seconds: int | None = None, verbose: bool = True) -> None:
        proc = self.processes.pop(key, None)
        if proc is None:
            return
        grace = self.grace_period if grace_seconds is None else grace_seconds
        try:
            if proc.is_running():
                if verbose:
                    log_info(
                        f"[CHAOS] Sending SIGTERM to {proc.spec.display_name} "
                        f"(PID: {proc.pid}), waiting up to {grace}s for graceful shutdown..."
                    )
                proc.popen.send_signal(signal.SIGTERM)
                try:
                    proc.popen.wait(timeout=grace)
                    if verbose:
                        log_info(f"[CHAOS] {proc.spec.display_name} (PID: {proc.pid}) exited gracefully.")
                except subprocess.TimeoutExpired:
                    log_info(
                        f"[WARNING] {proc.spec.display_name} (PID: {proc.pid}) did not exit "
                        f"within {grace}s grace period! Issuing SIGKILL..."
                    )
                    self.hard_kill_count += 1
                    proc.popen.kill()
                    proc.popen.wait(timeout=10)
        finally:
            proc.close_log()

    def stop_all_orderly(self, verbose: bool = True) -> None:
        for key in self.SHUTDOWN_ORDER:
            self.stop(key, verbose=verbose)

    def cleanup_remaining(self) -> None:
        """Force-stops any still-running tracked processes on abnormal exit."""
        running_aux = [p for p in self.aux_processes if p.poll() is None]
        running_apps = [p for p in self.processes.values() if p.is_running()]
        if not running_aux and not running_apps:
            for p in list(self.processes.values()):
                p.close_log()
            self.processes.clear()
            return

        print("\n--- Stopping all running processes ---", flush=True)
        for aux in running_aux:
            try:
                aux.kill()
            except OSError:
                pass
        for proc in running_apps:
            try:
                proc.popen.send_signal(signal.SIGTERM)
            except OSError:
                pass
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and any(p.is_running() for p in running_apps):
            time.sleep(0.1)
        for proc in running_apps:
            if proc.is_running():
                try:
                    proc.popen.kill()
                except OSError:
                    pass
            try:
                proc.popen.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            proc.close_log()
        self.processes.clear()

    def wait_for_http_listener(self, port: int, timeout: float = 120.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.assert_all_running()
            code = http_get_status(f"http://localhost:{port}/", timeout=1.0)
            if code is not None and 200 <= code < 500:
                return
            time.sleep(0.1)
        raise HarnessError(f"HTTP listener on port {port} did not recover within {timeout}s; inspect {self.log_dir}.")

    def wait_for_initial_topology(
        self,
        timeout: float = 120.0,
        wait_for_registered_entries: bool = True,
    ) -> None:
        """Waits for all HTTP listeners, inbound servers, reverse connections, and optionally caller entries."""
        deadline = time.monotonic() + timeout
        ports = (8080, 8081, 8082, 8083, 8084)
        while time.monotonic() < deadline:
            self.assert_all_running()
            if not all((code := http_get_status(f"http://localhost:{p}/", timeout=2.0)) is not None and 200 <= code < 500 for p in ports):
                time.sleep(0.2)
                continue
            n1_in = count_log_matches(self.log_path("node1"), "Casual inbound server bound to port: 7771")
            n2_in = count_log_matches(self.log_path("node2"), "Casual inbound server bound to port: 7772")
            n1_rev = count_log_matches(self.log_path("node1"), "reverse outbound connection established")
            n2_rev = count_log_matches(self.log_path("node2"), "reverse outbound connection established")
            if n1_in >= 1 and n2_in >= 1 and n1_rev >= 2 and n2_rev >= 2:
                if not wait_for_registered_entries:
                    return
                n1_entries = count_log_matches(
                    self.log_path("node1"), "reverse inbound instance connected, adding entry:"
                )
                n2_entries = count_log_matches(
                    self.log_path("node2"), "reverse inbound instance connected, adding entry:"
                )
                if n1_entries >= 2 and n2_entries >= 2:
                    return
            time.sleep(0.2)
        raise HarnessError(
            f"Initial reverse outbound topology did not finish connecting within {timeout}s; inspect {self.log_dir}."
        )

    def send_transactional_request(self, timeout: float = 5.0) -> int | None:
        return http_post_bytes(
            "http://localhost:8080/casualcallersync/counter",
            self.payload,
            "application/casual-x-octet",
            timeout=timeout,
        )

    def wait_for_endpoint(self, timeout: float = 120.0) -> None:
        """Waits until backend HTTP ports respond and one transactional POST returns HTTP 200."""
        deadline = time.monotonic() + timeout
        backend_ports = (8081, 8082, 8083, 8084)
        while time.monotonic() < deadline:
            self.assert_all_running()
            if not all((code := http_get_status(f"http://localhost:{p}/", timeout=2.0)) is not None and 200 <= code < 500 for p in backend_ports):
                time.sleep(1.0)
                continue
            code = self.send_transactional_request(timeout=5.0)
            if code == 200:
                log_info("Transactional endpoint responds successfully.")
                return
            time.sleep(1.0)
        raise HarnessError(f"Transactional endpoint did not recover within {timeout}s; inspect {self.log_dir}.")

    def collect_in_doubt_files(self) -> list[Path]:
        manifest = self.log_dir / "in-doubt-files.txt"
        found: list[Path] = []
        for key in self.APP_ORDER:
            store = self.store_root / key
            if not store.is_dir():
                raise HarnessError(f"Transaction store directory is missing: {store}")
            for path in sorted(store.rglob("*")):
                if path.is_file():
                    found.append(path)
        manifest.write_text("\n".join(str(p) for p in found) + ("\n" if found else ""), encoding="utf-8")
        return found


def install_signal_handlers(cleanup_fn: Callable[[], None]) -> None:
    """Installs SIGINT/SIGTERM handlers that trigger clean teardown and standard exit codes."""
    def _handle(signum: int, _frame: object) -> None:
        cleanup_fn()
        sys.exit(128 + signum)

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

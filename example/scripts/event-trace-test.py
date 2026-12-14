#!/usr/bin/env python3
# Copyright (c) 2026, The casual project. All rights reserved.
#
# This software is licensed under the MIT license, https://opensource.org/licenses/MIT
"""End-to-end ServiceCallEvent trace verification across front -> node1/node2 -> db1/db2.

Subscribes to all five Casual event servers (7691-7695), sends transactional requests through
front-app, and verifies that every request produces a complete 4-hop ServiceCallEvent trace
sharing the exact same propagated execution UUID and coherent parent/span/code metadata.
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from casual_topology import (
    DRAIN_TIMEOUT_RE,
    LOG_ERROR_RE,
    NETTY_LEAK_RE,
    XA_PREPARE_ERROR_RE,
    HarnessError,
    Topology,
    install_signal_handlers,
    query_counter,
    scan_logs,
)

GREEN = "\033[0;32m"
RED = "\033[0;31m"
RESET = "\033[0m"

EVENT_SERVER_PORTS = {
    "front": 7694,
    "node1": 7692,
    "node2": 7693,
    "db1": 7691,
    "db2": 7695,
}


class EventSubscriber:
    """Subscribes to a Casual JSON event server over TCP and collects ServiceCallEvent objects."""

    def __init__(self, app_key: str, port: int) -> None:
        self.app_key = app_key
        self.port = port
        self.handshake_reply: dict[str, Any] | None = None
        self.events: list[dict[str, Any]] = []
        self.error: Exception | None = None
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread = threading.Thread(target=self._run, name=f"event-sub-{app_key}", daemon=True)

    def start(self, connect_timeout: float = 10.0) -> None:
        self._thread.start()
        if not self._ready.wait(timeout=connect_timeout):
            raise HarnessError(f"Event subscriber for {self.app_key}:{self.port} did not complete handshake.")
        if self.error is not None:
            raise HarnessError(f"Event subscriber for {self.app_key}:{self.port} failed: {self.error}")

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
        self._thread.join(timeout=2.0)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.events)

    def _run(self) -> None:
        decoder = json.JSONDecoder()
        buf = ""
        try:
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=5.0)
            self._sock = sock
            sock.settimeout(0.5)
            sock.sendall(b'{"message":"HELLO"}')

            while not self._stop.is_set():
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk.decode("utf-8")
                while True:
                    stripped = buf.lstrip()
                    if not stripped:
                        buf = ""
                        break
                    try:
                        obj, idx = decoder.raw_decode(stripped)
                    except json.JSONDecodeError:
                        # Incomplete JSON object; wait for more bytes
                        break
                    buf = stripped[idx:]
                    if not isinstance(obj, dict):
                        continue
                    if self.handshake_reply is None and "service" not in obj:
                        self.handshake_reply = obj
                        self._ready.set()
                    else:
                        obj["_source"] = self.app_key
                        with self._lock:
                            self.events.append(obj)
        except Exception as exc:  # noqa: BLE001
            if not self._stop.is_set():
                self.error = exc
        finally:
            self._ready.set()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify distributed ServiceCallEvent traces across Casual Quarkus example apps."
    )
    parser.add_argument(
        "requests",
        nargs="?",
        type=int,
        default=20,
        help="Number of transactional requests to trace (default: 20)",
    )
    args = parser.parse_args()
    if args.requests <= 0:
        raise HarnessError(f"requests must be positive (got {args.requests}).")
    return args


def verify_trace(execution: str, trace_events: list[dict[str, Any]]) -> list[str]:
    """Verifies a single 4-hop front -> node -> db ServiceCallEvent trace."""
    errors: list[str] = []
    if len(trace_events) != 4:
        return [
            f"execution={execution}: expected 4 events (front-out, node-in, node-out, db-in), "
            f"got {len(trace_events)}: {[(e['_source'], e.get('service'), e.get('order')) for e in trace_events]}"
        ]

    front_out = [e for e in trace_events if e["_source"] == "front"]
    node_in = [e for e in trace_events if e["_source"] in ("node1", "node2") and e.get("order") == "S"]
    node_out = [e for e in trace_events if e["_source"] in ("node1", "node2") and e.get("order") == "C"]
    db_in = [e for e in trace_events if e["_source"] in ("db1", "db2")]

    if len(front_out) != 1 or len(node_in) != 1 or len(node_out) != 1 or len(db_in) != 1:
        return [
            f"execution={execution}: unexpected hop breakdown "
            f"(front_out={len(front_out)}, node_in={len(node_in)}, node_out={len(node_out)}, db_in={len(db_in)})"
        ]

    f_out, n_in, n_out, d_in = front_out[0], node_in[0], node_out[0], db_in[0]

    if n_in["_source"] != n_out["_source"]:
        errors.append(
            f"execution={execution}: node inbound ({n_in['_source']}) != node outbound ({n_out['_source']})"
        )

    expected_shapes = [
        ("front_out", f_out, "counter", "", "C"),
        ("node_in", n_in, "counter", "", "S"),
        ("node_out", n_out, "db_counter", "counter", "C"),
        ("db_in", d_in, "db_counter", "counter", "S"),
    ]
    for label, ev, exp_service, exp_parent, exp_order in expected_shapes:
        if ev.get("service") != exp_service:
            errors.append(f"execution={execution} {label}: service={ev.get('service')!r} (expected {exp_service!r})")
        if ev.get("parent") != exp_parent:
            errors.append(f"execution={execution} {label}: parent={ev.get('parent')!r} (expected {exp_parent!r})")
        if ev.get("order") != exp_order:
            errors.append(f"execution={execution} {label}: order={ev.get('order')!r} (expected {exp_order!r})")
        if ev.get("code") != "OK":
            errors.append(f"execution={execution} {label}: code={ev.get('code')!r} (expected 'OK')")
        if ev.get("execution") != execution:
            errors.append(f"execution={execution} {label}: mismatched execution={ev.get('execution')!r}")
        if not ev.get("transactionId"):
            errors.append(f"execution={execution} {label}: missing transactionId")
        start = ev.get("start", 0)
        end = ev.get("end", 0)
        if start <= 0 or end < start:
            errors.append(f"execution={execution} {label}: invalid timestamps start={start}, end={end}")

    # Verify span propagation across hops (protocol >= 1.3)
    if not f_out.get("spanId"):
        errors.append(f"execution={execution}: front_out missing spanId")
    if f_out.get("parentSpanId") is not None:
        errors.append(f"execution={execution}: front_out unexpected parentSpanId={f_out.get('parentSpanId')!r}")
    if not n_in.get("spanId"):
        errors.append(f"execution={execution}: node_in missing spanId")
    if n_in.get("parentSpanId") != f_out.get("spanId"):
        errors.append(
            f"execution={execution}: node_in.parentSpanId={n_in.get('parentSpanId')!r} != front_out.spanId={f_out.get('spanId')!r}"
        )
    if not n_out.get("spanId"):
        errors.append(f"execution={execution}: node_out missing spanId")
    if n_out.get("parentSpanId") != n_in.get("spanId"):
        errors.append(
            f"execution={execution}: node_out.parentSpanId={n_out.get('parentSpanId')!r} != node_in.spanId={n_in.get('spanId')!r}"
        )
    if not d_in.get("spanId"):
        errors.append(f"execution={execution}: db_in missing spanId")
    if d_in.get("parentSpanId") != n_out.get("spanId"):
        errors.append(
            f"execution={execution}: db_in.parentSpanId={d_in.get('parentSpanId')!r} != node_out.spanId={n_out.get('spanId')!r}"
        )

    # Outbound events on protocol >= 1.3 should carry userDefinedCode (0 for OK)
    for label, ev in (("front_out", f_out), ("node_out", n_out)):
        if "userDefinedCode" not in ev or ev["userDefinedCode"] != 0:
            errors.append(f"execution={execution} {label}: unexpected userDefinedCode={ev.get('userDefinedCode')!r}")

    return errors


def main() -> int:
    args = parse_args()
    base_dir = Path(__file__).resolve().parent.parent

    topology = Topology(
        base_dir=base_dir,
        run_prefix="event-trace",
        node_name_prefix="trace",
        grace_period=30,
        enable_nmt=False,
        required_executables=("java",),
    )
    install_signal_handlers(topology.cleanup_remaining)

    subscribers: dict[str, EventSubscriber] = {}
    try:
        print("========================================================")
        print("  CASUAL QUARKUS EVENT TRACE VERIFICATION")
        print("========================================================")
        print(f"Run ID:        {topology.run_id}")
        print(f"Log Directory: {topology.log_dir}")
        print(f"Requests:      {args.requests}")
        print("========================================================", flush=True)

        topology.start_all()
        topology.wait_for_initial_topology(wait_for_registered_entries=True)

        print("\n--- Subscribing to Event Servers (7691-7695) ---", flush=True)
        for app_key, port in EVENT_SERVER_PORTS.items():
            sub = EventSubscriber(app_key, port)
            sub.start()
            subscribers[app_key] = sub
            print(f"  Connected to {app_key:5s} (port {port}): handshake={sub.handshake_reply}", flush=True)

        print(f"\n--- Sending {args.requests} Transactional Requests ---", flush=True)
        failed_requests = 0
        for idx in range(1, args.requests + 1):
            code = topology.send_transactional_request(timeout=5.0)
            if code != 200:
                print(f"[FAIL] Request #{idx} returned HTTP {code} (expected 200)", flush=True)
                failed_requests += 1

        # Wait up to 10s for all 4 * requests events to flush across all 5 event servers
        expected_total_events = args.requests * 4
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            total_now = sum(len(sub.snapshot()) for sub in subscribers.values())
            if total_now >= expected_total_events:
                break
            time.sleep(0.1)
        # Brief settle to ensure no spurious extra events arrive
        time.sleep(0.3)

        all_events: list[dict[str, Any]] = []
        counts_by_app: dict[str, int] = {}
        for app_key, sub in subscribers.items():
            evts = sub.snapshot()
            counts_by_app[app_key] = len(evts)
            all_events.extend(evts)

        front_hits = query_counter(8080)
        db1_hits = query_counter(8083)
        db2_hits = query_counter(8084)

        for sub in subscribers.values():
            sub.stop()

        events_file = topology.log_dir / "events.json"
        events_file.write_text(json.dumps(all_events, indent=2), encoding="utf-8")

        print("\n--- Performing Orderly Shutdown ---", flush=True)
        topology.stop_all_orderly(verbose=False)

        # Group events by execution UUID
        by_execution: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for ev in all_events:
            by_execution[str(ev.get("execution"))].append(ev)

        trace_errors: list[str] = []
        for execution, trace_evts in by_execution.items():
            trace_errors.extend(verify_trace(execution, trace_evts))

        in_doubt = topology.collect_in_doubt_files()
        drain_timeouts = scan_logs(topology.log_dir, DRAIN_TIMEOUT_RE)
        leaks = scan_logs(topology.log_dir, NETTY_LEAK_RE)
        xa_errors = scan_logs(topology.log_dir, XA_PREPARE_ERROR_RE)
        log_errors = scan_logs(topology.log_dir, LOG_ERROR_RE)

        # Print one complete sample trace for visual inspection
        print("\n--- Sample 4-Hop Trace ---")
        if by_execution:
            sample_exec = next(iter(by_execution))
            for ev in sorted(
                by_execution[sample_exec],
                key=lambda e: (
                    0 if e["_source"] == "front" else (1 if e["_source"].startswith("node") and e.get("order") == "S" else (2 if e["_source"].startswith("node") else 3))
                ),
            ):
                print(
                    f"  [{ev['_source']:5s}] order={ev.get('order')} service={ev.get('service'):10s} "
                    f"parent={ev.get('parent')!r:10s} exec={ev.get('execution')} "
                    f"span={ev.get('spanId')} parentSpan={ev.get('parentSpanId')} "
                    f"code={ev.get('code')} userCode={ev.get('userDefinedCode')}"
                )

        print("\n========================================================")
        print("  EVENT TRACE VERIFICATION RESULTS")
        print("========================================================")
        print(f"HTTP failures:       {failed_requests} / {args.requests}")
        print(f"2PC counters:        front={front_hits}, db1={db1_hits}, db2={db2_hits}")
        print(f"Events by app:       {counts_by_app} (total={len(all_events)}, expected={expected_total_events})")
        print(f"Distinct executions: {len(by_execution)} (expected={args.requests})")
        print(f"Trace mismatches:    {len(trace_errors)}")
        if trace_errors:
            for err in trace_errors[:10]:
                print(f"  - {err}")
        print(f"In-doubt / Leaks / XA / Log errors / Drain timeouts: "
              f"{len(in_doubt)} / {len(leaks)} / {len(xa_errors)} / {len(log_errors)} / {len(drain_timeouts)}")
        print(f"Events saved at:     {events_file}")
        print(f"Logs preserved at:   {topology.log_dir}")
        print("========================================================")

        passed = (
            failed_requests == 0
            and front_hits == args.requests
            and (db1_hits + db2_hits) == args.requests
            and len(all_events) == expected_total_events
            and len(by_execution) == args.requests
            and len(trace_errors) == 0
            and len(in_doubt) == 0
            and topology.hard_kill_count == 0
            and len(drain_timeouts) == 0
            and len(leaks) == 0
            and len(xa_errors) == 0
            and len(log_errors) == 0
        )
        if not passed:
            print(f"{RED}[FAIL]{RESET} Event trace verification failed; inspect {topology.log_dir}.")
            return 1
        print(f"{GREEN}[PASS]{RESET} All {args.requests} 4-hop ServiceCallEvent traces verified cleanly!")
        return 0
    finally:
        for sub in subscribers.values():
            sub.stop()
        topology.cleanup_remaining()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except HarnessError as err:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)

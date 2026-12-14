#!/usr/bin/env python3
# Copyright (c) 2026, The casual project. All rights reserved.
#
# This software is licensed under the MIT license, https://opensource.org/licenses/MIT
"""Deterministic cold-start 2PC XA test for Casual Quarkus.

Runs the multi-node, multi-DB reverse-outbound topology with a long validation timer interval
(-Dcasual.validation.interval=60s) so ConnectionFactoryEntryStore initializes inside the first
active JTA transaction on both front-app (two normal pools) and node-app (two reverse-inbound DBs).
Verifies that observer registration never enlists unused XA resources and that every cold-start
2PC transaction succeeds with HTTP 200, hits both DBs, matches front_counter == db1 + db2, and
leaves zero XA errors, drain timeouts, or in-doubt files.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from casual_topology import (
    DRAIN_TIMEOUT_RE,
    LOG_ERROR_RE,
    NETTY_LEAK_RE,
    XA_COLD_START_ERROR_RE,
    HarnessError,
    Topology,
    install_signal_handlers,
    query_counter,
    scan_logs,
)

GREEN = "\033[0;32m"
RED = "\033[0;31m"
RESET = "\033[0m"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run deterministic cold-start 2PC XA verification against Casual Quarkus example apps."
    )
    parser.add_argument(
        "requests",
        nargs="?",
        type=int,
        default=20,
        help="Number of cold-start transactional requests to send (default: 20)",
    )
    parser.add_argument(
        "grace_period",
        nargs="?",
        type=int,
        default=30,
        help="Graceful shutdown timeout in seconds (default: 30)",
    )
    parser.add_argument(
        "--validation-interval",
        default=os.environ.get("VALIDATION_INTERVAL", "60s"),
        help="casual.validation.interval property value (default: $VALIDATION_INTERVAL or 60s)",
    )
    args = parser.parse_args()
    if args.requests <= 0:
        raise HarnessError(f"requests must be a positive integer (got {args.requests}).")
    if args.grace_period <= 0:
        raise HarnessError(f"grace_period must be a positive integer (got {args.grace_period}).")
    return args


def main() -> int:
    args = parse_args()
    base_dir = Path(__file__).resolve().parent.parent

    topology = Topology(
        base_dir=base_dir,
        run_prefix="cold-start-xa",
        node_name_prefix="cold",
        grace_period=args.grace_period,
        extra_jvm_opts=[f"-Dcasual.validation.interval={args.validation_interval}"],
        required_executables=("java",),
    )
    install_signal_handlers(topology.cleanup_remaining)

    print("========================================================")
    print("  CASUAL QUARKUS COLD-START XA TEST")
    print("========================================================")
    print(f"Run ID:              {topology.run_id}")
    print(f"Log Directory:       {topology.log_dir}")
    print(f"Requests:            {args.requests}")
    print(f"Validation Interval: {args.validation_interval}")
    print("========================================================", flush=True)

    try:
        print(f"--- Starting Topology (validation interval: {args.validation_interval}) ---", flush=True)
        topology.start_all()
        # Do NOT wait for validation-timer registration here; the whole point is to trigger
        # ConnectionFactoryEntryStore.initialize() inside the first active JTA transaction.
        topology.wait_for_initial_topology(timeout=60.0, wait_for_registered_entries=False)

        print(f"--- Sending {args.requests} Cold-Start Transactional Requests ---", flush=True)
        failed_requests = 0
        for idx in range(1, args.requests + 1):
            code = topology.send_transactional_request(timeout=5.0)
            if code != 200:
                print(f"[FAIL] Request #{idx} returned HTTP {code} (expected 200)", flush=True)
                failed_requests += 1

        front_hits = query_counter(8080)
        db1_hits = query_counter(8083)
        db2_hits = query_counter(8084)
        db_total_hits = db1_hits + db2_hits

        print("--- Performing Orderly Shutdown ---", flush=True)
        topology.stop_all_orderly(verbose=False)

        in_doubt_files = topology.collect_in_doubt_files()
        xa_errors = scan_logs(topology.log_dir, XA_COLD_START_ERROR_RE)
        drain_timeouts = scan_logs(topology.log_dir, DRAIN_TIMEOUT_RE)
        leaks = scan_logs(topology.log_dir, NETTY_LEAK_RE)
        log_errors = scan_logs(topology.log_dir, LOG_ERROR_RE)

        print("\n========================================================")
        print("  COLD-START XA TEST RESULTS")
        print("========================================================")
        print(f"Requests failed:      {failed_requests} / {args.requests}")
        print(f"Front committed hits: {front_hits}")
        print(f"DB committed hits:    db1={db1_hits}, db2={db2_hits}, total={db_total_hits}")
        print(f"In-doubt files:       {len(in_doubt_files)}")
        print(f"Hard kills:           {topology.hard_kill_count}")
        print(f"Drain timeouts:       {len(drain_timeouts)}")
        print(f"XA prepare/rb errors: {len(xa_errors)}")
        print(f"Log ERROR entries:    {len(log_errors)}")
        print(f"Netty leaks:          {len(leaks)}")
        print(f"Logs preserved at:    {topology.log_dir}")
        print("========================================================")

        passed = (
            failed_requests == 0
            and db1_hits > 0
            and db2_hits > 0
            and front_hits == args.requests
            and db_total_hits == args.requests
            and len(in_doubt_files) == 0
            and topology.hard_kill_count == 0
            and len(drain_timeouts) == 0
            and len(xa_errors) == 0
            and len(log_errors) == 0
            and len(leaks) == 0
        )
        if not passed:
            print(f"{RED}[FAIL]{RESET} Cold-start XA verification failed; inspect {topology.log_dir}.")
            return 1
        print(f"{GREEN}[PASS]{RESET} Cold-start XA verification passed!")
        return 0
    finally:
        topology.cleanup_remaining()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except HarnessError as err:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)

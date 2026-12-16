# Run the chaos soak test

The chaos soak test runs two-phase commit (2PC) transactional HTTP load through `front-app` while it repeatedly sends
`SIGTERM` to backend applications. Each request updates both a local H2 XA datasource in `front-app` and a downstream
`db-app` H2 XA datasource through `node-app`, forcing Narayana to execute full `prepare` and `commit`/`rollback` across
the chain instead of one-phase commit optimization. After the load finishes, the harness checks commit accounting,
live `CasualManagedConnection` retention, graceful shutdowns, transaction stores, and application logs.

## Prerequisites

Before you run the test, install these tools:

- A JDK that matches the project build (currently Java 25), including `java` and `jcmd`.
- `python3` (standard library only; no third-party packages required).
- `wrk`

Keep these local ports available:

- HTTP: `8080`, `8081`, `8082`, `8083`, and `8084`
- Casual inbound and reverse outbound: `7771`, `7772`, `7773`, `7774`, `7785`, and `7786`
- Casual event servers: `7691` through `7695`

The harness runs the packaged Quarkus fast JARs. From the repository root, build the extension and example
applications:

```bash
./gradlew clean build publishToMavenLocal
cd example
./gradlew clean build
cd ..
```

The harness starts every application with `--enable-native-access=ALL-UNNAMED` because the example configuration uses
Netty's native epoll transport.

## Run the test

From the repository root, run:

```bash
./example/scripts/chaos-soak-test.py 2h 50 60 30 random-node
```

For a short high-churn verification run, use:

```bash
./example/scripts/chaos-soak-test.py 10m 50 5 20 random-node --restart-pause 1
```

To exercise IronJacamar idle eviction and verify that `ErrorInformer` releases destroyed `CasualManagedConnection`
instances under pool churn, add `--pool-churn`:

```bash
./example/scripts/chaos-soak-test.py 2m 50 30 30 random-node --pool-churn
```

To run sustained steady-state load on the same five-application topology without restarting any process (with `0.0%` default error tolerance and full JVM/OS telemetry), use `none` mode:

```bash
./example/scripts/chaos-soak-test.py 10m 50 30 30 none
```

To run a stepped concurrency ramp (`10` through `1000` connections) across the five-application topology, run:

```bash
./example/scripts/load-test.py 5s
```

To run the deterministic cold-start 2PC XA check (which forces `ConnectionFactoryEntryStore` to initialize inside active
JTA transactions), run:

```bash
./example/scripts/cold-start-xa-test.py 20
```

### Positional arguments

| Position | Default | Description |
| :--- | :--- | :--- |
| `duration` | `2h` | Sets the `wrk` load duration, such as `2m`, `10m`, `1h`, or `2h`. |
| `concurrency` | `50` | Sets the number of concurrent HTTP connections. |
| `chaos_interval` | `60` | Sets the number of seconds between chaos cycles (or telemetry samples in `none` mode). |
| `grace_period` | `30` | Sets how many seconds the harness waits after `SIGTERM` before it sends `SIGKILL`. |
| `mode` | `random-node` | Selects `none`, `random-node`, or `all`. |

### Optional flags

| Flag | Environment variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `--restart-pause` | `RESTART_PAUSE` | `5` | Sets the delay in seconds between a process exit and its relaunch. The rolling restart in `all` mode uses four-second pauses. |
| `--pool-churn` | `POOL_CHURN` | `false` | Activates the `%churn` profile (`min-size=0`, `initial-size=0`, `max-size=100`, `idle-timeout-minutes=1`) on `front-app` and `node-app` and verifies idle eviction after load stops. |
| `--idle-timeout-minutes` | `IDLE_TIMEOUT_MINUTES` | `1` in `--pool-churn` mode; IronJacamar default (`30`) otherwise | Overrides `quarkus.ironjacamar.<ra>.ra.cm.pool.config.idle-timeout-minutes` for `front-app` and `node-app` pools. |
| `--idle-eviction-wait` | `IDLE_EVICTION_WAIT` | `2 * idle_timeout_minutes * 60 + 30` (`150` for `1m`) | Sets the maximum seconds the harness polls with zero load after `wrk` finishes in `--pool-churn` mode for IronJacamar idle eviction to shrink live `CasualManagedConnection` instances. |
| `--max-error-rate-pct` | `MAX_ERROR_RATE_PCT` | `0.0` in `none` mode; `1.0` otherwise | Sets the maximum allowed percentage of non-2xx responses during load. |
| `--max-live-heap-growth-mb` | `MAX_LIVE_HEAP_GROWTH_MB` | Unset (informational) | Optional fail gate for maximum allowed post-GC live heap growth (in MiB) on non-restarted applications between baseline and end of run. |
| `--fsync` | `OBJECT_STORE_FSYNC` | `false` | Enables synchronous Narayana `ObjectStore` disk `fsync()` calls. Disabled by default (`-DObjectStoreEnvironmentBean.objectStoreSync=false`) so local SSD flush latency does not cap 2PC throughput while `ObjectStore` in-doubt files remain written to and visible on the filesystem. |

Use the modes as follows:

- `none` runs steady-state load without restarting any application, sampling lightweight telemetry every `chaos_interval` seconds and enforcing `0.0%` non-2xx errors by default.
- `random-node` restarts either node application. Both database applications and the front application remain running during the load.
- `all` cycles through node restarts, restarts of each database application, and a rolling restart of both nodes.

The reverse topology uses [`casual-config-db-reverse.json`](../config/casual-config-db-reverse.json) for database instance 1 and [`casual-config-db-two-reverse.json`](../config/casual-config-db-two-reverse.json) (with `QUARKUS_PROFILE=two`) for database instance 2. Each database application opens one reverse inbound connection to each node. Each node exposes a reverse outbound listener for the connected database instances. The front-to-node path uses standard outbound connections.

## Configure logging

Pass additional JVM system properties through `JAVA_OPTS`. For example, run with `ERROR` as the default application log
level while retaining the harness's focused shutdown diagnostics:

```bash
JAVA_OPTS='-Dquarkus.log.level=ERROR' \
  ./example/scripts/chaos-soak-test.py 10m 50 5 20 random-node --restart-pause 1
```

The harness sets these categories to `INFO`:

- `se.laz.casual.network.outbound.DomainDisconnectHandler`
- `se.laz.casual.network.outbound.NettyNetworkConnection`
- `se.laz.casual.quarkus.CasualShutdownDelayHandler`

These categories report domain disconnects and transaction draining. If you set `quarkus.log.console.level` to
`ERROR`, the console handler suppresses their `INFO` messages. You can override an individual category by specifying its
level in `JAVA_OPTS`.

To enable Netty paranoid leak detection, run:

```bash
JAVA_OPTS='-Dio.netty.leakDetection.level=PARANOID' \
  ./example/scripts/chaos-soak-test.py 1h 50 60 30 random-node
```

## Understand the result

Each run creates a unique directory under `example/logs/`. The directory contains:

- Application logs for the front, node, and database applications.
- `wrk.log` with throughput and latency results.
- `wrk_errors.log` with non-successful HTTP responses.
- `restart-times.csv` with the HTTP listener and end-to-end transactional readiness durations for each restarted
  application.
- `jvm-metrics.csv` with time-series process RSS, open file descriptors, OS thread counts, CPU seconds, post-GC live
  heap, `CasualManagedConnection` counts, GC pause counts/times, and safepoint pause times.
- `metrics.json` with the full structured run summary, including Native Memory Tracking (`VM.native_memory summary`),
  thread states, tracked Casual/Netty/Narayana object counts, and top-15 live class histograms per application.
- `report.html` with a self-contained browser dashboard (inline SVG charts for RSS, FDs, threads, live heap, NMT
  breakdown, restart latencies, and per-application live class histograms). Regenerate it anytime with
  `./example/scripts/report_generator.py <run-log-directory>`.
- `ObjectStore/` with separate transaction stores for `front`, `node1`, `node2`, `db1`, and `db2`.
- `in-doubt-files.txt` with any files that remain in those transaction stores after shutdown.

The script fails when any of these conditions occurs:

- The load generator fails, records socket/timeout errors, or records no successful request.
- No chaos event occurs (in `random-node` or `all` mode).
- An application exits unexpectedly or does not recover within the readiness window.
- The first cold-start transactional request after the reverse topology connects does not return HTTP `200`.
- Either reverse-inbound database instance reports `0` committed hits on `GET /counter` after load completes.
- Committed 2PC counters fall outside the expected bounds (`front_delta` outside `[wrk_success + probes, wrk_success + probes + concurrency]`, or `front != db1 + db2` in `none` and `random-node` modes).
- Live `CasualManagedConnection` instances exceed the retention bound (at most `2` per app after idle eviction in `--pool-churn` mode).
- A transaction-store file remains after orderly shutdown.
- An application exceeds the grace period and requires `SIGKILL`, or logs `Drain timeout reached`.
- A Netty leak warning (`LEAK:`) appears in an application log.
- An unexpected XA prepare or one-phase commit error (`ARJUNA016041`, `ARJUNA016039`, or `No subordinate transaction to drive prepare`) appears in an application log.
- Any `ERROR`, `SEVERE`, `NullPointerException`, `ConcurrentModificationException`, or `OutOfMemoryError` line appears in an application log.
- A JVM thread deadlock is detected by `jcmd Thread.print`.
- Any HTTP `500` response is recorded, or the non-2xx percentage exceeds `--max-error-rate-pct`.

Expected transient HTTP `503` responses during a shutdown window remain diagnostic results as long as they stay within
`--max-error-rate-pct`. A request can already be in transit when a node starts disconnecting. A downstream `TPENOENT`
can then become `TPESVCFAIL` at `front-app`. See [Graceful shutdown](../../graceful-shutdown.md#expected-failures-during-shutdown)
for the expected failure sequence.

Readiness checks require all four backend HTTP listeners (`8081`–`8084`) to respond and require one successful
transactional request through `front-app`. Each recovery check has a 120-second deadline. For each restarted
application, the harness polls its HTTP listener every 100 milliseconds and records when that listener responds. It then
records when the complete transactional readiness check passes. Both durations start when the harness launches the
process after the configured restart pause and exclude the preceding shutdown and restart pause.

If a run stops before orderly shutdown, inspect its preserved log directory. The cleanup handler stops remaining
processes, but that cleanup does not provide a successful transaction-store verification.

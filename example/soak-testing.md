[//]: # (-*- coding: utf-8-unix -*-)
# Soak testing

Run the manual application commands in this document from the `example` directory. Before you start an application,
build the example projects and create the log directory:

```bash
./gradlew clean build
mkdir -p logs
```

## The applications

### Database application (db-app)

Uses an in-memory database.

The required standard outbound pool connects to the application's own standard inbound listener on port `7773`.
This loopback keeps the connection definition independent of a node application. In the reverse topology, application
traffic reaches `db_counter` through the reverse inbound connections instead of through this loopback connection.

To verify whether there are any in-doubt transactions:
```sh
find ObjectStore -type f 2>/dev/null
```

Run as:
```sh
CASUAL_CALLER_CONFIG_FILE=$(pwd)/config/caller-config.json CASUAL_CONFIG_FILE=$(pwd)/config/casual-config-db.json CASUAL_FIELD_TABLE=$(pwd)/config/casual-fields.json java --enable-native-access=ALL-UNNAMED -agentlib:jdwp=transport=dt_socket,server=y,suspend=n,address=5020 -jar db-app/build/quarkus-app/quarkus-run.jar &> logs/db.log
```

### Node application (node-app)

Connects to the database application.

Run two instances:
```sh
CASUAL_CALLER_CONFIG_FILE=$(pwd)/config/caller-config.json CASUAL_CONFIG_FILE=$(pwd)/config/casual-config-node-one.json CASUAL_FIELD_TABLE=$(pwd)/config/casual-fields.json java --enable-native-access=ALL-UNNAMED -agentlib:jdwp=transport=dt_socket,server=y,suspend=n,address=5005 -jar node-app/build/quarkus-app/quarkus-run.jar &> logs/node1.log
```

```sh
QUARKUS_PROFILE=two CASUAL_CALLER_CONFIG_FILE=$(pwd)/config/caller-config.json CASUAL_CONFIG_FILE=$(pwd)/config/casual-config-node-two.json CASUAL_FIELD_TABLE=$(pwd)/config/casual-fields.json java --enable-native-access=ALL-UNNAMED -agentlib:jdwp=transport=dt_socket,server=y,suspend=n,address=5006 -jar node-app/build/quarkus-app/quarkus-run.jar &> logs/node2.log
```

### Front application (front-app)

Connects to the node applications.

Run as:
```sh
CASUAL_CALLER_CONFIG_FILE=$(pwd)/config/caller-config.json CASUAL_CONFIG_FILE=$(pwd)/config/casual-config-front.json CASUAL_FIELD_TABLE=$(pwd)/config/casual-fields.json java --enable-native-access=ALL-UNNAMED -agentlib:jdwp=transport=dt_socket,server=y,suspend=n,address=5010 -jar front-app/build/quarkus-app/quarkus-run.jar &> logs/front.log
```

## Running the load test

Install `wrk` and Python 3 before you run the load test scripts under `scripts/`.

To run a stepped concurrency ramp (`10`, `50`, `100`, `200`, `300`, `500`, `1000` connections) across the full five-application reverse-outbound topology (`front-app`, two `node-app` instances, and two `db-app` instances):

```sh
./scripts/load-test.py 5s
```

By default, `load-test.py` passes `-DObjectStoreEnvironmentBean.objectStoreSync=false` so local throughput is not capped by per-transaction SSD `fsync()` calls while full 2PC and `ObjectStore` in-doubt file checks remain enabled. Pass `--fsync` to include synchronous disk `fsync()` overhead. Each run writes `load-results.csv`, `jvm-metrics.csv`, `metrics.json`, and a self-contained `report.html` dashboard (with inline SVG throughput/latency scaling and runtime telemetry charts) to its log directory under `logs/`. Regenerate the report anytime with `./scripts/report_generator.py <run-log-directory>`.

To customize concurrency levels or target an already-running manual stack instead of launching the five-application topology:

```sh
# Custom concurrency levels and step duration
./scripts/load-test.py 10s --concurrency 10,50,100,200

# Attach to an already-running topology on localhost:8080
./scripts/load-test.py 5s --attach
```

To run sustained steady-state load on the five-application topology with full JVM/OS telemetry and an HTML report (no chaos restarts, `0.0%` error tolerance):

```sh
./scripts/chaos-soak-test.py 10m 50 30 30 none
```

### Chaos testing

While the soak test is running, simulate a graceful node shutdown by sending `SIGTERM` to one of the running node
processes, for example, `kill %1`. Check the logs for errors and confirm that no in-doubt transaction records remain.

For details on shutdown coordination, see [Graceful shutdown](../graceful-shutdown.md).

## Soak testing with reverse outbound

This topology reverses the node-to-database hop. Each node configures a Reverse Outbound listener
(`casual-config-node-{one,two}-reverse.json`), and the database application connects to both nodes through Reverse
Inbound (`casual-config-db-reverse.json`). The example opens one reverse inbound connection to each node. The
`db_counter` calls, including XA two-phase commit traffic, travel over the connections established by the database
application. The front-to-node hop remains unchanged.

Run the database applications:
```sh
CASUAL_CALLER_CONFIG_FILE=$(pwd)/config/caller-config.json CASUAL_CONFIG_FILE=$(pwd)/config/casual-config-db-reverse.json CASUAL_FIELD_TABLE=$(pwd)/config/casual-fields.json java --enable-native-access=ALL-UNNAMED -jar db-app/build/quarkus-app/quarkus-run.jar &> logs/db1.log
```

```sh
QUARKUS_PROFILE=two CASUAL_CALLER_CONFIG_FILE=$(pwd)/config/caller-config.json CASUAL_CONFIG_FILE=$(pwd)/config/casual-config-db-two-reverse.json CASUAL_FIELD_TABLE=$(pwd)/config/casual-fields.json java --enable-native-access=ALL-UNNAMED -jar db-app/build/quarkus-app/quarkus-run.jar &> logs/db2.log
```

Run the node applications with the `reverse` profile:
```sh
QUARKUS_PROFILE=reverse CASUAL_CALLER_CONFIG_FILE=$(pwd)/config/caller-config.json CASUAL_CONFIG_FILE=$(pwd)/config/casual-config-node-one-reverse.json CASUAL_FIELD_TABLE=$(pwd)/config/casual-fields.json java --enable-native-access=ALL-UNNAMED -jar node-app/build/quarkus-app/quarkus-run.jar &> logs/node1.log
```

```sh
QUARKUS_PROFILE=reverse,two CASUAL_CALLER_CONFIG_FILE=$(pwd)/config/caller-config.json CASUAL_CONFIG_FILE=$(pwd)/config/casual-config-node-two-reverse.json CASUAL_FIELD_TABLE=$(pwd)/config/casual-fields.json java --enable-native-access=ALL-UNNAMED -jar node-app/build/quarkus-app/quarkus-run.jar &> logs/node2.log
```

Run the front application as before, then run `./scripts/load-test.py --attach`.

### Automated chaos soak test harness

For prerequisites, parameters, logging, and result interpretation, see
[Run the chaos soak test](scripts/chaos-soak-test.md).

From the repository root, run automated continuous load while randomly terminating and restarting nodes:

```sh
# Run 1-hour chaos test with 50 connections
./example/scripts/chaos-soak-test.py 1h 50 60 30 random-node

# Run with Netty PARANOID leak detection
JAVA_OPTS="-Dio.netty.leakDetection.level=PARANOID" ./example/scripts/chaos-soak-test.py 1h 50 60 30 random-node
```

The script automatically launches the topology, generates transactional load through `wrk`, executes chaos events at
the configured interval, performs an orderly graceful shutdown, scans `ObjectStore` for in-doubt transactions, audits
graceful process exits, and checks application logs for Netty buffer leaks.


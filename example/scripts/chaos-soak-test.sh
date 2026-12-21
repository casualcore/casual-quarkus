#!/usr/bin/env bash
#-*- coding: utf-8-unix -*-

# Chaos and Soak Test Harness for Casual Quarkus
# Runs continuous transactional load against front-app while randomly terminating
# and restarting backend nodes and database applications, then verifies zero in-doubt transactions.

set -euo pipefail

# Default settings
DURATION=${1:-"2h"}
CONCURRENCY=${2:-"50"}
CHAOS_INTERVAL=${3:-"60"}
GRACE_PERIOD=${4:-30} # Kubernetes default grace period in seconds
CHAOS_MODE=${5:-"random-node"} # random-node or all
APPLICATION_MODE=${6:-"fast-jar"} # fast-jar or native
RESTART_PAUSE=${RESTART_PAUSE:-5}

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BASE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LUA_SCRIPT="$SCRIPT_DIR/soak-post.lua"
DATA_FILE="$BASE_DIR/curl-data"
FIELD_TABLE_FILE="$BASE_DIR/config/casual-fields.json"
RUN_ID="chaos-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BASE_DIR/logs"
LOG_DIR=$(mktemp -d "$BASE_DIR/logs/$RUN_ID-XXXXXX")
STORE_ROOT="$LOG_DIR/ObjectStore"
RESTART_TIMES_FILE="$LOG_DIR/restart-times.csv"
cd "$BASE_DIR"

fail() {
    echo "Error: $*" >&2
    exit 1
}

for value in "$CONCURRENCY" "$CHAOS_INTERVAL" "$GRACE_PERIOD" "$RESTART_PAUSE"; do
    [[ "$value" =~ ^[1-9][0-9]*$ ]] || fail "Concurrency, chaos interval, grace period and restart pause must be positive integers."
done
case "$CHAOS_MODE" in
    random-node|all) ;;
    *) fail "Unknown chaos mode: $CHAOS_MODE (expected random-node or all)." ;;
esac

find_native_executable() {
    local application=$1
    local build_directory="$BASE_DIR/$application/build"
    local -a matches=("$build_directory/$application-"*-runner)

    if [ "${#matches[@]}" -ne 1 ] || [ ! -x "${matches[0]}" ]; then
        fail "Expected one native executable for $application in $build_directory."
    fi
    printf '%s\n' "${matches[0]}"
}

case "$APPLICATION_MODE" in
    fast-jar)
        FRONT_EXECUTABLE="$BASE_DIR/front-app/build/quarkus-app/quarkus-run.jar"
        NODE_EXECUTABLE="$BASE_DIR/node-app/build/quarkus-app/quarkus-run.jar"
        DB_EXECUTABLE="$BASE_DIR/db-app/build/quarkus-app/quarkus-run.jar"
        ;;
    native)
        FRONT_EXECUTABLE=$(find_native_executable front-app)
        NODE_EXECUTABLE=$(find_native_executable node-app)
        DB_EXECUTABLE=$(find_native_executable db-app)
        ;;
    *) fail "Unknown application mode: $APPLICATION_MODE (expected fast-jar or native)." ;;
esac
for executable in wrk curl find; do
    command -v "$executable" >/dev/null || fail "Required executable not found: $executable"
done
if [ "$APPLICATION_MODE" = "fast-jar" ]; then
    command -v java >/dev/null || fail "Required executable not found: java"
    for executable in "$FRONT_EXECUTABLE" "$NODE_EXECUTABLE" "$DB_EXECUTABLE"; do
        [[ -r "$executable" ]] || fail "Missing fast JAR: $executable"
    done
else
    for executable in "$FRONT_EXECUTABLE" "$NODE_EXECUTABLE" "$DB_EXECUTABLE"; do
        [[ -x "$executable" ]] || fail "Missing native executable: $executable"
    done
fi
[[ -r "$LUA_SCRIPT" ]] || fail "Missing load script: $LUA_SCRIPT"
[[ -r "$FIELD_TABLE_FILE" ]] || fail "Missing field table: $FIELD_TABLE_FILE"
for app in front node1 node2 db; do
    mkdir -p "$STORE_ROOT/$app"
done
printf 'timestamp,application,http_ready_ms,transactional_ready_ms\n' > "$RESTART_TIMES_FILE"

echo "========================================================"
echo "  CASUAL QUARKUS CHAOS SOAK TEST"
echo "========================================================"
echo "Run ID:         $RUN_ID"
echo "Base Directory: $BASE_DIR"
echo "Log Directory:  $LOG_DIR"
echo "Duration:       $DURATION"
echo "Concurrency:    $CONCURRENCY"
echo "Chaos Interval: ${CHAOS_INTERVAL}s"
echo "Grace Period:   ${GRACE_PERIOD}s"
echo "Chaos Mode:     $CHAOS_MODE"
echo "Application:    $APPLICATION_MODE"
echo "Restart pause:  ${RESTART_PAUSE}s"
echo "Object stores:  $STORE_ROOT"
echo "========================================================"

if [ ! -f "$DATA_FILE" ]; then
    echo "Creating payload file $DATA_FILE..."
    echo -n "Bazinga!" > "$DATA_FILE"
fi

# Keep each run's stores for inspection and reuse them for every restart in that run.

# PIDs and counters
PID_DB=""
PID_NODE1=""
PID_NODE2=""
PID_FRONT=""
PID_WRK=""
HARD_KILL_COUNT=0

any_test_process_running() {
    local pid

    for pid in "$PID_WRK" "$PID_FRONT" "$PID_NODE1" "$PID_NODE2" "$PID_DB"; do
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            return 0
        fi
    done
    return 1
}

cleanup() {
    any_test_process_running || return 0

    echo
    echo "--- Stopping all running processes ---"
    [ -n "$PID_WRK" ] && kill -9 "$PID_WRK" 2>/dev/null || true
    [ -n "$PID_FRONT" ] && kill -15 "$PID_FRONT" 2>/dev/null || true
    [ -n "$PID_NODE1" ] && kill -15 "$PID_NODE1" 2>/dev/null || true
    [ -n "$PID_NODE2" ] && kill -15 "$PID_NODE2" 2>/dev/null || true
    [ -n "$PID_DB" ] && kill -15 "$PID_DB" 2>/dev/null || true
    sleep 2
    [ -n "$PID_FRONT" ] && kill -9 "$PID_FRONT" 2>/dev/null || true
    [ -n "$PID_NODE1" ] && kill -9 "$PID_NODE1" 2>/dev/null || true
    [ -n "$PID_NODE2" ] && kill -9 "$PID_NODE2" 2>/dev/null || true
    [ -n "$PID_DB" ] && kill -9 "$PID_DB" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

JAVA_OPTS="${JAVA_OPTS:-}"
NATIVE_ACCESS_OPTION='--enable-native-access=ALL-UNNAMED'
SHUTDOWN_LOG_OPTS=(
    '-Dquarkus.log.category."se.laz.casual.network.outbound.DomainDisconnectHandler".level=INFO'
    '-Dquarkus.log.category."se.laz.casual.network.outbound.NettyNetworkConnection".level=INFO'
    '-Dquarkus.log.category."se.laz.casual.quarkus.CasualShutdownDelayHandler".level=INFO'
)
LAST_STARTED_PID=""

launch_app() {
    local executable=$1
    local log_file=$2
    local object_store=$3
    local node_name=$4
    local -a command
    local -a additional_options=()

    if [ -n "$JAVA_OPTS" ]; then
        read -r -a additional_options <<< "$JAVA_OPTS"
    fi

    if [ "$APPLICATION_MODE" = "native" ]; then
        command=("$executable")
    else
        command=(java "$NATIVE_ACCESS_OPTION")
    fi
    command+=(
        "${SHUTDOWN_LOG_OPTS[@]}"
        "${additional_options[@]}"
        -Dquarkus.transaction-manager.object-store.type=file-system
        "-Dquarkus.transaction-manager.object-store.directory=$object_store"
        "-Dquarkus.transaction-manager.node-name=$node_name"
    )
    if [ "$APPLICATION_MODE" = "fast-jar" ]; then
        command+=(-jar "$executable")
    fi

    "${command[@]}" >> "$log_file" 2>&1 &
    LAST_STARTED_PID=$!
}

start_node1() {
    echo "[$(date +%T)] Starting Node 1 (reverse outbound port 7785, inbound 7771)..."
    QUARKUS_PROFILE=reverse \
    CASUAL_CALLER_CONFIG_FILE="$BASE_DIR/config/caller-config.json" \
    CASUAL_CONFIG_FILE="$BASE_DIR/config/casual-config-node-one-reverse.json" \
    CASUAL_FIELD_TABLE="$FIELD_TABLE_FILE" \
    launch_app "$NODE_EXECUTABLE" "$LOG_DIR/node1.log" "$STORE_ROOT/node1" "chaos-node1"
    PID_NODE1=$LAST_STARTED_PID
}

start_node2() {
    echo "[$(date +%T)] Starting Node 2 (reverse outbound port 7786, inbound 7772)..."
    QUARKUS_PROFILE=reverse,two \
    CASUAL_CALLER_CONFIG_FILE="$BASE_DIR/config/caller-config.json" \
    CASUAL_CONFIG_FILE="$BASE_DIR/config/casual-config-node-two-reverse.json" \
    CASUAL_FIELD_TABLE="$FIELD_TABLE_FILE" \
    launch_app "$NODE_EXECUTABLE" "$LOG_DIR/node2.log" "$STORE_ROOT/node2" "chaos-node2"
    PID_NODE2=$LAST_STARTED_PID
}

start_db() {
    echo "[$(date +%T)] Starting Database App (reverse inbound to 7785 & 7786)..."
    CASUAL_CALLER_CONFIG_FILE="$BASE_DIR/config/caller-config.json" \
    CASUAL_CONFIG_FILE="$BASE_DIR/config/casual-config-db-reverse.json" \
    CASUAL_FIELD_TABLE="$FIELD_TABLE_FILE" \
    launch_app "$DB_EXECUTABLE" "$LOG_DIR/db.log" "$STORE_ROOT/db" "chaos-db"
    PID_DB=$LAST_STARTED_PID
}

start_front() {
    echo "[$(date +%T)] Starting Front App (HTTP 8080)..."
    CASUAL_CALLER_CONFIG_FILE="$BASE_DIR/config/caller-config.json" \
    CASUAL_CONFIG_FILE="$BASE_DIR/config/casual-config-front.json" \
    CASUAL_FIELD_TABLE="$FIELD_TABLE_FILE" \
    launch_app "$FRONT_EXECUTABLE" "$LOG_DIR/front.log" "$STORE_ROOT/front" "chaos-front"
    PID_FRONT=$LAST_STARTED_PID
}

kill_app() {
    local target_name=$1
    local target_pid=$2
    local grace_seconds=${3:-$GRACE_PERIOD}

    if [ -n "$target_pid" ] && kill -0 "$target_pid" 2>/dev/null; then
        echo "[$(date +%T)] [CHAOS] Sending SIGTERM to $target_name (PID: $target_pid), waiting up to ${grace_seconds}s for graceful shutdown..."
        kill -15 "$target_pid" 2>/dev/null || true

        local loops=$(( grace_seconds * 2 ))
        local i
        local exited=false
        for (( i=1; i<=loops; i++ )); do
            if ! kill -0 "$target_pid" 2>/dev/null; then
                exited=true
                break
            fi
            sleep 0.5
        done

        if [ "$exited" = true ]; then
            echo "[$(date +%T)] [CHAOS] $target_name (PID: $target_pid) exited gracefully."
        else
            echo "[$(date +%T)] [WARNING] $target_name (PID: $target_pid) did not exit within ${grace_seconds}s grace period! Issuing SIGKILL..."
            HARD_KILL_COUNT=$((HARD_KILL_COUNT + 1))
            kill -9 "$target_pid" 2>/dev/null || true
        fi
        wait "$target_pid" 2>/dev/null || true
    fi
}

# 1. Start all components
echo
echo "--- Starting Reverse Outbound Topology ---"
start_node1
start_node2
start_db
start_front

assert_running() {
    local pid
    for pid in "$PID_FRONT" "$PID_NODE1" "$PID_NODE2" "$PID_DB"; do
        kill -0 "$pid" 2>/dev/null || fail "Application PID $pid exited unexpectedly; inspect $LOG_DIR."
    done
}

wait_for_endpoint() {
    local deadline=$((SECONDS + 120))
    local http_code port ready
    while (( SECONDS < deadline )); do
        assert_running
        ready=true
        for port in 8081 8082 8083; do
            if ! http_code=$(curl --silent --connect-timeout 2 --max-time 5 \
                    --output /dev/null --write-out '%{http_code}' "http://localhost:$port/"); then
                ready=false
                break
            fi
            [[ "$http_code" =~ ^[234][0-9][0-9]$ ]] || { ready=false; break; }
        done
        if [[ "$ready" == false ]]; then
            sleep 1
            continue
        fi
        if http_code=$(curl --silent --connect-timeout 2 --max-time 5 \
                --output /dev/null --write-out '%{http_code}' --request POST \
                --header 'Content-Type: application/casual-x-octet' \
                --data-binary @"$DATA_FILE" \
                'http://localhost:8080/casualcallersync/counter'); then
            if [[ "$http_code" == 200 ]]; then
                echo "[$(date +%T)] Transactional endpoint responds successfully."
                return
            fi
        fi
        sleep 1
    done
    fail "Transactional endpoint did not recover within the readiness window; inspect $LOG_DIR."
}

wait_for_http_listener() {
    local port=$1
    local deadline=$((SECONDS + 120))
    local http_code

    while (( SECONDS < deadline )); do
        assert_running
        if http_code=$(curl --silent --connect-timeout 1 --max-time 1 \
                --output /dev/null --write-out '%{http_code}' "http://localhost:$port/"); then
            if [[ "$http_code" =~ ^[234][0-9][0-9]$ ]]; then
                return
            fi
        fi
        sleep 0.1
    done
    fail "HTTP listener on port $port did not recover within the readiness window; inspect $LOG_DIR."
}

monotonic_milliseconds() {
    local seconds fraction ignored

    IFS=' .' read -r seconds fraction ignored < /proc/uptime
    fraction="${fraction}000"
    printf '%d\n' "$((10#$seconds * 1000 + 10#${fraction:0:3}))"
}

restart_and_wait() {
    local application_name=$1
    local start_function=$2
    local http_port=$3
    local started_at_ms http_ready_at_ms completed_at_ms http_ready_ms transactional_ready_ms

    started_at_ms=$(monotonic_milliseconds)
    "$start_function"
    wait_for_http_listener "$http_port"
    http_ready_at_ms=$(monotonic_milliseconds)
    wait_for_endpoint
    completed_at_ms=$(monotonic_milliseconds)
    http_ready_ms=$((http_ready_at_ms - started_at_ms))
    transactional_ready_ms=$((completed_at_ms - started_at_ms))

    printf '[%s] [CHAOS] %s HTTP listener became ready in %d.%03d seconds; transactional readiness passed in %d.%03d seconds.\n' \
        "$(date +%T)" "$application_name" \
        "$((http_ready_ms / 1000))" "$((http_ready_ms % 1000))" \
        "$((transactional_ready_ms / 1000))" "$((transactional_ready_ms % 1000))"
    printf '%s,%s,%d,%d\n' "$(date --iso-8601=seconds)" "$application_name" \
        "$http_ready_ms" "$transactional_ready_ms" >> "$RESTART_TIMES_FILE"
}

wait_for_endpoint

# 2. Launch wrk load generator
echo
echo "--- Starting Load Generator (wrk: $CONCURRENCY connections for $DURATION) ---"
WRK_OUT="$LOG_DIR/wrk.log"
WRK_ERR="$LOG_DIR/wrk_errors.log"
THREADS=$(( CONCURRENCY < 4 ? CONCURRENCY : 4 ))

WRK_BODY_FILE="$DATA_FILE" \
WRK_ERROR_FILE="$WRK_ERR" \
wrk -t"$THREADS" -c"$CONCURRENCY" -d"$DURATION" --timeout 10s \
    -s "$LUA_SCRIPT" \
    "http://localhost:8080/casualcallersync/counter" > "$WRK_OUT" 2>&1 &
PID_WRK=$!

# 3. Chaos Loop while wrk is running
echo
echo "--- Initiating Chaos Events every ${CHAOS_INTERVAL}s (Mode: $CHAOS_MODE) ---"
STEP=0

while kill -0 "$PID_WRK" 2>/dev/null; do
    sleep "$CHAOS_INTERVAL"
    if ! kill -0 "$PID_WRK" 2>/dev/null; then
        break
    fi

    assert_running
    STEP=$((STEP + 1))

    if [ "$CHAOS_MODE" = "random-node" ]; then
        NODE_CHOICE=$(( (RANDOM % 2) + 1 ))
        if [ "$NODE_CHOICE" -eq 1 ]; then
            echo "[$(date +%T)] === Chaos Event #$STEP: Terminate & Restart Node 1 ==="
            kill_app "Node 1" "$PID_NODE1" "$GRACE_PERIOD"
            sleep "$RESTART_PAUSE"
            restart_and_wait "Node 1" start_node1 8081
        else
            echo "[$(date +%T)] === Chaos Event #$STEP: Terminate & Restart Node 2 ==="
            kill_app "Node 2" "$PID_NODE2" "$GRACE_PERIOD"
            sleep "$RESTART_PAUSE"
            restart_and_wait "Node 2" start_node2 8082
        fi
    else
        ACTION=$((STEP % 4))
        case $ACTION in
            1)
                echo "[$(date +%T)] === Chaos Event #$STEP: Terminate & Restart Node 1 ==="
                kill_app "Node 1" "$PID_NODE1" "$GRACE_PERIOD"
                sleep "$RESTART_PAUSE"
                restart_and_wait "Node 1" start_node1 8081
                ;;
            2)
                echo "[$(date +%T)] === Chaos Event #$STEP: Terminate & Restart Node 2 ==="
                kill_app "Node 2" "$PID_NODE2" "$GRACE_PERIOD"
                sleep "$RESTART_PAUSE"
                restart_and_wait "Node 2" start_node2 8082
                ;;
            3)
                echo "[$(date +%T)] === Chaos Event #$STEP: Terminate & Restart Database App ==="
                kill_app "Database App" "$PID_DB" "$GRACE_PERIOD"
                sleep "$RESTART_PAUSE"
                restart_and_wait "Database App" start_db 8083
                ;;
            0)
                echo "[$(date +%T)] === Chaos Event #$STEP: Rolling restart of both Nodes ==="
                kill_app "Node 1" "$PID_NODE1" "$GRACE_PERIOD"
                sleep 4
                restart_and_wait "Node 1" start_node1 8081
                kill_app "Node 2" "$PID_NODE2" "$GRACE_PERIOD"
                sleep 4
                restart_and_wait "Node 2" start_node2 8082
                ;;
        esac
    fi
done

# Wait for wrk to fully wrap up
WRK_STATUS=0
wait "$PID_WRK" || WRK_STATUS=$?
PID_WRK=""
[[ "$WRK_STATUS" -eq 0 ]] || fail "wrk exited with status $WRK_STATUS; inspect $WRK_OUT."
[[ "$STEP" -gt 0 ]] || fail "No chaos events occurred; increase the duration or reduce the interval."
WRK_SUCCESS=$(sed -n 's/^WRK_SUCCESS://p' "$WRK_OUT")
[[ "$WRK_SUCCESS" =~ ^[0-9]+$ ]] || fail "wrk did not produce a valid success count."
[[ "$WRK_SUCCESS" -gt 0 ]] || fail "No successful responses were recorded under load."
wait_for_endpoint

# 4. Graceful orderly shutdown
echo
echo "--- Performing Orderly Shutdown of Topology ---"
kill_app "Front App" "$PID_FRONT" "$GRACE_PERIOD"
PID_FRONT=""

kill_app "Node 1" "$PID_NODE1" "$GRACE_PERIOD"
PID_NODE1=""
kill_app "Node 2" "$PID_NODE2" "$GRACE_PERIOD"
PID_NODE2=""

kill_app "Database App" "$PID_DB" "$GRACE_PERIOD"
PID_DB=""

# 5. Verification & Report
echo
echo "========================================================"
echo "  TEST RESULTS & TRANSACTION INTEGRITY VERIFICATION"
echo "========================================================"

IN_DOUBT_MANIFEST="$LOG_DIR/in-doubt-files.txt"
: > "$IN_DOUBT_MANIFEST"
for app in front node1 node2 db; do
    store="$STORE_ROOT/$app"
    [[ -d "$store" && -r "$store" && -x "$store" ]] || fail "Transaction store is missing or unreadable: $store"
    find "$store" -type f -print >> "$IN_DOUBT_MANIFEST" || fail "Cannot inspect transaction store: $store"
done
IN_DOUBT_COUNT=$(wc -l < "$IN_DOUBT_MANIFEST")
IN_DOUBT_FILES=$(cat "$IN_DOUBT_MANIFEST")

if [ "$IN_DOUBT_COUNT" -eq 0 ]; then
    echo -e "\033[0;32m[PASS]\033[0m Zero in-doubt transactions detected in ObjectStore!"
else
    echo -e "\033[0;31m[FAIL]\033[0m Found $IN_DOUBT_COUNT in-doubt transactions in ObjectStore:"
    echo "$IN_DOUBT_FILES"
fi

echo
echo "--- Graceful Shutdown Verification ---"
if [ "$HARD_KILL_COUNT" -eq 0 ]; then
    echo -e "\033[0;32m[PASS]\033[0m All applications exited gracefully within the ${GRACE_PERIOD}s grace period (0 hard kills)."
else
    echo -e "\033[0;31m[FAIL]\033[0m $HARD_KILL_COUNT hard kills (SIGKILL) were issued after exceeding the ${GRACE_PERIOD}s grace period!"
fi

echo
echo "--- Netty Resource Leak Verification ---"
LEAK_COUNT=$(grep -rn "LEAK:" "$LOG_DIR"/*.log 2>/dev/null | wc -l || true)
if [ "$LEAK_COUNT" -eq 0 ]; then
    echo -e "\033[0;32m[PASS]\033[0m Zero Netty buffer leaks detected in application logs!"
else
    echo -e "\033[0;31m[FAIL]\033[0m Found $LEAK_COUNT Netty resource leak warnings in logs:"
    grep -rn "LEAK:" "$LOG_DIR"/*.log || true
fi

echo
echo "--- wrk Load Summary ---"
cat "$WRK_OUT"

if [ -s "$WRK_ERR" ]; then
    NON_2XX_COUNT=$(wc -l < "$WRK_ERR")
    echo
    echo "Recorded $NON_2XX_COUNT non-2xx responses during failure windows (see $WRK_ERR)."
    echo "Sample errors:"
    head -n 5 "$WRK_ERR"
fi

echo
echo "Logs preserved at: $LOG_DIR"
echo "========================================================"

if [ "$IN_DOUBT_COUNT" -ne 0 ] || [ "$HARD_KILL_COUNT" -ne 0 ] || [ "$LEAK_COUNT" -ne 0 ]; then
    exit 1
fi

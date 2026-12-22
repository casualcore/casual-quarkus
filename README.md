[//]: # (-*- coding: utf-8-unix -*-)
# casual-quarkus

A [Quarkus](https://quarkus.io/) extension for integrating with [Casual](https://github.com/casualcore/casual) middleware via [IronJacamar](https://docs.quarkiverse.io/quarkus-ironjacamar/dev/) (JCA).

Provides **inbound** and **reverse inbound** connectivity for exposing CDI beans as Casual services, and **outbound**
and **reverse outbound** connectivity for calling external Casual services.

Currently builds with `Casual JCA 3.8.7` and `Casual Caller 3.5.2`.

## Getting started

### Add the dependency

**Gradle:**
```groovy
implementation 'se.laz.casual:casual-quarkus:1.0.0-beta.4'
```

**Maven:**
```xml
<dependency>
    <groupId>se.laz.casual</groupId>
    <artifactId>casual-quarkus</artifactId>
    <version>1.0.0-beta.4</version>
</dependency>
```

### Define a service

Annotate any CDI bean method with `@CasualService` to expose it as a Casual service:

```java
@ApplicationScoped
public class MyService {

    @CasualService(name = "myService", category = "business")
    public InboundResponse handle(InboundRequest request) {
        byte[] payload = request.getBuffer().getBytes().get(0);
        // business logic ...
        return InboundResponse.createBuilder()
                .buffer(OctetBuffer.of(result))
                .build();
    }
}
```

Services are discovered at **build time** via Jandex and registered during runtime init through a Quarkus recorder -- no runtime classpath scanning.

### Configure the resource adapter in your user application

In `application.properties`:

```properties
# One resource adapter must be named casual. Give each additional adapter its own unique name.
quarkus.ironjacamar.casual.ra.kind=casual
quarkus.ironjacamar.casual.ra.config.host=my-casual-host
quarkus.ironjacamar.casual.ra.config.port=7771
quarkus.ironjacamar.casual.ra.config.inbound-server-port=7772
quarkus.ironjacamar.casual.ra.config.network-connection-pool-size=1
quarkus.ironjacamar.casual.ra.config.network-connection-pool-name=casual-pool
# Prevent calls from blocking platform carrier threads
quarkus.virtual-threads.enabled=true
```

You also need a `casual-config.json` pointed to by the `CASUAL_CONFIG_FILE` environment variable:

```json
{
    "domain": {
        "name": "quarkus-casual-domain"
    },
    "unmanaged": true,
    "outbound":{
        "unmanaged": true,
        "useEpoll": true
    },
    "inbound": {
        "useEpoll": true,
        "startup": {
            "mode": "immediate"
        }
    },
    "eventServer":{
        "portNumber": 7698,
        "useEpoll": true
    }
}
```

#### Configuration validation

The extension validates Casual resource-adapter configuration at startup and fails fast on misconfiguration:

- **Explicit adapter names:** Every Casual resource adapter must have an explicit name (`quarkus.ironjacamar.<name>.ra.kind=casual`). Unnamed default adapters are rejected with `InvalidPropertyException`.
- **Required `casual` adapter:** Exactly one Casual resource adapter must be named `casual`. If it is missing, startup fails with `CasualResourceAdapterNameException`.
- **Required connection properties:** Every adapter requires a non-blank `host`, an integer `port`, and a non-blank `network-connection-pool-name`.
- **Pool size:** Standard outbound adapters require a positive integer `network-connection-pool-size`. Reverse outbound adapters (whose `network-connection-pool-name` matches a `reverseOutbound` entry in `casual-config.json`) may omit `network-connection-pool-size`.

### Use loopback when standard connectivity is unused

Casual Quarkus currently requires at least one standard JCA connection definition and starts a standard inbound
listener. If your application receives its service calls through reverse inbound and does not make standard outbound
calls, point the required outbound endpoint at the application's own inbound listener:

```properties
quarkus.ironjacamar.casual.ra.config.host=localhost
quarkus.ironjacamar.casual.ra.config.port=7773
quarkus.ironjacamar.casual.ra.config.inbound-server-port=7773
quarkus.ironjacamar.casual.ra.config.network-connection-pool-size=1
quarkus.ironjacamar.casual.ra.config.network-connection-pool-name=casual-pool
```

This loopback configuration keeps the required connection definition independent of another application. Reverse
inbound traffic continues to use the connections declared in `reverseInbound`; it does not use the loopback
connection. If the standard JCA pool does not need an eager connection, set its `min-size` and `initial-size` to `0`.

The example [`db-app`](example/db-app/src/main/resources/application.properties) uses this pattern because its reverse
topology receives `db_counter` calls through reverse inbound connections from the node applications.

### Enable native access for epoll

On Linux, enable epoll to use Netty's native transport. When you run a classpath-based application on JDK 24 or later,
grant native access to classpath libraries:

```bash
java --enable-native-access=ALL-UNNAMED -jar build/quarkus-app/quarkus-run.jar
```

For a container or deployment launcher, set the same option in the Java command or through `JAVA_TOOL_OPTIONS`:

```bash
JAVA_TOOL_OPTIONS=--enable-native-access=ALL-UNNAMED
```

The JVM grants native access per module. Quarkus fast JAR dependencies run in the unnamed module, so the JVM does not
support granting access only to the Netty JAR.

### Configure sticky transactions

When you use `casual-caller`, you can enable sticky transactions in a configuration file pointed to by the `CASUAL_CALLER_CONFIG_FILE` environment variable. Multiple calls within the same transaction then use the same pool when the requested services are available:

```json
{
  "transactionStickyEnabled": true
}
```

### Make outbound calls

Inject the connection factory to call external Casual services:

```java
@Inject
@Identifier("casual")
CasualConnectionFactory connectionFactory;

public ServiceReturn<CasualBuffer> callService(String serviceName, CasualBuffer payload) 
{
    try (CasualConnection connection = connectionFactory.getConnection()) 
    {
        return connection.tpcall(serviceName, payload, Flag.of(AtmiFlags.NOFLAG));
    }
}
```
For a complete asynchronous example using `tpacall` and Mutiny `Uni`, see the [example application](example/README.md).

### Multiple outbound pools

Additional pools can have any unique name. Only one pool needs to be named `casual`:

```properties
quarkus.ironjacamar.casual.ra.kind=casual
quarkus.ironjacamar.casual.ra.config.host=host-a
quarkus.ironjacamar.casual.ra.config.port=7771
quarkus.ironjacamar.casual.ra.config.inbound-server-port=7772
quarkus.ironjacamar.casual.ra.config.network-connection-pool-name=pool-a
quarkus.ironjacamar.casual.ra.config.network-connection-pool-size=1

quarkus.ironjacamar.other-pool.ra.kind=casual
quarkus.ironjacamar.other-pool.ra.config.host=host-b
quarkus.ironjacamar.other-pool.ra.config.port=7771
quarkus.ironjacamar.other-pool.ra.config.network-connection-pool-name=pool-b
quarkus.ironjacamar.other-pool.ra.config.network-connection-pool-size=1
```

## Reverse outbound

Reverse outbound is the symmetric counterpart to reverse inbound. The EIS connects to a port configured in the Casual
configuration file. For details about the `reverseOutbound` configuration, see the
[casual-java reverse outbound documentation](https://github.com/casualcore/casual-java/blob/dev/reverse-outbound.md).
After the handshake completes, the connection operates as a standard outbound connection. Configure the pool using
standard IronJacamar configuration where `network-connection-pool-name` matches the configured reverse outbound name:

```properties
quarkus.ironjacamar.casual.ra.kind=casual
# host/port are unused for reverse pools but must be set
quarkus.ironjacamar.casual.ra.config.host=reverse
quarkus.ironjacamar.casual.ra.config.port=0
quarkus.ironjacamar.casual.ra.config.network-connection-pool-name=myReverseOutbound
quarkus.ironjacamar.casual.ra.config.inbound-server-port=7772
# no prefill - prefill creates unpinned managed connections and casual-caller only ever requests pinned ones
quarkus.ironjacamar.casual.ra.cm.pool.config.min-size=0
quarkus.ironjacamar.casual.ra.cm.pool.config.initial-size=0
```

You don't need to set `network-connection-pool-size` for a reverse pool. This property controls standard outbound
pools and doesn't control how many reverse connections the pool accepts. The reverse pool holds the connections that
connecting instances establish. `casual-caller` exposes each connected instance as a separate connection factory
entry. With `n` connected instances, `casual-caller` sees `n` pools, each with its own service discovery, validity,
and failover priority.

## Example application

The [`example/`](example/README.md) directory contains standalone Quarkus applications that demonstrate:

- **Inbound services** -- `EchoServiceImpl`, `ReverseServiceImpl`, `FieldedServiceImpl` and `SumServiceImpl` exposed as Casual services via `@CasualService`
- **Outbound calls** -- a REST endpoint (`POST /casual/{serviceName}`) that uses `CasualConnectionFactory` with non-blocking `tpacall` and Mutiny `Uni<Response>`
- **A single outbound pool** -- one outbound pool configuration showing named pool setup
- **Virtual threads** -- enabled for non-blocking service handling
- **casual config file** -- showing basic usage. See the [casual-java](https://github.com/casualcore/casual-java) documentation for details
- **example fielded file** -- used in the fielded test service
- **user defined handlers** -- showing how a user application can implement their own ServiceHandler, BufferHandler and ServiceHandlerExtension
- **applications used for soak testing** -- see [Soak testing](example/soak-testing.md) and
  [Run the chaos soak test](example/scripts/chaos-soak-test.md)

The example application consumes the extension from Maven Local. Before running the example application, build and publish the extension locally:

```bash
./gradlew clean build publishToMavenLocal
```

## XA note for Quarkus

At REST endpoints and at exposed Java services (`@CasualService`):
```java
@Transactional(Transactional.TxType.REQUIRED)
```
By default, Quarkus REST endpoints are non-transactional.

## Performance tuning for Quarkus

To achieve the best results with Casual JCA in Quarkus, apply the following configuration recommendations based on soak test results:

* **Virtual threads:** Enable them. Virtual threads allow the extension to handle thousands of concurrent requests without the memory overhead of platform threads.
* **The acquisition bridge:** If you observe "Pinned Thread" warnings, ensure `getConnection()` is called via a platform executor (such as `Infrastructure.getDefaultExecutor()`) to keep IronJacamar pool logic off the virtual thread carrier threads.
* **Logical vs. physical connections:** You can set a high JCA `max-pool-size` (such as 1000+). Because Casual JCA multiplexes over a few physical Netty connections, these connection handles are lightweight.

## Graceful shutdown

For details on the shutdown lifecycle, see [Graceful shutdown](graceful-shutdown.md).

## Native executables

`casual-quarkus` supports GraalVM and Mandrel native executables. During augmentation, `CasualProcessor` automatically registers the required reflection metadata, `ServiceLoader` providers, and runtime-initialized classes:

* `@CasualService` methods invoked reflectively by `CasualQuarkusServiceHandler`
* Models and mappers annotated with `@CasualFieldElement`
* Casual configuration, field-table, caller-configuration, service-route, and event JSON models (`se.laz.casual.config.json.*`, `se.laz.casual.api.buffer.type.fielded.json.*`, `se.laz.casual.connection.caller.config.Configuration`, `se.laz.casual.connection.caller.services.*`, `se.laz.casual.event.ServiceCallEvent`, and `se.laz.casual.event.server.messages.ConnectReplyMessage`)
* Netty epoll and NIO channel classes
* `ServiceLoader` SPI providers (`BufferHandler`, `ServiceHandler`, `ServiceHandlerExtension`, `FieldedMarshaller`, `JsonProvider`, and `ServiceCallEventStore`)
* Runtime-initialized Casual classes that read environment configuration or start Netty event loops

To build a native executable with a containerized Mandrel builder, run:

```bash
./gradlew clean build \
  -Dquarkus.native.enabled=true \
  -Dquarkus.native.container-build=true \
  -Dquarkus.package.jar.enabled=false
```

If your application deserializes or serializes custom DTOs reflectively (for example, with Gson in a custom `BufferHandler`), annotate those types with `@RegisterForReflection`. For a working example, see [`CasualJsonRequest`](example/json-buffer-handler/src/main/java/se/laz/casual/example/json/CasualJsonRequest.java). For native build and run examples across the example apps and chaos harness, see [`example/README.md`](example/README.md) and [`example/scripts/chaos-soak-test.md`](example/scripts/chaos-soak-test.md).

## Architecture

```
runtime/     (casual-quarkus runtime module)
deployment/  (casual-quarkus-deployment module)
```

### Build time (deployment module)

`CasualProcessor` uses Jandex to discover `@CasualService` annotations and produces `CasualServiceBuildItem`s. A `@Record(RUNTIME_INIT)` build step converts these into `CasualServiceDescriptor`s and calls `CasualServiceRecorder.registerServices()`, which resolves CDI bean instances and registers them in `CasualQuarkusServiceRegistry`.

It also finds SPI implementations at build time and produces `CasualSpiBuildItem`s. These are then registered at runtime via a build step that converts them into `CasualSPIDescriptor`s
and calls `CasualSPIRecorder.registerSpiImplementations()` to pre-register the SPI implementations into Casual JCA's handler factories.
The handlers that can be overridden this way by a user application are:
* `se.laz.casual.jca.inbound.handler.buffer.BufferHandler`
* `se.laz.casual.jca.inbound.handler.service.ServiceHandler`
* `se.laz.casual.jca.inbound.handler.service.extension.ServiceHandlerExtension`
* `se.laz.casual.api.buffer.type.fielded.marshalling.FieldedMarshaller`


| Class | Role |
|---|---|
| `CasualServiceRecorder` | Recorder that registers build-time-discovered services at runtime init |
| `CasualQuarkusServiceRegistry` | Holds service name to (bean, method) mappings |
| `CasualQuarkusServiceHandler` | SPI `ServiceHandler` (priority LEVEL_3) that dispatches inbound calls to CDI beans |
| `CasualQuarkusResourceAdapterFactory` | IronJacamar `ResourceAdapterFactory` creating RA instances, connection factories, and activation specs |
| `CasualQuarkusResourceAdapter` | `ResourceAdapter` managing lifecycle; ensures only one inbound server starts across multiple pools |
| `CasualMessageEndpoint` | CDI `@ResourceEndpoint` handling the Casual inbound protocol |

### Inbound request flow

```
Casual client
  -> inbound server
  -> CasualMessageEndpoint
  -> CasualQuarkusServiceHandler
  -> service method
  -> InboundResponse back to client
```

## Building the extension

```bash
./gradlew clean build
```

Install to Maven Local for consumption by application projects:

```bash
./gradlew clean build publishToMavenLocal
```

Requires Java 25+.

## Upgrading the Quarkus version

The Quarkus version is defined in two places:

1. **`versions.gradle`** — the `quarkus_version` variable, used by all build scripts for the platform BOM and deployment dependencies.
2. **`settings.gradle`** — the plugin version in the `pluginManagement` block. This must be a literal string because Gradle requires `pluginManagement` to be evaluated before any scripts are applied.

When upgrading, update both files to the same version. There is intentionally no `gradle.properties` in the extension — that file is reserved for local publishing credentials (signing keys, Maven Central tokens) and is never checked in.

## Related

- [Casual middleware](https://github.com/casualcore/casual)
- [Casual JCA](https://github.com/casualcore/casual-java)
- [Casual Caller](https://github.com/casualcore/casual-caller)
- [Quarkus IronJacamar extension](https://docs.quarkiverse.io/quarkus-ironjacamar/dev/)


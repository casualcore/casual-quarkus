/*
 * Copyright (c) 2026, The casual project. All rights reserved.
 *
 * This software is licensed under the MIT license, https://opensource.org/licenses/MIT
 */
package se.laz.casual.quarkus.deployment;

import io.quarkus.arc.deployment.AdditionalBeanBuildItem;
import io.quarkus.arc.deployment.BeanContainerBuildItem;
import io.quarkus.arc.deployment.ExcludedTypeBuildItem;
import io.quarkus.arc.deployment.UnremovableBeanBuildItem;
import io.quarkus.arc.processor.BuiltinScope;
import io.quarkus.deployment.annotations.BuildProducer;
import io.quarkus.deployment.annotations.BuildStep;
import io.quarkus.deployment.annotations.Record;
import io.quarkus.deployment.builditem.CombinedIndexBuildItem;
import io.quarkus.deployment.builditem.FeatureBuildItem;
import io.quarkus.deployment.builditem.IndexDependencyBuildItem;
import io.quarkus.deployment.builditem.nativeimage.ReflectiveClassBuildItem;
import io.quarkus.deployment.builditem.nativeimage.ReflectiveMethodBuildItem;
import io.quarkus.deployment.builditem.nativeimage.RuntimeInitializedClassBuildItem;
import io.quarkus.deployment.builditem.nativeimage.ServiceProviderBuildItem;
import org.jboss.jandex.AnnotationInstance;
import org.jboss.jandex.AnnotationTarget;
import org.jboss.jandex.AnnotationValue;
import org.jboss.jandex.ClassInfo;
import org.jboss.jandex.DotName;
import org.jboss.jandex.IndexView;
import org.jboss.jandex.MethodInfo;
import se.laz.casual.quarkus.CasualSPIDescriptor;
import se.laz.casual.quarkus.CasualSPIRecorder;
import se.laz.casual.quarkus.CasualSPIType;
import se.laz.casual.quarkus.CasualServiceDescriptor;
import se.laz.casual.quarkus.CasualServiceRecorder;

import java.util.ArrayList;
import java.util.Collection;
import java.util.Collections;
import java.util.HashSet;
import java.util.List;
import java.util.Set;

import static io.quarkus.deployment.annotations.ExecutionTime.RUNTIME_INIT;

/**
 * Processes Casual extension metadata during Quarkus augmentation.
 *
 * <p>Performs the following build-time tasks for both JVM and native executables:</p>
 * <ul>
 *   <li>Indexes Casual library modules ({@code casual-api}, {@code casual-event-api}, inbound
 *       handlers, caller, and JSON provider) so Jandex discovers their annotations and
 *       implementations.</li>
 *   <li>Defers initialization to runtime for Casual classes that read environment configuration
 *       or initialize Netty event loops.</li>
 *   <li>Registers native-image reflection metadata for Casual configuration, field-table,
 *       caller-configuration, service-route, and event JSON models, Netty epoll and NIO channel
 *       implementations, {@code @CasualFieldElement} models and mappers, and discovered
 *       {@code @CasualService} methods.</li>
 *   <li>Registers Casual runtime beans (resource adapter factory, service registry, message
 *       endpoint, validators, caller, and topology handler) as unremovable CDI beans, and
 *       excludes container-specific {@code casual-caller} beans replaced by Quarkus
 *       equivalents.</li>
 *   <li>Scans the combined index for {@code @Inject} constructors in the {@code casual-caller}
 *       and {@code casual-http} packages and registers those classes as CDI beans.</li>
 *   <li>Discovers {@link java.util.ServiceLoader}-only providers ({@code JsonProvider},
 *       {@code ServiceCallEventStore}) and SPI implementations ({@code BufferHandler},
 *       {@code ServiceHandler}, {@code ServiceHandlerExtension}, {@code FieldedMarshaller}),
 *       registering them for {@link java.util.ServiceLoader} and, for SPI handlers, as
 *       application-scoped CDI beans passed to {@link CasualSPIRecorder}.</li>
 *   <li>Discovers methods annotated with {@code @CasualService}, extracts their service name,
 *       category, parameter types, and Jakarta transaction type, and passes the descriptors
 *       to {@link CasualServiceRecorder} for runtime registration.</li>
 * </ul>
 */
class CasualProcessor
{
    private static final String FEATURE = "casual";
    private static final String GROUP_NAME = "se.laz.casual";
    private static final List<String> RUNTIME_INITIALIZED_CLASSES = List.of(
            "se.laz.casual.api.buffer.type.fielded.EncodingInfo",
            "se.laz.casual.api.buffer.type.fielded.json.CasualFieldedLookup",
            "se.laz.casual.config.ConfigurationDefaults",
            "se.laz.casual.config.ConfigurationService",
            "se.laz.casual.connection.caller.config.ConfigurationService",
            "se.laz.casual.event.server.ConnectionReplier",
            "se.laz.casual.event.server.handlers.FromJSONConnectDecoder",
            "se.laz.casual.jca.SpanId",
            "se.laz.casual.network.EventLoopFactory",
            "se.laz.casual.network.InboundDeactivatedContext",
            "se.laz.casual.network.InboundTopologyUpdateContext",
            "se.laz.casual.network.LogLevelProvider",
            "se.laz.casual.network.inbound.reverse.ReverseInboundMessageHandler",
            "se.laz.casual.quarkus.CasualQuarkusResourceAdapter"
    );
    private static final List<String> JSON_MODEL_CLASSES = List.of(
            "se.laz.casual.api.buffer.type.fielded.json.CasualField",
            "se.laz.casual.api.buffer.type.fielded.json.CasualFieldGroup",
            "se.laz.casual.api.buffer.type.fielded.json.CasualFielded",
            "se.laz.casual.config.json.Address",
            "se.laz.casual.config.json.Configuration",
            "se.laz.casual.config.json.Domain",
            "se.laz.casual.config.json.EventServer",
            "se.laz.casual.config.json.Inbound",
            "se.laz.casual.config.json.Outbound",
            "se.laz.casual.config.json.ReverseInbound",
            "se.laz.casual.config.json.ReverseOutbound",
            "se.laz.casual.config.json.Shutdown",
            "se.laz.casual.config.json.Startup",
            "se.laz.casual.connection.caller.config.Configuration",
            "se.laz.casual.connection.caller.services.Route",
            "se.laz.casual.connection.caller.services.ServiceRoutes",
            "se.laz.casual.event.ServiceCallEvent",
            "se.laz.casual.event.server.messages.ConnectReplyMessage"
    );
    private static final List<String> NETTY_CHANNEL_CLASSES = List.of(
            "io.netty.channel.epoll.EpollServerSocketChannel",
            "io.netty.channel.epoll.EpollSocketChannel",
            "io.netty.channel.socket.nio.NioServerSocketChannel",
            "io.netty.channel.socket.nio.NioSocketChannel"
    );
    private static final Set<String> EXCLUDED_CASUAL_CALLER_BEANS = Set.of(
            "se.laz.casual.connection.caller.topologychanged.TopologyChangedHandlerImpl",
            "se.laz.casual.connection.caller.validation.ConnectionFactoryEntryValidationTimer",
            "se.laz.casual.connection.caller.jmx.JMXStartup"
    );
    private static final DotName CASUAL_SERVICE = DotName.createSimple("se.laz.casual.api.service.CasualService");
    private static final DotName CASUAL_FIELD_ELEMENT = DotName.createSimple(
            "se.laz.casual.api.buffer.type.fielded.annotation.CasualFieldElement");
    private static final String DEFAULT_FIELDED_MAPPER =
            "se.laz.casual.api.buffer.type.fielded.mapper.PassThroughMapper";
    private static final String PASS_THROUGH_BUFFER_HANDLER =
            "se.laz.casual.jca.inbound.handler.buffer.PassThroughBufferHandler";
    private static final List<DotName> SERVICE_LOADER_ONLY_INTERFACES = List.of(
            DotName.createSimple("se.laz.casual.api.external.json.JsonProvider"),
            DotName.createSimple("se.laz.casual.event.ServiceCallEventStore")
    );
    private static final DotName TRANSACTION_ANNOTATION = DotName.createSimple("jakarta.transaction.Transactional");
    private static final System.Logger LOG = System.getLogger(CasualProcessor.class.getName());

    @BuildStep
    FeatureBuildItem feature()
    {
        return new FeatureBuildItem(FEATURE);
    }

    @BuildStep
    void initializeRuntimeStateAtRuntime(
            BuildProducer<RuntimeInitializedClassBuildItem> runtimeInitializedClasses)
    {
        RUNTIME_INITIALIZED_CLASSES.stream()
                                   .map(RuntimeInitializedClassBuildItem::new)
                                   .forEach(runtimeInitializedClasses::produce);
    }

    @BuildStep
    ReflectiveClassBuildItem registerJsonModelsForReflection()
    {
        return ReflectiveClassBuildItem.builder(JSON_MODEL_CLASSES)
                                       .methods()
                                       .fields()
                                       .unsafeAllocated()
                                       .reason("Gson serializes and deserializes Casual configuration, field table, route, and event models")
                                       .build();
    }

    @BuildStep
    ReflectiveClassBuildItem registerNettyChannelConstructorsForReflection()
    {
        return ReflectiveClassBuildItem.builder(NETTY_CHANNEL_CLASSES)
                                       .reason("Netty Bootstrap creates Casual channel implementations reflectively")
                                       .build();
    }

    @BuildStep
    void registerFieldedModelsForReflection(
            CombinedIndexBuildItem combinedIndex,
            BuildProducer<ReflectiveClassBuildItem> reflectiveClasses)
    {
        Set<String> modelClasses = new HashSet<>();
        Set<String> mapperClasses = new HashSet<>(Set.of(DEFAULT_FIELDED_MAPPER));
        for (AnnotationInstance annotation : combinedIndex.getIndex().getAnnotations(CASUAL_FIELD_ELEMENT))
        {
            AnnotationValue mapper = annotation.value("mapper");
            if (mapper != null)
            {
                mapperClasses.add(mapper.asClass().name().toString());
            }
            switch (annotation.target().kind())
            {
                case FIELD -> modelClasses.add(annotation.target().asField().declaringClass().name().toString());
                case METHOD -> modelClasses.add(annotation.target().asMethod().declaringClass().name().toString());
                case METHOD_PARAMETER -> modelClasses.add(
                        annotation.target().asMethodParameter().method().declaringClass().name().toString());
                default -> {
                    // CasualFieldElement does not target any other element type.
                }
            }
        }
        if (!modelClasses.isEmpty())
        {
            reflectiveClasses.produce(ReflectiveClassBuildItem.builder(modelClasses)
                                                              .methods()
                                                              .fields()
                                                              .reason("Casual fielded marshalling inspects annotated models")
                                                              .build());
        }
        reflectiveClasses.produce(ReflectiveClassBuildItem.builder(mapperClasses)
                                                          .reason("Casual fielded marshalling creates configured mappers reflectively")
                                                          .build());
    }

    @BuildStep
    void indexCasualDependencies(BuildProducer<IndexDependencyBuildItem> index)
    {
        // for jandex
        index.produce(new IndexDependencyBuildItem(GROUP_NAME, "casual-inbound-api"));
        index.produce(new IndexDependencyBuildItem(GROUP_NAME, "casual-inbound-handler-api"));
        index.produce(new IndexDependencyBuildItem(GROUP_NAME, "casual-api"));
        index.produce(new IndexDependencyBuildItem(GROUP_NAME, "casual-event-api"));
        // need to do this for each BufferHandler implementation that we want to support out of the box
        index.produce(new IndexDependencyBuildItem(GROUP_NAME, "casual-inbound-handler-casual-service"));
        index.produce(new IndexDependencyBuildItem(GROUP_NAME, "casual-inbound-handler-fielded-buffer"));
        index.produce(new IndexDependencyBuildItem(GROUP_NAME, "casual-json-provider-gson"));
        index.produce(new IndexDependencyBuildItem("com.google.code.gson", "gson"));
        // casual caller
        index.produce(new IndexDependencyBuildItem(GROUP_NAME, "casual-caller"));
        index.produce(new IndexDependencyBuildItem(GROUP_NAME, "casual-caller-http-client"));
    }

    @BuildStep
    void registerServiceLoaderProviders(
            CombinedIndexBuildItem combinedIndex,
            BuildProducer<ServiceProviderBuildItem> serviceProviders)
    {
        IndexView index = combinedIndex.getIndex();
        for (DotName interfaceName : SERVICE_LOADER_ONLY_INTERFACES)
        {
            for (ClassInfo implementation : index.getAllKnownImplementations(interfaceName))
            {
                serviceProviders.produce(new ServiceProviderBuildItem(
                        interfaceName.toString(),
                        implementation.name().toString()
                ));
            }
        }
    }

    @BuildStep
    void registerRuntimeBeans(BuildProducer<AdditionalBeanBuildItem> additionalBeans)
    {
        additionalBeans.produce(AdditionalBeanBuildItem.unremovableOf(
                "se.laz.casual.quarkus.CasualQuarkusResourceAdapterFactory"));
        additionalBeans.produce(AdditionalBeanBuildItem.unremovableOf(
                "se.laz.casual.quarkus.CasualQuarkusServiceRegistry"));
        additionalBeans.produce(AdditionalBeanBuildItem.unremovableOf(
                "se.laz.casual.quarkus.CasualMessageEndpoint"));
        additionalBeans.produce(AdditionalBeanBuildItem.unremovableOf(
                "se.laz.casual.quarkus.QuarkusConnectionFactoryEntryValidationTimer"));
        additionalBeans.produce(AdditionalBeanBuildItem.unremovableOf(
                "se.laz.casual.quarkus.QuarkusTopologyChangedHandler"));
        additionalBeans.produce(AdditionalBeanBuildItem.unremovableOf(
                "se.laz.casual.quarkus.validation.CasualResourceAdapterNameValidator"));
        // casual caller
        additionalBeans.produce(AdditionalBeanBuildItem.unremovableOf(
                "se.laz.casual.connection.caller.CasualCallerImpl"));
        additionalBeans.produce(AdditionalBeanBuildItem.unremovableOf(
                "se.laz.casual.connection.caller.TransactionLess"));
        additionalBeans.produce(AdditionalBeanBuildItem.unremovableOf(
                "se.laz.casual.http.HttpClient"));
    }

    @BuildStep
    void registerCasualCallerBeans(CombinedIndexBuildItem combinedIndex,
                                   BuildProducer<AdditionalBeanBuildItem> additionalBeans,
                                   BuildProducer<ExcludedTypeBuildItem> excludedTypes)
    {
        EXCLUDED_CASUAL_CALLER_BEANS.forEach(className -> excludedTypes.produce(new ExcludedTypeBuildItem(className)));

        IndexView index = combinedIndex.getIndex();
        DotName inject = DotName.createSimple("jakarta.inject.Inject");

        // Register all casual-caller classes that have @Inject constructors
        for (AnnotationInstance ann : index.getAnnotations(inject))
        {
            if (ann.target().kind() == AnnotationTarget.Kind.METHOD
                    && ann.target().asMethod().isConstructor())
            {
                String className = ann.target().asMethod().declaringClass().name().toString();
                if (!EXCLUDED_CASUAL_CALLER_BEANS.contains(className)
                        && (className.startsWith("se.laz.casual.connection.caller") || className.startsWith("se.laz.casual.http")))
                {
                    additionalBeans.produce(AdditionalBeanBuildItem.unremovableOf(className));
                }
            }
        }
        // Beans without @Inject that are still CDI-managed (no-arg constructor, no scope annotation)
        additionalBeans.produce(AdditionalBeanBuildItem.unremovableOf(
                "se.laz.casual.connection.caller.Lookup"));
        additionalBeans.produce(AdditionalBeanBuildItem.unremovableOf(
                "se.laz.casual.connection.caller.FailoverAlgorithm"));
        // Needed when running packaged applications.
        additionalBeans.produce(AdditionalBeanBuildItem.builder()
                                                       .addBeanClass("se.laz.casual.quarkus.CustomConnectionFactoryFinder")
                                                       .setUnremovable()
                                                       .build());

    }

    @BuildStep
    void registerSpiImplementationsForServiceLoader(
            CombinedIndexBuildItem combinedIndex,
            BuildProducer<ServiceProviderBuildItem> serviceProviders,
            BuildProducer<CasualSpiBuildItem> spiBuildItems,
            BuildProducer<AdditionalBeanBuildItem> additionalBeans)
    {
        // These are the SPI types that a user application can implement
        // if not, default Casual JCA implementations are used
        List<DotName> spiInterfaces = List.of(
                DotName.createSimple("se.laz.casual.jca.inbound.handler.buffer.BufferHandler"),
                DotName.createSimple("se.laz.casual.jca.inbound.handler.service.ServiceHandler"),
                DotName.createSimple("se.laz.casual.jca.inbound.handler.service.extension.ServiceHandlerExtension"),
                DotName.createSimple("se.laz.casual.api.buffer.type.fielded.marshalling.FieldedMarshaller")
        );
        IndexView index = combinedIndex.getIndex();
        for (DotName interfaceName : spiInterfaces)
        {
            String interfaceClassName = interfaceName.toString();
            for (ClassInfo implementation : index.getAllKnownImplementations(interfaceName))
            {
                String implClassName = implementation.name().toString();
                if (PASS_THROUGH_BUFFER_HANDLER.equals(implClassName))
                {
                    // BufferHandlerFactory uses this handler only when no registered handler accepts the buffer.
                    continue;
                }
                serviceProviders.produce(new ServiceProviderBuildItem(
                        interfaceClassName,
                        implClassName
                ));
                additionalBeans.produce(AdditionalBeanBuildItem.builder()
                                                               .addBeanClass(implClassName)
                                                               .setUnremovable()
                                                               .setDefaultScope(BuiltinScope.APPLICATION.getName())
                                                               .build());
                spiBuildItems.produce(new CasualSpiBuildItem(interfaceName.toString(), implClassName));
                LOG.log(System.Logger.Level.INFO, () -> "Registered SPI implementation for ServiceLoader + CDI: " + implClassName);
            }
        }
    }

    @BuildStep
    void discoverCasualServices(CombinedIndexBuildItem combinedIndex,
                                BuildProducer<UnremovableBeanBuildItem> unremovableBeans,
                                BuildProducer<CasualServiceBuildItem> casualServices,
                                BuildProducer<ReflectiveMethodBuildItem> reflectiveMethods)
    {
        Collection<AnnotationInstance> annotations = combinedIndex.getIndex()
                                                                  .getAnnotations(CASUAL_SERVICE);
        for (AnnotationInstance annotation : annotations)
        {
            if (annotation.target().kind() != AnnotationTarget.Kind.METHOD)
            {
                continue;
            }
            String className = annotation.target().asMethod().declaringClass().name().toString();
            String methodName = annotation.target().asMethod().name();
            String serviceName = annotation.value("name").asString();
            AnnotationValue categoryValue = annotation.value("category");
            String category = categoryValue != null ? categoryValue.asString() : "";

            String transactionType = null;
            AnnotationInstance txAnn = annotation.target().asMethod().annotation(TRANSACTION_ANNOTATION);
            if (txAnn != null)
            {
                AnnotationValue value = txAnn.value();
                //  defaults to REQUIRED as per:
                //  https://jakarta.ee/specifications/transactions/2.0/apidocs/jakarta/transaction/transactional
                transactionType = value != null ? value.asEnum() : "REQUIRED";
            }
            unremovableBeans.produce(UnremovableBeanBuildItem.beanClassNames(className));
            MethodInfo method = annotation.target().asMethod();
            reflectiveMethods.produce(new ReflectiveMethodBuildItem(
                    "Casual invokes service methods reflectively",
                    method
            ));
            List<String> params = method.parameters().stream()
                                        .map(p -> p.type().name().toString())
                                        .toList();
            casualServices.produce(new CasualServiceBuildItem(serviceName, className, methodName, category, params, transactionType));
        }
    }

    @BuildStep
    @Record(RUNTIME_INIT)
    void registerCasualServices(CasualServiceRecorder recorder,
                                BeanContainerBuildItem beanContainer,
                                List<CasualServiceBuildItem> casualServices)
    {
        List<CasualServiceDescriptor> descriptors = new ArrayList<>();
        for (CasualServiceBuildItem item : casualServices)
        {
            descriptors.add(new CasualServiceDescriptor(
                    item.getServiceName(),
                    item.getClassName(),
                    item.getMethodName(),
                    item.getCategory(),
                    item.getParameterTypes(),
                    item.getTransactionType()));
        }
        recorder.registerServices(beanContainer.getValue(), Collections.unmodifiableList(descriptors));
    }

    @BuildStep
    @Record(RUNTIME_INIT)
    void registerSPIImplementations(CasualSPIRecorder recorder,
                                    List<CasualSpiBuildItem> spiBuildItems)
    {
        List<CasualSPIDescriptor> descriptors = new ArrayList<>();
        for (var item : spiBuildItems)
        {
            descriptors.add(new CasualSPIDescriptor(
                    CasualSPIType.unmarshall(item.getServiceInterface()),
                    item.getImplementationClass()));
        }
        recorder.registerSpiImplementations(Collections.unmodifiableList(descriptors));
    }
}

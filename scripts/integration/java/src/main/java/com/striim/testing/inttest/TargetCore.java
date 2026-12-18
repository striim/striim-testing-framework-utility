package com.striim.testing.inttest;

import java.io.File;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.net.URL;
import java.net.URLClassLoader;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import com.webaction.proc.events.WAEvent;
import com.webaction.recovery.ImmutableStemma;
import com.webaction.recovery.Path;
import com.webaction.recovery.Position;
import com.webaction.security.Password;

/**
 * Drives a TARGET — a {@code RetriableWriter}, which emits nothing and writes to a database.
 *
 * <h2>Why it does not reuse {@link LoadedOp}</h2>
 * {@code LoadedOp} derives the core class by appending {@code .Processor} to the package named in
 * {@code Striim-Service-Implementation}, because an OpenProcessor's App is a wrapper around a
 * separate {@code Processor}. <b>A Target has no such split</b>: the class the manifest names IS
 * the writer, it is constructed by the platform through a public no-arg constructor, and it is
 * configured through {@code init(Map, Map, UUID, String)} rather than by constructor injection.
 * Nothing of {@code LoadedOp}'s sequence survives that, so this class loads its own.
 *
 * <h2>The {@code Acknowledgeable} gate is reproduced, not shortcut</h2>
 * The platform injects {@code receiptCallback} only when the adapter implements
 * {@code Acknowledgeable}; a writer without the marker is never called back and silently loses
 * whatever it had not committed. Injecting unconditionally here would make this tier pass for a
 * writer that fails in production, so the gate is checked exactly as {@code Target} checks it.
 */
final class TargetCore implements TargetDriver {

    private static final String IMPLEMENTATION = "Striim-Service-Implementation";
    private static final String INTERFACE = "Striim-Service-Interface";
    private static final String WRITER_INTERFACE = "com.webaction.proc.RetriableWriter";

    private final Class<?> writerClass;
    private final Map<String, Object> properties;
    private final String distributionId;
    private final RecordingReceiptCallback receipts;
    private final boolean recovery;
    /** Where the writer's {@code notifyAppMgr} reports go; null refuses them. */
    private final AppManagerRecord appManager;

    private Object instance;
    private boolean acknowledgeable;
    /** The current start's flow component; null for a writer without the marker. */
    private HarnessFlowComponent component;
    /** Stop-flag clears counted by the components of earlier starts. */
    private int earlierStopFlagClears;
    private Method publishMonitorEvents;
    private Method receive;
    private Method flush;
    private Method endpointCheckpoint;
    private Method close;

    private TargetCore(Class<?> writerClass, Map<String, Object> properties, String distributionId,
            RecordingReceiptCallback receipts, boolean recovery, AppManagerRecord appManager) {
        this.writerClass = writerClass;
        this.properties = properties;
        this.distributionId = distributionId;
        this.receipts = receipts;
        this.recovery = recovery;
        this.appManager = appManager;
    }

    /**
     * Loads {@code targetJar}, constructs the writer it names, and initialises it.
     *
     * @param targetJar          the shaded target jar
     * @param properties         the case's {@code properties:}, already token-rendered
     * @param passwordProperties which of those keys to wrap in a mock {@link Password}
     * @param distributionId     the distribution key the platform would pass to {@code init}
     * @param sourceTypes        the case's {@code types:} linkage, published to the static
     *                           {@code BuiltInFunc} the writer's own resolver reads
     * @param recovery           the application's RECOVERY setting, as the platform passes it
     */
    static TargetCore build(File targetJar, Map<String, Object> properties,
            List<String> passwordProperties, String distributionId, SourceTypes sourceTypes,
            boolean recovery) throws Exception {
        return build(targetJar, properties, passwordProperties, distributionId, sourceTypes,
                recovery, null);
    }

    /**
     * As above; {@code appManager} non-null models the application manager: the writer's
     * {@code notifyAppMgr} reports are accepted and recorded there rather than refused.
     */
    static TargetCore build(File targetJar, Map<String, Object> properties,
            List<String> passwordProperties, String distributionId, SourceTypes sourceTypes,
            boolean recovery, AppManagerRecord appManager) throws Exception {
        registerSourceTypes(sourceTypes);
        URL jarUrl = targetJar.toURI().toURL();
        URLClassLoader child = new URLClassLoader(new URL[] { jarUrl },
                IntegrationProcessor.class.getClassLoader());

        Map<String, String> manifest = IntegrationProcessor.manifestAttributes(targetJar);
        String declared = manifest.get(INTERFACE);
        if (declared != null && !WRITER_INTERFACE.equals(declared)) {
            throw new IllegalStateException(targetJar + " declares " + INTERFACE + "=" + declared
                    + ", so it is not a Target. A 'target:' case drives a " + WRITER_INTERFACE
                    + "; drop the 'target:' block to drive it as an OpenProcessor instead.");
        }
        String writerClassName = manifest.get(IMPLEMENTATION);
        if (writerClassName == null) {
            throw new IllegalStateException(targetJar + " has no " + IMPLEMENTATION
                    + " manifest attribute, so the harness cannot tell which class to construct");
        }

        Class<?> writerClass;
        try {
            writerClass = Class.forName(writerClassName, true, child);
        } catch (ClassNotFoundException e) {
            throw new IllegalStateException("Target class not found: " + writerClassName
                    + " (from manifest " + IMPLEMENTATION + " in " + targetJar + ")", e);
        }

        TargetCore core = new TargetCore(writerClass, targetProperties(properties, passwordProperties),
                distributionId, new RecordingReceiptCallback(), recovery, appManager);
        core.start();
        return core;
    }

    /**
     * Publishes the case's {@code types:} to the static {@code BuiltInFunc} a writer's production
     * {@code BuiltInFuncResolver} reads.
     *
     * <p>Called once per {@link #build}, not per {@link #restart()} — a restart rebuilds the
     * writer, not the case. The registry is JVM-wide and REPLACED rather than merged, which is
     * what keeps a second case in the same JVM from inheriting the first one's schemas.</p>
     */
    static void registerSourceTypes(SourceTypes sourceTypes) {
        Map<com.webaction.uuid.UUID, java.lang.reflect.Field[]> fields = new LinkedHashMap<>();
        Map<com.webaction.uuid.UUID, Map<String, String>> aliases = new LinkedHashMap<>();
        if (sourceTypes != null) {
            sourceTypes.columnsByUuid.forEach((uuid, columns) -> {
                fields.put(uuid, MockSourceFields.fieldsFor(columns));
                aliases.put(uuid, MockSourceFields.aliasesFor(columns));
            });
        }
        com.webaction.runtime.BuiltInFunc.setSourceTypes(fields, aliases);
    }

    /**
     * The properties view a target sees: a defensive copy with the named Password entries wrapped.
     *
     * <p>Deliberately NOT {@code IntegrationProcessor.enrichedProperties}. That adds the reserved
     * {@code striim.op.namespace}/{@code striim.op.sourceName} keys, which are
     * {@code AbstractOpenProcessorApp} concepts the platform injects for an OpenProcessor. A Target
     * is never given them, and handing them over here would let a writer read a key production
     * will not supply.</p>
     */
    static Map<String, Object> targetProperties(Map<String, Object> properties,
            List<String> passwordProperties) {
        Map<String, Object> props = properties == null ? new HashMap<>() : new HashMap<>(properties);
        if (passwordProperties != null) {
            for (String key : passwordProperties) {
                Object value = props.get(key);
                if (value != null && !value.toString().isEmpty()) {
                    props.put(key, new Password(value.toString()));
                }
            }
        }
        return props;
    }

    /** Constructs the writer, injects the callback if it is entitled to one, and initialises it. */
    private void start() throws Exception {
        try {
            instance = writerClass.getDeclaredConstructor().newInstance();
        } catch (NoSuchMethodException e) {
            throw new IllegalStateException(writerClass.getName() + " has no public no-argument"
                    + " constructor. The platform instantiates a Target that way, so a writer"
                    + " without one cannot be deployed at all.", e);
        } catch (InvocationTargetException e) {
            throw new IllegalStateException("Constructing " + writerClass.getName() + " threw",
                    e.getCause() != null ? e.getCause() : e);
        }

        acknowledgeable = instance instanceof com.webaction.recovery.Acknowledgeable;
        if (component != null) {
            earlierStopFlagClears += component.stopFlagClears();
            component = null;
        }
        if (acknowledgeable) {
            ((com.webaction.proc.RetriableWriter) instance).setReceiptCallback(receipts);
            // A non-null handle is what makes the writer's exception-store route send.
            component = new HarnessFlowComponent(appManager);
            ((com.webaction.proc.RetriableWriter) instance).setFlowComponent(component);
        }

        if (instance instanceof com.webaction.proc.RetriableWriter writer) {
            writer.setRecoveryEnabled(recovery);
        }

        receive = method("receive", int.class, com.webaction.event.Event.class,
                ImmutableStemma.class);
        flush = method("flush");
        endpointCheckpoint = method("getEndpointCheckpoint");
        publishMonitorEvents = method("publishMonitorEvents",
                com.webaction.runtime.monitor.MonitorEventsCollection.class);
        close = method("close");

        Method init = method("init", Map.class, Map.class, com.webaction.uuid.UUID.class,
                String.class);
        try {
            init.invoke(instance, properties, new LinkedHashMap<String, Object>(), null,
                    distributionId);
        } catch (InvocationTargetException e) {
            throw new IllegalStateException(writerClass.getName() + ".init(...) threw",
                    e.getCause() != null ? e.getCause() : e);
        }
    }

    /**
     * Delivers through {@code receive}, which holds {@code synchObject} around
     * {@code processEvent} as the platform's {@code RetriableWriter.receive} does.
     */
    @Override
    public void accept(WAEvent event, ImmutableStemma position) throws Exception {
        invoke(receive, "receive", 0, event, position);
    }

    /** Without {@code synchObject}, as the platform's {@code Target.flush} calls it. */
    @Override
    public void flush() throws Exception {
        invoke(flush, "flush");
    }

    @Override
    public String durablePosition() throws Exception {
        Object position = invoke(endpointCheckpoint, "getEndpointCheckpoint");
        return render((Position) position);
    }

    /**
     * Renders a position the way {@code AbstractWriterApp} renders it for monitoring: each path's
     * low source position, joined by {@code |}.
     *
     * <p>Sorted, which the writer's own rendering is not. A case asserts this string, and map
     * iteration order is not something a writer should be able to fail on.</p>
     */
    private static String render(Position position) {
        if (position == null || position.isEmpty()) {
            return null;
        }
        List<String> parts = new java.util.ArrayList<>();
        for (Path path : position.values()) {
            parts.add(String.valueOf(path.getLowSourcePosition()));
        }
        java.util.Collections.sort(parts);
        return String.join("|", parts);
    }

    /** The raw endpoint checkpoint the source resumes from, or null. */
    Position endpointCheckpoint() throws Exception {
        return (Position) invoke(endpointCheckpoint, "getEndpointCheckpoint");
    }

    /**
     * What the writer publishes to the platform's monitor, as name -> value.
     *
     * <p><b>The gap this closes.</b> A writer can write correctly while never overriding
     * {@code publishMonitorEvents}, leaving the platform with no throughput figures. The figures a person reads off a monitor page
     * to decide whether a flow is progressing were, until this, asserted by no one.</p>
     *
     * <p>Values are rendered as strings: a case compares text, and the counts are exact integers
     * whose string form is unambiguous. The clock-valued metrics are published here too, so a
     * report carries them for a human to read -- but a CASE must not assert them, and the manifest
     * loader refuses one that tries.</p>
     */
    Map<String, String> monitorEvents() throws Exception {
        final com.webaction.runtime.monitor.MonitorEventsCollection collection =
                new com.webaction.runtime.monitor.MonitorEventsCollection(System.currentTimeMillis());
        invoke(publishMonitorEvents, "publishMonitorEvents", collection);
        final Map<String, String> out = new LinkedHashMap<>();
        for (final com.webaction.runtime.monitor.MonitorEvent event : collection.getEvents()) {
            out.put(String.valueOf(event.getType()), String.valueOf(event.getValue()));
        }
        return out;
    }

    /** How long an injected background failure may take to end its thread. */
    static final long INJECTION_TIMEOUT_MILLIS = 30_000L;

    /**
     * Fails a background thread of the writer through the writer's own background-failure sink
     * ({@code target.background_failure:}), and returns once that thread has ended.
     *
     * <h2>The convention</h2>
     * The writer, or a class it extends, declares a no-argument method named
     * {@code backgroundFailureSink} (any visibility) that returns the sink for the current start.
     * The sink has {@code newThread(String, Runnable)}, returning a {@link Thread} whose uncaught
     * failure it reports, and {@code guard(Runnable)}, returning a task that reports what the
     * wrapped task throws and rethrows it. A writer on field's {@code AbstractWriterApp} has
     * all three. The harness makes its thread or task THROUGH that sink, so the failure takes the
     * route the writer's own background threads take, up to {@code notifyAppMgr}.
     *
     * <p>Only an {@code Acknowledgeable} writer is given a flow component here (see
     * {@link #start}); without one the writer would report "not deployed" and tell no one, so
     * this refuses instead.</p>
     *
     * @param spec    the entry: route and message
     * @param ordinal the event ordinal it fires after, for the thread's name
     */
    void injectBackgroundFailure(BackgroundFailureSpec spec, int ordinal) throws Exception {
        if (instance == null) {
            throw new IllegalStateException("the target is closed; background_failure has nothing to fail");
        }
        if (!acknowledgeable) {
            throw new IllegalStateException("target.background_failure needs a writer that implements"
                    + " com.webaction.recovery.Acknowledgeable: the harness gives only such a writer a"
                    + " flow component, and a writer with none has no application to report a"
                    + " background failure to");
        }
        Object sink = backgroundFailureSink();
        String threadName = "inttest-background-failure-" + ordinal;
        InjectedBackgroundFailure failure = new InjectedBackgroundFailure(spec.messageText());
        Runnable body = () -> {
            throw failure;
        };
        if (BackgroundFailureSpec.VIA_EXECUTOR.equals(spec.route())) {
            Runnable guarded = (Runnable) invokeSink(sink, "guard",
                    new Class<?>[] { Runnable.class }, body);
            java.util.concurrent.ExecutorService pool = java.util.concurrent.Executors
                    .newSingleThreadExecutor(task -> {
                        Thread thread = new Thread(task, threadName);
                        thread.setDaemon(true);
                        return thread;
                    });
            try {
                pool.submit(guarded).get(INJECTION_TIMEOUT_MILLIS,
                        java.util.concurrent.TimeUnit.MILLISECONDS);
                throw new IllegalStateException(sink.getClass().getName() + ".guard returned a task"
                        + " that did not throw: the injected failure never ran, or was swallowed");
            } catch (java.util.concurrent.ExecutionException ended) {
                if (ended.getCause() != failure) {
                    throw new IllegalStateException("the guarded task ended on " + ended.getCause()
                            + " rather than the injected failure", ended.getCause());
                }
            } finally {
                pool.shutdownNow();
            }
            return;
        }
        Thread thread = (Thread) invokeSink(sink, "newThread",
                new Class<?>[] { String.class, Runnable.class }, threadName, body);
        if (thread == null) {
            throw new IllegalStateException(sink.getClass().getName() + ".newThread returned null");
        }
        thread.start();
        thread.join(INJECTION_TIMEOUT_MILLIS);
        if (thread.isAlive()) {
            throw new IllegalStateException("the injected background thread " + threadName
                    + " did not end within " + INJECTION_TIMEOUT_MILLIS + " ms");
        }
    }

    /** The writer's {@code backgroundFailureSink()}, found on its class or a superclass. */
    private Object backgroundFailureSink() throws Exception {
        Method accessor = null;
        for (Class<?> c = writerClass; c != null && accessor == null; c = c.getSuperclass()) {
            try {
                accessor = c.getDeclaredMethod("backgroundFailureSink");
            } catch (NoSuchMethodException next) {
                // look further up
            }
        }
        if (accessor == null) {
            throw new IllegalStateException(writerClass.getName() + " declares no"
                    + " backgroundFailureSink() method, on itself or a superclass, so"
                    + " target.background_failure has no sink to fail through. A writer that runs"
                    + " background threads exposes its sink that way (field's AbstractWriterApp"
                    + " does); see TargetCore.injectBackgroundFailure.");
        }
        accessor.setAccessible(true);
        Object sink;
        try {
            sink = accessor.invoke(instance);
        } catch (InvocationTargetException e) {
            throw new IllegalStateException(writerClass.getName() + ".backgroundFailureSink() threw",
                    e.getCause() != null ? e.getCause() : e);
        }
        if (sink == null) {
            throw new IllegalStateException(writerClass.getName() + ".backgroundFailureSink() returned"
                    + " null: the writer has no sink for this start");
        }
        return sink;
    }

    /** Calls one of the sink's public methods, naming the convention when it is missing. */
    private static Object invokeSink(Object sink, String name, Class<?>[] types, Object... args)
            throws Exception {
        Method method;
        try {
            method = sink.getClass().getMethod(name, types);
        } catch (NoSuchMethodException e) {
            throw new IllegalStateException(sink.getClass().getName() + " has no public " + name
                    + java.util.Arrays.toString(types) + "; a background-failure sink provides"
                    + " newThread(String, Runnable) and guard(Runnable)", e);
        }
        method.setAccessible(true);
        try {
            return method.invoke(sink, args);
        } catch (InvocationTargetException e) {
            throw new IllegalStateException(sink.getClass().getName() + "." + name + " threw",
                    e.getCause() != null ? e.getCause() : e);
        }
    }

    /**
     * A STOP that fails in another component, then RESUME ({@code target.failed_stop_after:}): the
     * flow's stop flag is set and left set, and the flow's start count moves. The writer is not
     * closed, not re-inited and keeps its flow component, as on the platform (see
     * {@link HarnessFlowComponent}); the caller then replays into this same instance, and the
     * writer must see the replay itself.
     */
    void failStopAndResume() {
        if (instance == null) {
            throw new IllegalStateException("the target is closed; failed_stop_after has nothing to stop");
        }
        if (component == null) {
            throw new IllegalStateException("target.failed_stop_after needs a writer that implements"
                    + " com.webaction.recovery.Acknowledgeable: the harness gives only such a writer a"
                    + " flow component, and a writer with none has no stop flag or start count to read");
        }
        component.failStop();
        component.resume();
    }

    /** How many times the writer cleared a stop flag a failed STOP left set, across every start. */
    int stopFlagClears() {
        return earlierStopFlagClears + (component == null ? 0 : component.stopFlagClears());
    }

    /** Whether the current flow's stop flag is set. */
    boolean stopFlagSet() {
        return component != null && component.isStopping();
    }

    /** What the writer told the application manager so far; empty when it is not modelled. */
    List<TargetReport.AppManagerReport> appManagerReports() {
        return appManager == null ? List.of() : appManager.reports();
    }

    @Override
    public void restart() throws Exception {
        close();
        start();
    }

    @Override
    public int ackedEvents() {
        return receipts.events();
    }

    /** Every position the target released, in order. */
    List<String> ackedPositions() {
        return receipts.positions();
    }

    /**
     * Closes the writer. Idempotent, and idempotent even when the close itself throws — the
     * instance is released first, so a failed close is reported once rather than re-attempted by
     * whatever cleanup path calls this next.
     */
    @Override
    public void close() throws Exception {
        Object closing = instance;
        if (closing == null) {
            return;
        }
        instance = null;
        try {
            close.invoke(closing);
        } catch (InvocationTargetException e) {
            Throwable cause = e.getCause() != null ? e.getCause() : e;
            if (cause instanceof Exception) {
                throw (Exception) cause;
            }
            throw new IllegalStateException(writerClass.getName() + ".close() threw", cause);
        }
    }

    /**
     * Resolves one method of the {@code RetriableWriter} contract, naming the contract rather than
     * the reflection call when it is missing.
     */
    private Method method(String name, Class<?>... parameterTypes) {
        try {
            return writerClass.getMethod(name, parameterTypes);
        } catch (NoSuchMethodException e) {
            throw new IllegalStateException(writerClass.getName() + " has no " + name
                    + java.util.Arrays.toString(parameterTypes) + " matching the "
                    + WRITER_INTERFACE + " contract. A Target is driven through that contract, so"
                    + " a writer missing part of it cannot be deployed either.", e);
        }
    }

    /**
     * Whether the writer carries the {@code Acknowledgeable} marker, and so was given a callback.
     *
     * <p>Reported rather than assumed. Without the marker the platform never calls a writer back,
     * so it silently loses whatever it had not committed when the checkpoint advanced — and in
     * this tier it would surface only as an ack count of zero, which is also what the legitimate
     * no-recovery path produces. Naming it is what separates the two.</p>
     */
    boolean isAcknowledgeable() {
        return acknowledgeable;
    }

    private Object invoke(Method method, String name, Object... args) throws Exception {
        if (instance == null) {
            throw new IllegalStateException("the target is closed; " + name + " has nothing to call");
        }
        try {
            return method.invoke(instance, args);
        } catch (InvocationTargetException e) {
            Throwable cause = e.getCause() != null ? e.getCause() : e;
            if (cause instanceof Exception) {
                throw (Exception) cause;
            }
            throw new IllegalStateException(writerClass.getName() + "." + name + " threw", cause);
        }
    }
}

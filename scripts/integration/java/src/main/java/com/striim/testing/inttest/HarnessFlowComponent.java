package com.striim.testing.inttest;

import com.webaction.runtime.components.EntityType;
import com.webaction.runtime.components.Flow;
import com.webaction.runtime.components.FlowComponent;
import com.webaction.runtime.meta.MetaInfo;
import com.webaction.uuid.UUID;

/**
 * The flow component a harness-driven writer is attached to. It exists so the writer's
 * exception-store route ({@code common.ExceptionStoreNotifier}) has a non-null handle and sends.
 *
 * <p><b>It sits in an application that declares an exception store.</b> Since OpenProcessorCommon
 * I9 the route ({@code ExceptionStorePublisher}) reads the application off the component
 * ({@code getTopLevelFlow().getMetaInfo()}) and refuses to publish when it names no store, as the
 * platform drops such events. A case that asserts {@code exception_store} rows is a case whose
 * application, on a server, said {@code USE EXCEPTIONSTORE}; so every harness application does, by
 * default. The writer's owner flow ({@code setOwnerFlow}) stays unset:
 * setting it would send DatabaseJdbcWriter to the metadata repository, which this tier lacks.</p>
 *
 * <p><b>The component itself carries no metadata.</b> A writer names its logger and its MBean
 * after {@code getMetaInfo()} once that answers; left null, both keep the module name they had
 * before the component modelled anything, so no existing case's log or MBean changes. The
 * exception store records the component's name and type as null, which nothing asserts.</p>
 *
 * <p>The base's background-failure path reports through {@code notifyAppMgr}. By default the
 * stand-in refuses it (this tier has no application to halt); that path catches the refusal and
 * logs it, as it logged {@code notifyException}'s before. A case that asserts
 * {@code app_manager:} gets a component built with an {@link AppManagerRecord}: it accepts each
 * report, as a deployed component's application manager does, and records it for the run report.
 * The halt or crash the platform would then make is not modelled; the drive goes on.</p>
 *
 * <p><b>A failed STOP, then RESUME</b> ({@code target.failed_stop_after:}, {@link #failStop},
 * {@link #resume}). On 5.4.0.6G (cfr) {@code FlowComponent.stop()} sets the stop flag, runs
 * {@code stopImpl()} and clears the flag after it; {@code Flow.stopImpl} has no handler, so a
 * component's {@code stop()} that throws leaves the APPLICATION flow's flag set and the Target
 * running (never closed). Nothing in {@code Flow} clears it again: RESUME's start moves the flow's
 * start count ({@code NodeManager.epochNumber}) and {@code Target.start()} returns at once because
 * the Target is still running. A component reads the flow's flag ({@code isStopping()} delegates
 * to the flow) and clears it with {@code setIsStopping(false)}, which also clears the flow's.
 * {@link #stopFlagClears} counts those clears of a flag {@link #failStop} set.</p>
 */
final class HarnessFlowComponent extends FlowComponent {

    /** The namespace and name of the application every harness component sits in. */
    static final String APP_NAMESPACE = "inttest";
    static final String APP_NAME = "app";

    /** The flow's start count, as the platform's NodeManager.epochNumber: each writer start is one. */
    private static final java.util.concurrent.atomic.AtomicLong STARTS = new java.util.concurrent.atomic.AtomicLong();

    /** Where accepted reports go; null when the case does not model the application manager. */
    private final AppManagerRecord appManager;

    /** Whether the flag now set was set by {@link #failStop}, so its clear is counted. */
    private volatile boolean failedStopFlag;

    /** How many times the component cleared a flag {@link #failStop} set. */
    private final java.util.concurrent.atomic.AtomicInteger stopFlagClears = new java.util.concurrent.atomic.AtomicInteger();

    HarnessFlowComponent() {
        this(null);
    }

    /** @param appManager records {@code notifyAppMgr} reports; null refuses them, as before */
    HarnessFlowComponent(final AppManagerRecord appManager) {
        this.appManager = appManager;
        Flow flow = new Flow(application());
        flow.setNodeManager(new com.webaction.appmanager.NodeManager(STARTS.incrementAndGet()));
        setFlow(flow);
    }

    /**
     * Records the report when the case models the application manager; otherwise refuses it, as
     * {@link FlowComponent#notifyAppMgr} does in this tier. Like the real method, it tells no one
     * when the component is in no flow.
     *
     * <p>Unlike the real method, a report whose cause chain holds an {@code InterruptedException}
     * is recorded rather than dropped: the record shows what the component sent.</p>
     */
    @Override
    public void notifyAppMgr(final Exception exception) {
        if (appManager == null) {
            super.notifyAppMgr(exception);
            return;
        }
        if (getTopLevelFlow() == null) {
            return;
        }
        appManager.record(exception);
    }

    /**
     * A STOP that failed in another component: the application flow's stop flag is left set, and
     * this component (the Target) is neither stopped nor closed.
     */
    void failStop() {
        failedStopFlag = true;
        getFlow().setIsStopping(true);
    }

    /**
     * RESUME after that failed STOP: the flow's start count moves, as at every start. The flag is
     * left as the failed STOP left it (nothing in the platform's start clears it), and the Target,
     * still running, is not started again.
     */
    void resume() {
        getFlow().getNodeManager().epochNumber = STARTS.incrementAndGet();
    }

    /** Counts a clear of a flag {@link #failStop} set, then clears as the real class does. */
    @Override
    public void setIsStopping(final boolean isStopping) {
        if (!isStopping && failedStopFlag && isStopping()) {
            failedStopFlag = false;
            stopFlagClears.incrementAndGet();
        }
        super.setIsStopping(isStopping);
    }

    /** How many times the writer cleared a stop flag a failed STOP left set. */
    int stopFlagClears() {
        return stopFlagClears.get();
    }

    /** An application, with an exception store, as {@code CREATE APPLICATION ... USE EXCEPTIONSTORE}. */
    static MetaInfo.Flow application() {
        MetaInfo.Flow app = new MetaInfo.Flow();
        app.nsName = APP_NAMESPACE;
        app.name = APP_NAME;
        app.uuid = new UUID(0L, 1L);
        app.type = EntityType.APPLICATION;
        app.exceptionstoreName = APP_NAME + "_ExceptionStore";
        return app;
    }
}

package com.striim.testing.inttest;

import java.io.File;
import java.util.List;
import java.util.Map;

import com.webaction.event.Event;
import com.webaction.proc.events.WAEvent;
import com.webaction.uuid.UUID;

/**
 * Drives a TARGET for the perf tier: {@code accept} per event, one {@code flush} per window.
 *
 * <p><b>T3.</b> The perf tier could not drive a target at all — {@code perfmanifest.py} had no
 * {@code target:} key and this driver had no target path — so a writer's throughput had never been
 * measured by any tier. Every perf case before this one drives an OpenProcessor or a reader.</p>
 *
 * <p><b>A target emits nothing</b>, so {@link #processEvent} returns an empty list and the
 * measured "output events" of a target case are always zero. That is not a defect in the number:
 * it is what a writer is. What the tier measures instead is <b>input events through a window that
 * ends in a flush</b> — see {@link EventDriver#endOfWindow()} and §64.3.</p>
 *
 * <p><b>Positions are attached</b> by default, one per event, exactly as {@code IntegrationProcessor}
 * does, so the writer takes its recovery path (checkpoint write, position acks). With
 * {@code target.positions: false} every event arrives with a null position and the writer is told
 * RECOVERY is off, as the regression tier's no-recovery path does: that measures an app deployed
 * without RECOVERY. The ack count still accumulates through count-only acks, so the window's
 * write evidence is read the same way.</p>
 */
final class TargetPerfCore implements EventDriver {

    private final TargetCore core;
    private final String distributionId;
    private final boolean positions;
    private long ordinal;

    private TargetPerfCore(final TargetCore core, final String distributionId,
                           final boolean positions) {
        this.core = core;
        this.distributionId = distributionId;
        this.positions = positions;
    }

    /**
     * @param opJar              the writer's jar
     * @param properties         its property map, already token-substituted
     * @param types              the source-schema map, as the request carries it
     * @param passwordProperties property keys to wrap in the mock {@code Password}
     * @param positions          attach a position per event and enable RECOVERY; false drives
     *                           the no-recovery path (null positions, RECOVERY off)
     */
    static TargetPerfCore build(final File opJar, final Map<String, Object> properties,
                                final Map<String, Object> types,
                                final List<String> passwordProperties,
                                final String distributionId,
                                final boolean positions,
                                final List<WAEvent> templates) throws Exception {
        final String distribution = distributionId == null ? "perftest" : distributionId;
        final SourceTypes sourceTypes = SourceTypes.from(types);
        // ⚠ STAMPED BEFORE THE CORE IS BUILT, exactly as IntegrationProcessor does it. Without
        // this the writer resolves a type it was never given and fails with "the source type for
        // <table> declares 0 field(s)" -- a message about the TARGET table that is really about
        // the events never having been told which source type they are.
        sourceTypes.stamp(templates);
        final TargetCore core = TargetCore.build(opJar, properties, passwordProperties,
                distribution, sourceTypes, positions);
        return new TargetPerfCore(core, distribution, positions);
    }

    @Override
    public List<WAEvent> processEvent(final Event event) throws Exception {
        ordinal++;
        core.accept(EventDriver.requireWAEvent(event, "a target: case"), positions
                ? new com.webaction.recovery.ImmutableStemma(
                        POSITION_COMPONENT, distributionId, new OrdinalPosition(ordinal))
                : null);
        // A target emits nothing. Returning an immutable empty list rather than null keeps the
        // perf loop's `emitted.size()` arithmetic identical for every driver.
        return List.of();
    }

    @Override
    public void endOfWindow() throws Exception {
        // THE MEASUREMENT. accept() only accumulates; this is where the round trips, the
        // transaction and the checkpoint happen, and it is called inside the timed region.
        core.flush();
    }

    @Override
    public boolean writes() {
        return true;
    }

    @Override
    public long acknowledgedEvents() {
        return core.isAcknowledgeable() ? core.ackedEvents() : -1;
    }

    @Override
    public String publishedProcessed() throws Exception {
        return core.monitorEvents().get("PROCESSED");
    }

    @Override
    public void close() throws Exception {
        core.close();
    }

    /** Matches {@code IntegrationProcessor}'s, so a position means the same thing in both tiers. */
    private static final UUID POSITION_COMPONENT = new UUID(0L, -1L);
}

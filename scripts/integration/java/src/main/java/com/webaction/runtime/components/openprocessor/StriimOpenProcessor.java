package com.webaction.runtime.components.openprocessor;

import java.util.Collections;
import java.util.List;
import java.util.Map;

import com.webaction.recovery.ImmutableStemma;
import com.webaction.runtime.containers.IBatch;
import com.webaction.runtime.containers.ITaskEvent;
import com.webaction.runtime.containers.TaskEvent;
import com.webaction.runtime.containers.WAEvent;

/**
 * Mock of the platform's {@code StriimOpenProcessor}, the base of an Open Processor's App (field's
 * {@code AbstractConvertingOpenProcessorApp}), for {@code app:} cases: the harness builds the App
 * the jar's manifest names and drives it as {@link OpenProcessor} does.
 *
 * <p>Members and semantics as on 5.4.0.6G (cfr), except: {@code Runnable} stands for the platform's
 * {@code Processor} interface; {@code getRemoved}, {@code lookup}, {@code lookupKey},
 * {@code setEnrichmentComponent} and {@code notifySamplingEvent} are absent (no window, no
 * enrichment); {@code setAggVec}/{@code getAggVec} are not declared (the platform's
 * {@code Processor} declares them; an App that overrides them keeps its own).</p>
 */
public abstract class StriimOpenProcessor implements Runnable {

    private OpenProcessor openProcessor;
    private ITaskEvent currentEvent;
    private Map<String, Object> properties;

    public final void setEvent(final ITaskEvent event) {
        this.currentEvent = event;
    }

    public final void init(final Map<String, Object> properties) throws Exception {
        this.properties = properties;
    }

    public final void send(final List<WAEvent> added, final List<WAEvent> removed) {
        openProcessor.doOutput(added, removed);
    }

    public final void send(final ITaskEvent batch) throws Exception {
        openProcessor.doOutput(batch);
    }

    public final void send(final Object o) {
        if (o == null) {
            return;
        }
        // The real class attaches the batch-wide low position when the flow recovers; this tier
        // drives an App without RECOVERY, so the position is null, as there.
        openProcessor.doOutput(TaskEvent.createStreamEvent(
                Collections.singletonList(new WAEvent(o, (ImmutableStemma) null))));
    }

    public void close() throws Exception {
    }

    public void start() throws Exception {
    }

    public void setOpenProcessor(final OpenProcessor openProcessor) {
        this.openProcessor = openProcessor;
    }

    public final Map<String, Object> getProperties() {
        return properties;
    }

    public final IBatch<WAEvent> getAdded() {
        return currentEvent.batch();
    }

    public void flush() throws Exception {
    }
}

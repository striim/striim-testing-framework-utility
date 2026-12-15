package com.webaction.runtime.components.openprocessor;

import java.util.ArrayList;
import java.util.List;

import com.webaction.runtime.components.FlowComponent;
import com.webaction.runtime.containers.ITaskEvent;
import com.webaction.runtime.containers.WAEvent;
import com.webaction.runtime.meta.MetaInfo;

/**
 * Mock of the platform's {@code OpenProcessor}: the flow component an Open Processor's App is
 * handed ({@code setOpenProcessor}) and sends through ({@code doOutput}). Here it records what the
 * App sent. {@code notifyAppMgr} refuses, as the base stand-in does.
 */
public class OpenProcessor extends FlowComponent {

    private final List<WAEvent> output = new ArrayList<>();

    /** Harness-only: a component described by {@code info}. */
    protected OpenProcessor(final MetaInfo.MetaObject info) {
        super(info);
    }

    void doOutput(final ITaskEvent event) {
        synchronized (output) {
            for (WAEvent e : event.batch()) {
                output.add(e);
            }
        }
    }

    void doOutput(final List<WAEvent> added, final List<WAEvent> removed) {
        synchronized (output) {
            output.addAll(added);
        }
    }

    /** Harness-only: what the App sent so far. */
    public final List<WAEvent> sent() {
        synchronized (output) {
            return new ArrayList<>(output);
        }
    }
}

package com.striim.testing.inttest;

import com.webaction.runtime.components.EntityType;
import com.webaction.runtime.components.Flow;
import com.webaction.runtime.components.openprocessor.OpenProcessor;
import com.webaction.runtime.meta.MetaInfo;
import com.webaction.uuid.UUID;

/**
 * The {@code OpenProcessor} component an {@code app:} case's App is handed: named
 * {@code <namespace>.<sourceName>} (the request's, default {@code inttest.source}) and sitting in
 * the harness application ({@link HarnessFlowComponent#application()}), so the App's identity,
 * logger tag and MON line name read as on a server: {@code inttest.app.source}.
 */
final class HarnessOpenProcessor extends OpenProcessor {

    HarnessOpenProcessor(final String namespace, final String name) {
        super(meta(namespace, name));
        Flow flow = new Flow(HarnessFlowComponent.application());
        flow.setNodeManager(new com.webaction.appmanager.NodeManager(1L));
        setFlow(flow);
    }

    private static MetaInfo.MetaObject meta(final String namespace, final String name) {
        MetaInfo.MetaObject info = new MetaInfo.MetaObject();
        info.nsName = namespace;
        info.name = name;
        info.uuid = new UUID(0L, 3L);
        info.type = EntityType.OPENPROCESSOR;
        return info;
    }
}

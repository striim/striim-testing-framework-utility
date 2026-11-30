package com.striim.testing.inttest;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

/** The bean type drops the module version in every numbering scheme, as OpJmxRegistry does. */
class JmxSnapshotTypeTest {

    @Test
    void stripsMajorMinorVersions() {
        assertEquals("ExampleCacheOp", JmxSnapshot.unversioned("ExampleCacheOpV8_7"));
        assertEquals("ExampleReader", JmxSnapshot.unversioned("ExampleReaderV2_5"));
    }

    @Test
    void stripsLetterVersions() {
        assertEquals("LookupOp", JmxSnapshot.unversioned("LookupOpV8F"));
        assertEquals("LookupOp", JmxSnapshot.unversioned("LookupOpV1"));
    }

    @Test
    void stripsFieldVersions() {
        assertEquals("ExampleCacheOp", JmxSnapshot.unversioned("ExampleCacheOpV2v7"));
    }

    @Test
    void keepsTheNameTag() {
        assertEquals("ExampleCacheOpCustExt", JmxSnapshot.unversioned("ExampleCacheOpCustExtV2v7"));
    }

    @Test
    void leavesAnUnversionedSegmentAlone() {
        assertEquals("LookupOp", JmxSnapshot.unversioned("LookupOp"));
    }
}

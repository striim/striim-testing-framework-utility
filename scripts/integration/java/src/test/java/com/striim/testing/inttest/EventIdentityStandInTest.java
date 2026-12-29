package com.striim.testing.inttest;

import com.webaction.proc.events.WAEvent;
import com.webaction.uuid.UUID;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;

/** The expected texts were printed by the platform's own UUID (Platform 5.4.4.0). */
class EventIdentityStandInTest {

    @Test
    void uuidTextIsThePlatforms() {
        assertEquals("00000000-0000-0001-0000-000000000002", new UUID(1L, 2L).getUUIDString());
        assertEquals("01b69b4b-a630-f34e-ffff-fffffffffffb",
                new UUID(123456789012345678L, -5L).getUUIDString());
    }

    @Test
    void anEventStartsWithNoTimeAndNoKey() {
        final WAEvent e = new WAEvent();
        assertEquals(0L, e.timeStamp);
        assertNull(e.key);
    }
}

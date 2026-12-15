package com.striim.testing.inttest;

/** What an {@code app:} run writes to its output file. Its log is read with {@code expect_log}. */
public final class AppReport {

    /** How many events the App was fed. */
    public int eventsIn;

    /** How many events the App sent. */
    public int eventsSent;

    /** How long the driver waited for {@code app.await_log}, in milliseconds; 0 when it did not. */
    public long awaitedMillis;
}

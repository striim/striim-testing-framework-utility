package com.striim.testing.inttest;

/**
 * The {@code app:} block of a {@code test.yaml}, as it arrives on the request wire
 * (docs/INTEGRATION-TESTS.md): drive an Open Processor's App (the class the jar's manifest names)
 * as the platform's {@code OpenProcessor} does, rather than its core. The input events, if any,
 * are fed as one batch ({@code setEvent}, {@code run()}).
 */
public final class AppSpec {

    /**
     * Hold the started App until its standard output or error has carried this text, then close
     * it. Null closes it right after the batch. This is how a case waits for something the App
     * does on its own clock, as the {@code EnableMetrics} line (first logged on the schedule's
     * first tick, 15 s after the start).
     */
    public String awaitLog;

    /** How long to wait for {@link #awaitLog}; null means 30 s. */
    public Integer awaitSeconds;

    int awaitMillis() {
        return (awaitSeconds == null ? 30 : awaitSeconds) * 1000;
    }
}

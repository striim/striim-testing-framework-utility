package com.striim.testing.inttest;

/**
 * What a {@code target.background_failure:} entry ends a background thread with. An
 * {@code Error}, because that is what a background thread's own catch blocks do not catch, and
 * what a component's background-failure sink exists to report.
 */
public final class InjectedBackgroundFailure extends Error {

    private static final long serialVersionUID = 1L;

    InjectedBackgroundFailure(final String message) {
        super(message);
    }
}

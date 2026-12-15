package com.striim.testing.inttest;

/**
 * One {@code target.background_failure:} entry, as it arrives on the request wire
 * (docs/INTEGRATION-TESTS.md): after event {@link #after}, fail a background thread of the writer
 * through the writer's own background-failure sink.
 *
 * <p>The harness cannot reach a thread the writer made, so it makes one THROUGH the writer's sink
 * ({@link TargetCore#injectBackgroundFailure}): a thread from the sink's {@code newThread}, or a
 * task wrapped by its {@code guard} and run on an executor. Either ends on an
 * {@link InjectedBackgroundFailure}, which is what the writer's own threads hand the sink when
 * they cannot go on. What the writer then tells the application manager is in the run report's
 * {@code appManager}.</p>
 */
public final class BackgroundFailureSpec {

    /** The thread route: a thread made by the sink's {@code newThread}, ended by an uncaught failure. */
    public static final String VIA_THREAD = "thread";

    /** The executor route: a task wrapped by the sink's {@code guard}, run on an executor. */
    public static final String VIA_EXECUTOR = "executor";

    /** The 1-based event ordinal after which the failure is injected, as {@code restart_after}. */
    public int after;

    /** {@link #VIA_THREAD} (the default when null) or {@link #VIA_EXECUTOR}. */
    public String via;

    /** The injected failure's message; null for the default, which names the ordinal. */
    public String message;

    /** {@link #via}, defaulted. */
    String route() {
        return via == null ? VIA_THREAD : via;
    }

    /** {@link #message}, defaulted. */
    String messageText() {
        return message != null ? message
                : "background failure injected by the integration harness after event " + after;
    }
}

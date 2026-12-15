package com.striim.testing.inttest;

import java.io.File;
import java.io.OutputStream;
import java.io.PrintStream;
import java.lang.reflect.InvocationTargetException;
import java.net.URL;
import java.net.URLClassLoader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

import com.webaction.proc.events.WAEvent;
import com.webaction.runtime.components.openprocessor.StriimOpenProcessor;
import com.webaction.runtime.containers.TaskEvent;

/**
 * Drives an Open Processor's APP ({@code app:} cases): the {@code StriimOpenProcessor} the jar's
 * manifest names, rather than the core {@link OperatorCore} drives.
 *
 * <h2>Why the core is not enough</h2>
 * What the App does around its core is not reached through the core: field's
 * {@code AbstractConvertingOpenProcessorApp} reads {@code EnableMetrics}, counts what passes, and
 * logs the MON line from its own schedule thread (first tick 15 s after the start). The platform
 * never polls an Open Processor, so that line is the only monitor output an OP has, and only a
 * started App makes it.
 *
 * <h2>The start, as {@code OpenProcessor.start} makes it (5.4.0.6G, cfr)</h2>
 * The no-argument constructor, {@code setOpenProcessor} (a {@link HarnessOpenProcessor}),
 * {@code init} with the case's properties (Password-wrapped as for a target, no reserved keys:
 * the App adds those itself), {@code start()}. The input is one batch: {@code setEvent} and
 * {@code run()}. Then, with {@code await_log}, the App is held until its output carries the text;
 * then {@code close()}. The context class loader is the App's loader throughout. RECOVERY is off.
 */
final class AppCore {

    private static final String IMPLEMENTATION = "Striim-Service-Implementation";
    private static final String INTERFACE = "Striim-Service-Interface";
    private static final String OP_INTERFACE =
            "com.webaction.runtime.components.openprocessor.StriimOpenProcessor";

    private AppCore() {
    }

    static AppReport drive(File opJar, Map<String, Object> properties, List<WAEvent> input,
            Map<String, Object> types, List<String> passwordProperties, String namespace,
            String sourceName, AppSpec spec) throws Exception {
        if (spec.awaitLog != null && spec.awaitLog.isBlank()) {
            throw new IllegalArgumentException("app.await_log must be non-blank text");
        }
        if (spec.awaitMillis() < 1) {
            throw new IllegalArgumentException("app.await_seconds must be at least 1, got " + spec.awaitSeconds);
        }
        SourceTypes sourceTypes = SourceTypes.from(types);
        sourceTypes.stamp(input);
        TargetCore.registerSourceTypes(sourceTypes);

        Map<String, String> manifest = IntegrationProcessor.manifestAttributes(opJar);
        String declared = manifest.get(INTERFACE);
        if (declared != null && !OP_INTERFACE.equals(declared.trim())) {
            throw new IllegalStateException(opJar + " declares " + INTERFACE + "=" + declared
                    + ", so it is not an Open Processor. An 'app:' case drives a " + OP_INTERFACE + ".");
        }
        String appClassName = manifest.get(IMPLEMENTATION);
        if (appClassName == null) {
            throw new IllegalStateException(opJar + " has no " + IMPLEMENTATION
                    + " manifest attribute, so the harness cannot tell which class to construct");
        }
        appClassName = appClassName.trim();

        // Before the App is loaded: a logger that captured the stream at construction would
        // otherwise write past the watch.
        Watch watch = Watch.install();
        Thread thread = Thread.currentThread();
        ClassLoader previous = thread.getContextClassLoader();
        URLClassLoader child = new URLClassLoader(new URL[] { opJar.toURI().toURL() },
                IntegrationProcessor.class.getClassLoader());
        thread.setContextClassLoader(child);
        AppReport report = new AppReport();
        try {
            Class<?> appClass;
            try {
                appClass = Class.forName(appClassName, true, child);
            } catch (ClassNotFoundException e) {
                throw new IllegalStateException("App class not found: " + appClassName
                        + " (from manifest " + IMPLEMENTATION + " in " + opJar + ")", e);
            }
            if (!StriimOpenProcessor.class.isAssignableFrom(appClass)) {
                throw new IllegalStateException(appClassName + " does not extend " + OP_INTERFACE
                        + "; an 'app:' case drives an Open Processor's App.");
            }
            StriimOpenProcessor app;
            try {
                app = (StriimOpenProcessor) appClass.getDeclaredConstructor().newInstance();
            } catch (NoSuchMethodException e) {
                throw new IllegalStateException(appClassName + " has no public no-argument"
                        + " constructor. The platform instantiates an App that way.", e);
            } catch (InvocationTargetException e) {
                throw new IllegalStateException("Constructing " + appClassName + " threw",
                        e.getCause() != null ? e.getCause() : e);
            }
            HarnessOpenProcessor component = new HarnessOpenProcessor(
                    namespace == null ? "inttest" : namespace, sourceName == null ? "source" : sourceName);
            try {
                app.setOpenProcessor(component);
                app.init(TargetCore.targetProperties(properties, passwordProperties));
                app.start();
                if (!input.isEmpty()) {
                    List<com.webaction.runtime.containers.WAEvent> batch = new ArrayList<>(input.size());
                    for (WAEvent event : input) {
                        batch.add(new com.webaction.runtime.containers.WAEvent(event, null));
                    }
                    app.setEvent(TaskEvent.createStreamEvent(batch));
                    app.run();
                    report.eventsIn = input.size();
                }
                if (spec.awaitLog != null) {
                    long started = System.nanoTime();
                    if (!watch.await(spec.awaitLog, spec.awaitMillis())) {
                        throw new IllegalStateException("the App did not log '" + spec.awaitLog
                                + "' within " + spec.awaitMillis() / 1000 + " s (app.await_log)");
                    }
                    report.awaitedMillis = (System.nanoTime() - started) / 1_000_000L;
                }
                report.eventsSent = component.sent().size();
            } catch (Exception driveFailure) {
                try {
                    app.close();
                } catch (Exception closeFailure) {
                    driveFailure.addSuppressed(closeFailure);
                }
                throw driveFailure;
            }
            app.close();
        } finally {
            thread.setContextClassLoader(previous);
            watch.uninstall();
        }
        return report;
    }

    /**
     * Watches {@code System.out} and {@code System.err} for a text while passing everything on.
     * Keeps the last {@link #KEEP} characters, enough for any one line to be found whole.
     */
    static final class Watch {

        static final int KEEP = 1 << 16;

        private final PrintStream out;
        private final PrintStream err;
        private final StringBuilder seen = new StringBuilder();

        private Watch(PrintStream out, PrintStream err) {
            this.out = out;
            this.err = err;
        }

        static Watch install() {
            Watch watch = new Watch(System.out, System.err);
            System.setOut(new PrintStream(watch.tee(watch.out), true, StandardCharsets.UTF_8));
            System.setErr(new PrintStream(watch.tee(watch.err), true, StandardCharsets.UTF_8));
            return watch;
        }

        void uninstall() {
            System.out.flush();
            System.err.flush();
            System.setOut(out);
            System.setErr(err);
        }

        private OutputStream tee(PrintStream to) {
            return new OutputStream() {
                @Override
                public void write(int b) {
                    write(new byte[] { (byte) b }, 0, 1);
                }

                @Override
                public void write(byte[] b, int off, int len) {
                    to.write(b, off, len);
                    synchronized (seen) {
                        seen.append(new String(b, off, len, StandardCharsets.UTF_8));
                        if (seen.length() > KEEP) {
                            seen.delete(0, seen.length() - KEEP);
                        }
                        seen.notifyAll();
                    }
                }

                @Override
                public void flush() {
                    to.flush();
                }
            };
        }

        /** Whether {@code text} has appeared, waiting up to {@code millis}. */
        boolean await(String text, long millis) throws InterruptedException {
            long deadline = System.currentTimeMillis() + millis;
            synchronized (seen) {
                while (seen.indexOf(text) < 0) {
                    long left = deadline - System.currentTimeMillis();
                    if (left <= 0) {
                        return false;
                    }
                    seen.wait(left);
                }
                return true;
            }
        }
    }
}

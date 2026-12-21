package com.striim.testing.inttest;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.junit.jupiter.api.Assumptions.assumeTrue;

import java.io.File;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.jar.Attributes;
import java.util.jar.JarEntry;
import java.util.jar.JarOutputStream;
import java.util.jar.Manifest;

import javax.tools.JavaCompiler;
import javax.tools.ToolProvider;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

/**
 * {@code target.background_failure:} fails a background thread of the writer through the writer's
 * own sink, and {@code assert.app_manager:} reads what the writer then told the application
 * manager.
 *
 * <p>The stub writer's sink has the shape of field's {@code BackgroundFailureSink}/
 * {@code BackgroundRun}: {@code newThread} installs an uncaught-exception handler, {@code guard}
 * reports and rethrows, and a failure is reported through {@code notifyAppMgr} once per start.
 * The accessor sits on a superclass, as {@code AbstractWriterApp.backgroundFailureSink()} does.</p>
 */
class BackgroundFailureInjectionTest {

    @TempDir
    Path tempDir;

    private static final String FIVE = "["
            + "{\"metadata\":{\"id\":\"e1\"}},{\"metadata\":{\"id\":\"e2\"}},"
            + "{\"metadata\":{\"id\":\"e3\"}},{\"metadata\":{\"id\":\"e4\"}},"
            + "{\"metadata\":{\"id\":\"e5\"}}]";

    private static BackgroundFailureSpec failure(int after, String via, String message) {
        BackgroundFailureSpec spec = new BackgroundFailureSpec();
        spec.after = after;
        spec.via = via;
        spec.message = message;
        return spec;
    }

    private TargetReport drive(String writer, TargetSpec spec) throws Exception {
        return IntegrationProcessor.driveTarget(writerJar(writer), Map.of(),
                WAEventJsonFactory.readEvents(FIVE), null, null, spec);
    }

    private static TargetSpec modelled(BackgroundFailureSpec... failures) {
        TargetSpec spec = new TargetSpec();
        spec.appManager = Boolean.TRUE;
        spec.backgroundFailures = List.of(failures);
        return spec;
    }

    @Test
    void aThreadFromTheSinkThatDiesIsReportedToTheApplicationManager() throws Exception {
        TargetReport report = drive("AckWriter", modelled(failure(2, null, "loader died")));
        assertEquals(1, report.backgroundFailuresInjected);
        assertEquals(1, report.appManager.size());
        TargetReport.AppManagerReport got = report.appManager.get(0);
        assertEquals("java.lang.RuntimeException", got.exception);
        assertTrue(got.message.contains("InjectedBackgroundFailure: loader died"), got.message);
        assertEquals("inttest-background-failure-2", got.thread, "reported from the dying thread");
        assertTrue(got.cause.contains("loader died"), got.cause);
        assertEquals(5, report.eventsAccepted, "the drive goes on: the halt is not modelled");
    }

    @Test
    void aGuardedTaskOnAnExecutorIsReportedToo() throws Exception {
        TargetReport report = drive("AckWriter", modelled(failure(5, "executor", null)));
        assertEquals(1, report.appManager.size());
        TargetReport.AppManagerReport got = report.appManager.get(0);
        assertTrue(got.message.contains("injected by the integration harness after event 5"),
                got.message);
        assertEquals("inttest-background-failure-5", got.thread);
    }

    @Test
    void eachEntryFiresOnceAndARestartIsANewRun() throws Exception {
        // Two failures in the first start: reported once. The restart after 2 begins a new run,
        // and the replay passes ordinal 2 again without firing it twice; the failure at 3 is the
        // new run's first.
        TargetSpec spec = modelled(failure(1, null, "a"), failure(2, null, "b"),
                failure(3, "executor", "c"));
        spec.restartAfter = List.of(2);
        TargetReport report = drive("AckWriter", spec);
        assertEquals(1, report.restarts);
        assertEquals(3, report.backgroundFailuresInjected);
        assertEquals(2, report.appManager.size(), String.valueOf(report.appManager.size()));
        assertTrue(report.appManager.get(0).message.endsWith(": a"), report.appManager.get(0).message);
        assertTrue(report.appManager.get(1).message.endsWith(": c"), report.appManager.get(1).message);
    }

    @Test
    void aModelledCaseWithNoFailureRecordsNothing() throws Exception {
        TargetSpec spec = new TargetSpec();
        spec.appManager = Boolean.TRUE;
        TargetReport report = drive("AckWriter", spec);
        assertTrue(report.appManager.isEmpty());
        assertEquals(0, report.backgroundFailuresInjected);
    }

    @Test
    void anInjectionWithoutTheModelledApplicationManagerIsRefused() {
        TargetSpec spec = modelled(failure(1, null, null));
        spec.appManager = null;
        IllegalArgumentException e = assertThrows(IllegalArgumentException.class,
                () -> drive("AckWriter", spec));
        assertTrue(e.getMessage().contains("assert.app_manager"), e.getMessage());
    }

    @Test
    void anOrdinalOutsideTheInputOrAnUnknownRouteIsRefused() {
        IllegalArgumentException beyond = assertThrows(IllegalArgumentException.class,
                () -> drive("AckWriter", modelled(failure(6, null, null))));
        assertTrue(beyond.getMessage().contains("between 1 and that count"), beyond.getMessage());
        IllegalArgumentException route = assertThrows(IllegalArgumentException.class,
                () -> drive("AckWriter", modelled(failure(1, "timer", null))));
        assertTrue(route.getMessage().contains("'thread' or 'executor'"), route.getMessage());
    }

    @Test
    void aWriterWithoutASinkAccessorIsNamed() {
        IllegalStateException e = assertThrows(IllegalStateException.class,
                () -> drive("NoSinkWriter", modelled(failure(1, null, null))));
        assertTrue(e.getMessage().contains("declares no backgroundFailureSink()"), e.getMessage());
    }

    @Test
    void aWriterWithoutTheAckMarkerHasNoComponentAndIsRefused() {
        IllegalStateException e = assertThrows(IllegalStateException.class,
                () -> drive("PlainWriter", modelled(failure(1, null, null))));
        assertTrue(e.getMessage().contains("Acknowledgeable"), e.getMessage());
    }

    @Test
    void theStandInStillRefusesWhenTheCaseDoesNotModelTheApplicationManager() {
        UnsupportedOperationException e = assertThrows(UnsupportedOperationException.class,
                () -> new HarnessFlowComponent().notifyAppMgr(new RuntimeException("x")));
        assertTrue(e.getMessage().contains("not modelled"), e.getMessage());

        AppManagerRecord record = new AppManagerRecord();
        new HarnessFlowComponent(record).notifyAppMgr(new IllegalStateException("halt"));
        assertEquals(1, record.reports().size());
        assertEquals("java.lang.IllegalStateException", record.reports().get(0).exception);
        assertEquals("halt", record.reports().get(0).message);
        assertNull(record.reports().get(0).cause);
    }

    /** A jar of the stub classes whose manifest names {@code writer} as the Target. */
    private File writerJar(String writer) throws Exception {
        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        assumeTrue(compiler != null, "No system Java compiler available; skipping stub-writer test");

        Path classesDir = tempDir.resolve("bg-classes");
        if (!Files.isDirectory(classesDir)) {
            Path pkgDir = tempDir.resolve("bg-src/com/example/bgwriter");
            Files.createDirectories(pkgDir);
            Files.createDirectories(classesDir);
            List<String> sources = new ArrayList<>();
            for (Map.Entry<String, String> source : SOURCES.entrySet()) {
                Path file = pkgDir.resolve(source.getKey() + ".java");
                Files.writeString(file, source.getValue());
                sources.add(file.toString());
            }
            List<String> args = new ArrayList<>(List.of("-cp", System.getProperty("java.class.path"),
                    "-d", classesDir.toString()));
            args.addAll(sources);
            int result = compiler.run(null, null, null, args.toArray(new String[0]));
            if (result != 0) {
                throw new IllegalStateException("Compiling the stub writers failed (exit " + result + ")");
            }
        }

        Path jarPath = tempDir.resolve(writer + ".jar");
        if (Files.exists(jarPath)) {
            return jarPath.toFile();
        }
        Manifest manifest = new Manifest();
        manifest.getMainAttributes().put(Attributes.Name.MANIFEST_VERSION, "1.0");
        manifest.getMainAttributes().putValue("Striim-Service-Implementation",
                "com.example.bgwriter." + writer);
        List<String> entries = new ArrayList<>();
        try (var walk = Files.walk(classesDir)) {
            walk.filter(Files::isRegularFile)
                    .forEach(f -> entries.add(classesDir.relativize(f).toString().replace('\\', '/')));
        }
        try (JarOutputStream jarOut = new JarOutputStream(Files.newOutputStream(jarPath), manifest)) {
            for (String entry : entries) {
                jarOut.putNextEntry(new JarEntry(entry));
                Files.copy(classesDir.resolve(entry), jarOut);
                jarOut.closeEntry();
            }
        }
        return jarPath.toFile();
    }

    private static final Map<String, String> SOURCES = Map.of(
            "Sink", """
                    package com.example.bgwriter;

                    public interface Sink {
                        void fail(Throwable failure);

                        default Thread newThread(String name, Runnable body) {
                            Thread thread = new Thread(body, name);
                            thread.setDaemon(true);
                            thread.setUncaughtExceptionHandler(new Handler(this));
                            return thread;
                        }

                        default Runnable guard(Runnable task) {
                            return new Guarded(task, this);
                        }
                    }
                    """,
            "Handler", """
                    package com.example.bgwriter;

                    public final class Handler implements Thread.UncaughtExceptionHandler {
                        private final Sink sink;
                        Handler(Sink sink) { this.sink = sink; }
                        @Override public void uncaughtException(Thread t, Throwable e) { sink.fail(e); }
                    }
                    """,
            "Guarded", """
                    package com.example.bgwriter;

                    public final class Guarded implements Runnable {
                        private final Runnable task;
                        private final Sink sink;
                        Guarded(Runnable task, Sink sink) { this.task = task; this.sink = sink; }
                        @Override public void run() {
                            try {
                                task.run();
                            } catch (Throwable failure) {
                                sink.fail(failure);
                                throw failure;
                            }
                        }
                    }
                    """,
            "Run", """
                    package com.example.bgwriter;

                    import com.webaction.runtime.components.FlowComponent;

                    /** One start's sink: the first failure is reported, once. */
                    public final class Run implements Sink {
                        private final BaseWriter owner;
                        private boolean reported;
                        Run(BaseWriter owner) { this.owner = owner; }
                        @Override public synchronized void fail(Throwable failure) {
                            if (reported) {
                                return;
                            }
                            FlowComponent component = owner.getFlowComponent();
                            if (component == null) {
                                return;
                            }
                            reported = true;
                            component.notifyAppMgr(new RuntimeException(
                                    "a background thread of this component ended: " + failure, failure));
                        }
                    }
                    """,
            "BaseWriter", """
                    package com.example.bgwriter;

                    import java.util.Map;

                    import com.webaction.event.Event;
                    import com.webaction.proc.RetriableWriter;
                    import com.webaction.recovery.ImmutableStemma;
                    import com.webaction.recovery.Path;
                    import com.webaction.recovery.Position;
                    import com.webaction.source.lib.prop.Property;
                    import com.webaction.source.lib.prop.RetryPolicy;
                    import com.webaction.uuid.UUID;

                    public abstract class BaseWriter extends RetriableWriter {
                        private volatile Run run;
                        private volatile Path last;

                        @Override
                        public void init(Map<String, Object> properties, Map<String, Object> formatter,
                                UUID stream, String distributionID) throws Exception {
                            super.init(properties, formatter, stream, distributionID);
                            run = new Run(this);
                        }

                        protected final Sink backgroundFailureSink() {
                            return run;
                        }

                        @Override
                        public void processEvent(int channel, Event event, ImmutableStemma position) {
                            if (position != null) {
                                last = position.toPaths().get(0);
                            }
                        }

                        @Override public void processEvent(int channel, Event event) { }
                        @Override public Position getEndpointCheckpoint() {
                            return last == null ? null : new Position(java.util.List.of(last));
                        }
                        @Override public void cleanup() { }
                        @Override public boolean isDiscarded(Event event) { return false; }
                        @Override public RetryPolicy getRetryPolicy(Property property) { return null; }
                    }
                    """,
            "AckWriter", """
                    package com.example.bgwriter;

                    public class AckWriter extends BaseWriter implements com.webaction.recovery.Acknowledgeable {
                    }
                    """,
            "PlainWriter", """
                    package com.example.bgwriter;

                    public class PlainWriter extends BaseWriter {
                    }
                    """,
            "NoSinkWriter", """
                    package com.example.bgwriter;

                    import com.webaction.event.Event;
                    import com.webaction.proc.RetriableWriter;
                    import com.webaction.recovery.ImmutableStemma;
                    import com.webaction.source.lib.prop.Property;
                    import com.webaction.source.lib.prop.RetryPolicy;

                    public class NoSinkWriter extends RetriableWriter
                            implements com.webaction.recovery.Acknowledgeable {
                        @Override public void processEvent(int channel, Event event, ImmutableStemma position) { }
                        @Override public void processEvent(int channel, Event event) { }
                        @Override public void cleanup() { }
                        @Override public boolean isDiscarded(Event event) { return false; }
                        @Override public RetryPolicy getRetryPolicy(Property property) { return null; }
                    }
                    """);
}

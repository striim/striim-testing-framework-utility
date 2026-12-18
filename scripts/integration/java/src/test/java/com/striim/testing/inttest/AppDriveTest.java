package com.striim.testing.inttest;

import static org.junit.jupiter.api.Assertions.assertEquals;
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
 * {@code app:} drives an Open Processor's App as the platform's {@code OpenProcessor} does:
 * {@code setOpenProcessor}, {@code init}, {@code start}, one batch through {@code setEvent} and
 * {@code run()}, then (with {@code await_log}) holds it until its output carries the text, then
 * {@code close()}.
 *
 * <p>The stub App logs from its own thread a moment after the start, as field's
 * {@code EnableMetrics} schedule does (there 15 s), and names itself from the component it was
 * handed, as {@code MonLog.fullName} does.</p>
 */
class AppDriveTest {

    @TempDir
    Path tempDir;

    private static final String TWO = "["
            + "{\"metadata\":{\"id\":\"e1\"}},{\"metadata\":{\"id\":\"e2\"}}]";

    private AppReport drive(String app, Map<String, Object> properties, String input, AppSpec spec)
            throws Exception {
        return AppCore.drive(appJar(app, null), properties,
                IntegrationProcessor.waEventsOnly(WAEventJsonFactory.readInputEvents(input), "test"),
                null, null, null, null, spec);
    }

    private static AppSpec awaiting(String text, int seconds) {
        AppSpec spec = new AppSpec();
        spec.awaitLog = text;
        spec.awaitSeconds = seconds;
        return spec;
    }

    @Test
    void theAppIsStartedInPlatformOrderFedOneBatchAndHeldForItsLine() throws Exception {
        Path log = tempDir.resolve("calls.log");
        AppReport report = drive("StubApp", Map.of("Log", log.toString(), "DelayMillis", "300"),
                TWO, awaiting("MON inttest.source: in=2", 10));
        assertEquals(2, report.eventsIn);
        assertEquals(2, report.eventsSent);
        assertTrue(report.awaitedMillis > 0, String.valueOf(report.awaitedMillis));
        assertEquals(List.of("setOpenProcessor inttest.source props=false", "init 300", "start", "run 2", "close"),
                Files.readAllLines(log));
    }

    @Test
    void withoutAwaitTheAppIsClosedAfterTheBatch() throws Exception {
        Path log = tempDir.resolve("calls.log");
        AppReport report = drive("StubApp", Map.of("Log", log.toString(), "DelayMillis", "60000"),
                "[]", new AppSpec());
        assertEquals(0, report.eventsIn);
        assertEquals(0, report.awaitedMillis);
        assertEquals(List.of("setOpenProcessor inttest.source props=false", "init 60000", "start", "close"),
                Files.readAllLines(log), "no batch for an empty input");
    }

    @Test
    void aLineThatNeverComesFailsTheDriveAndStillCloses() throws Exception {
        Path log = tempDir.resolve("calls.log");
        IllegalStateException e = assertThrows(IllegalStateException.class,
                () -> drive("StubApp", Map.of("Log", log.toString(), "DelayMillis", "60000"),
                        TWO, awaiting("MON never", 1)));
        assertTrue(e.getMessage().contains("did not log 'MON never' within 1 s"), e.getMessage());
        List<String> calls = Files.readAllLines(log);
        assertEquals("close", calls.get(calls.size() - 1));
    }

    @Test
    void aJarThatIsNotAnOpenProcessorIsRefused() throws Exception {
        File jar = appJar("StubApp", "com.webaction.proc.SourceProcess");
        IllegalStateException e = assertThrows(IllegalStateException.class,
                () -> AppCore.drive(jar, Map.of(), List.of(), null, null, null, null, new AppSpec()));
        assertTrue(e.getMessage().contains("is not an Open Processor"), e.getMessage());

        IllegalStateException notApp = assertThrows(IllegalStateException.class,
                () -> drive("NotAnApp", Map.of(), "[]", new AppSpec()));
        assertTrue(notApp.getMessage().contains("does not extend"), notApp.getMessage());
    }

    @Test
    void theWatchPassesOutputOnAndFindsText() throws Exception {
        AppCore.Watch watch = AppCore.Watch.install();
        try {
            System.out.println("MON x: a=1");
            assertTrue(watch.await("MON x:", 1000));
            assertTrue(!watch.await("absent", 50));
        } finally {
            watch.uninstall();
        }
    }

    /** A jar of the stub Apps whose manifest names {@code app} (and {@code iface}, if given). */
    private File appJar(String app, String iface) throws Exception {
        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        assumeTrue(compiler != null, "No system Java compiler available; skipping stub-App test");

        Path classesDir = tempDir.resolve("app-classes");
        if (!Files.isDirectory(classesDir)) {
            Path pkgDir = tempDir.resolve("app-src/com/example/opapp");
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
                throw new IllegalStateException("Compiling the stub Apps failed (exit " + result + ")");
            }
        }

        Path jarPath = tempDir.resolve(app + (iface == null ? "" : "-iface") + ".jar");
        if (Files.exists(jarPath)) {
            return jarPath.toFile();
        }
        Manifest manifest = new Manifest();
        manifest.getMainAttributes().put(Attributes.Name.MANIFEST_VERSION, "1.0");
        manifest.getMainAttributes().putValue("Striim-Service-Implementation", "com.example.opapp." + app);
        if (iface != null) {
            manifest.getMainAttributes().putValue("Striim-Service-Interface", iface);
        }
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
            "NotAnApp", """
                    package com.example.opapp;

                    public class NotAnApp {
                    }
                    """,
            "StubApp", """
                    package com.example.opapp;

                    import java.nio.file.Files;
                    import java.nio.file.Paths;
                    import java.nio.file.StandardOpenOption;
                    import java.util.ArrayList;
                    import java.util.List;

                    import com.webaction.runtime.components.openprocessor.OpenProcessor;
                    import com.webaction.runtime.components.openprocessor.StriimOpenProcessor;
                    import com.webaction.runtime.containers.TaskEvent;
                    import com.webaction.runtime.containers.WAEvent;

                    public class StubApp extends StriimOpenProcessor {
                        private OpenProcessor component;
                        private volatile int in;
                        private Thread metrics;

                        private void call(String line) {
                            Object log = getProperties() == null ? null : getProperties().get("Log");
                            String to = log != null ? (String) log : System.getProperty("stub.log");
                            try {
                                Files.writeString(Paths.get(to), line + "\\n",
                                        StandardOpenOption.CREATE, StandardOpenOption.APPEND);
                            } catch (Exception e) {
                                throw new IllegalStateException(e);
                            }
                        }

                        @Override
                        public void setOpenProcessor(OpenProcessor op) {
                            super.setOpenProcessor(op);
                            component = op;
                            // The platform calls this before init: no properties yet.
                            pending = "setOpenProcessor " + op.getMetaFullName() + " props=" + (getProperties() != null);
                        }

                        private String pending;

                        @Override
                        public void start() {
                            call(pending);
                            long delay = Long.parseLong((String) getProperties().get("DelayMillis"));
                            call("init " + delay);
                            call("start");
                            String name = component.getMetaFullName();
                            metrics = new Thread(() -> {
                                try {
                                    Thread.sleep(delay);
                                    System.out.println("MON " + name + ": in=" + in);
                                } catch (InterruptedException stop) {
                                    // closed
                                }
                            }, "stub-metrics");
                            metrics.setDaemon(true);
                            metrics.start();
                        }

                        @Override
                        public void run() {
                            List<WAEvent> out = new ArrayList<>();
                            for (WAEvent e : getAdded()) {
                                in++;
                                out.add(new WAEvent(e.data, null));
                            }
                            call("run " + in);
                            try {
                                send(TaskEvent.createStreamEvent(out));
                            } catch (Exception e) {
                                throw new IllegalStateException(e);
                            }
                        }

                        @Override
                        public void close() {
                            metrics.interrupt();
                            call("close");
                        }
                    }
                    """);
}

package com.striim.testing.inttest;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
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
 * {@code target.failed_stop_after:} (R17 path B): a STOP that failed elsewhere leaves the flow's
 * stop flag set and the writer running; RESUME moves the flow's start count, and the source
 * replays from the writer's durable position into the SAME instance.
 *
 * <p>The stub writer applies in batches of two (a pending event is lost by a close, as
 * {@code close()} does not flush) and, in mode {@code pathb}, restarts in place as field's
 * {@code AbstractWriterApp} does: on a replay (below the highest received, or equal to it after the
 * start count moved), with the stop flag seen since its start and the start count moved, it drops
 * what it holds, re-inits, filters at its durable position and clears the flag. Mode {@code naive}
 * does none of that: the negative control, showing the harness does not restart the writer.</p>
 */
class FailedStopResumeTest {

    @TempDir
    Path tempDir;

    private static final String FIVE = "["
            + "{\"metadata\":{\"id\":\"e1\"}},{\"metadata\":{\"id\":\"e2\"}},"
            + "{\"metadata\":{\"id\":\"e3\"}},{\"metadata\":{\"id\":\"e4\"}},"
            + "{\"metadata\":{\"id\":\"e5\"}}]";

    private TargetReport drive(String writer, String mode, Path log, TargetSpec spec) throws Exception {
        return IntegrationProcessor.driveTarget(writerJar(writer), Map.of("Mode", mode, "Log", log.toString()),
                WAEventJsonFactory.readEvents(FIVE), null, null, spec);
    }

    private static TargetSpec failedStopAfter(Integer... points) {
        TargetSpec spec = new TargetSpec();
        spec.failedStopAfter = List.of(points);
        return spec;
    }

    @Test
    void aWriterThatSeesTheReplayRestartsInPlaceAndAppliesEachEventOnce() throws Exception {
        Path log = tempDir.resolve("pathb.log");
        TargetReport report = drive("PathBWriter", "pathb", log, failedStopAfter(3));

        // e1,e2 applied as a batch; e3 pending at the failed STOP; durable 2, so the replay
        // starts AT 2. The writer restarts in place on e2 (below the highest received, 3), drops
        // the pending e3, filters e2 and applies e3..e5 once.
        assertEquals(List.of("e1@1", "e2@2", "restart@2", "e3@3", "e4@4", "e5@5"),
                Files.readAllLines(log));
        assertEquals(1, report.failedStops);
        assertEquals(1, report.restartsInPlace, "the writer cleared the flag the failed STOP left");
        assertFalse(report.stopFlagSetAtEnd);
        assertEquals(0, report.restarts, "a failed STOP is not a restart: the instance is kept");
        assertEquals(7, report.eventsAccepted);
        assertEquals(2, report.eventsReplayed, "e2 and e3 were sent again");
        assertEquals(0, report.eventsDropped);
        assertEquals("5", report.durablePosition);
    }

    @Test
    void aWriterThatClosesAndReInitsItselfIsReopened() throws Exception {
        // Mode pathb-close restarts in place as field's AbstractWriterApp does: close(), then
        // init(). RetriableWriter.init reopens the writer as the platform's does, so the events
        // after the restart are applied; left closed, the writer would drop e3..e5.
        Path log = tempDir.resolve("pathb-close.log");
        TargetReport report = drive("PathBWriter", "pathb-close", log, failedStopAfter(3));
        assertEquals(List.of("e1@1", "e2@2", "restart@2", "e3@3", "e4@4", "e5@5"),
                Files.readAllLines(log));
        assertEquals(1, report.restartsInPlace);
        assertEquals("5", report.durablePosition);
    }

    @Test
    void initInTheRetryLoopLeavesTheWriterClosed() throws Exception {
        Path log = tempDir.resolve("retry.log");
        TargetReport report = drive("PathBWriter", "pathb-close-retry", log, failedStopAfter(3));
        assertEquals(List.of("e1@1", "e2@2", "restart@2"), Files.readAllLines(log),
                "a reconnect's init (inRetryLoop) does not reopen a closed writer");
        assertEquals(1, report.restartsInPlace);
    }

    @Test
    void theHarnessDoesNotRestartAWriterThatIgnoresTheReplay() throws Exception {
        Path log = tempDir.resolve("naive.log");
        TargetReport report = drive("PathBWriter", "naive", log, failedStopAfter(3));

        // Same instance, same pending e3: the replayed e2 and e3 are applied beside it.
        List<String> applied = Files.readAllLines(log);
        assertEquals(List.of("e1@1", "e2@2", "e3@3", "e2@2", "e3@3", "e4@4", "e5@5"), applied);
        assertEquals(1, report.failedStops);
        assertEquals(0, report.restartsInPlace);
        assertTrue(report.stopFlagSetAtEnd, "nothing cleared the flag the failed STOP left");
        assertEquals(0, report.restarts);
    }

    @Test
    void eachPointFiresOnceAndARealRestartGetsAFreshFlag() throws Exception {
        Path log = tempDir.resolve("two.log");
        TargetSpec spec = failedStopAfter(3);
        spec.restartAfter = List.of(4);
        TargetReport report = drive("PathBWriter", "pathb", log, spec);
        assertEquals(1, report.failedStops, "the replay passes ordinal 3 again without firing it");
        assertEquals(1, report.restartsInPlace);
        assertEquals(1, report.restarts);
        assertFalse(report.stopFlagSetAtEnd);
        List<String> applied = new ArrayList<>(Files.readAllLines(log));
        applied.removeIf(line -> line.startsWith("restart@"));
        assertEquals(List.of("e1@1", "e2@2", "e3@3", "e4@4", "e5@5"), applied);
    }

    @Test
    void anOrdinalOutsideTheInputIsRefused() {
        IllegalArgumentException e = assertThrows(IllegalArgumentException.class,
                () -> drive("PathBWriter", "pathb", tempDir.resolve("x.log"), failedStopAfter(6)));
        assertTrue(e.getMessage().contains("between 1 and that count"), e.getMessage());
    }

    @Test
    void theSameOrdinalAsARestartIsRefused() {
        TargetSpec spec = failedStopAfter(2);
        spec.restartAfter = List.of(2);
        IllegalArgumentException e = assertThrows(IllegalArgumentException.class,
                () -> drive("PathBWriter", "pathb", tempDir.resolve("x.log"), spec));
        assertTrue(e.getMessage().contains("cannot happen at one point"), e.getMessage());
    }

    @Test
    void theNoRecoveryPathIsRefused() {
        TargetSpec spec = failedStopAfter(2);
        spec.positions = Boolean.FALSE;
        IllegalArgumentException e = assertThrows(IllegalArgumentException.class,
                () -> drive("PathBWriter", "pathb", tempDir.resolve("x.log"), spec));
        assertTrue(e.getMessage().contains("positions: true"), e.getMessage());
    }

    @Test
    void aWriterWithoutTheAckMarkerHasNoFlagAndIsRefused() {
        IllegalStateException e = assertThrows(IllegalStateException.class,
                () -> drive("PlainPathBWriter", "pathb", tempDir.resolve("x.log"), failedStopAfter(2)));
        assertTrue(e.getMessage().contains("Acknowledgeable"), e.getMessage());
    }

    @Test
    void theComponentReadsAndClearsTheFlowsFlagAsThePlatformDoes() {
        HarnessFlowComponent component = new HarnessFlowComponent();
        Long before = component.getTopLevelFlow().getNodeManager().epochNumber;
        component.failStop();
        assertTrue(component.getFlow().isStopping(), "the flow's flag, as Flow.stop leaves it");
        assertTrue(component.isStopping(), "the component reads the flow's flag");
        component.resume();
        assertTrue(component.getTopLevelFlow().getNodeManager().epochNumber > before,
                "RESUME moves the start count");
        assertTrue(component.isStopping(), "RESUME does not clear the flag");
        component.setIsStopping(false);
        assertFalse(component.getFlow().isStopping(), "a component's clear clears the flow's flag");
        assertEquals(1, component.stopFlagClears());
        component.setIsStopping(false);
        assertEquals(1, component.stopFlagClears(), "only a clear of a set flag counts");
    }

    /** A jar of the stub writers whose manifest names {@code writer} as the Target. */
    private File writerJar(String writer) throws Exception {
        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        assumeTrue(compiler != null, "No system Java compiler available; skipping stub-writer test");

        Path classesDir = tempDir.resolve("pb-classes");
        if (!Files.isDirectory(classesDir)) {
            Path pkgDir = tempDir.resolve("pb-src/com/example/pathb");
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
                "com.example.pathb." + writer);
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
            "PlainPathBWriter", """
                    package com.example.pathb;

                    public class PlainPathBWriter extends BaseWriter {
                    }
                    """,
            "PathBWriter", """
                    package com.example.pathb;

                    public class PathBWriter extends BaseWriter implements com.webaction.recovery.Acknowledgeable {
                    }
                    """,
            "BaseWriter", """
                    package com.example.pathb;

                    import java.nio.file.Files;
                    import java.nio.file.Paths;
                    import java.nio.file.StandardOpenOption;
                    import java.util.ArrayList;
                    import java.util.List;
                    import java.util.Map;

                    import com.striim.testing.inttest.OrdinalPosition;
                    import com.webaction.event.Event;
                    import com.webaction.proc.RetriableWriter;
                    import com.webaction.proc.events.WAEvent;
                    import com.webaction.recovery.ImmutableStemma;
                    import com.webaction.recovery.Path;
                    import com.webaction.recovery.Position;
                    import com.webaction.runtime.components.FlowComponent;
                    import com.webaction.source.lib.prop.Property;
                    import com.webaction.source.lib.prop.RetryPolicy;
                    import com.webaction.uuid.UUID;

                    /** Batches of two; in mode pathb, field's restart in place in miniature. */
                    public abstract class BaseWriter extends RetriableWriter {
                        private Map<String, Object> props;
                        private String mode;
                        private String log;
                        private final List<String> pending = new ArrayList<>();
                        private Path pendingPath;
                        // Static: a real restart builds a new instance, and the durable position outlives it.
                        private static Path durable;
                        private long received;
                        private Long receivedEpoch;
                        private Long startEpoch;
                        private boolean stoppingAtStart;
                        private boolean stopSeen;
                        private long filter = -1;

                        @Override
                        public void init(Map<String, Object> properties, Map<String, Object> formatter,
                                UUID stream, String distributionID) throws Exception {
                            super.init(properties, formatter, stream, distributionID);
                            props = properties;
                            mode = (String) properties.get("Mode");
                            log = (String) properties.get("Log");
                            pending.clear();
                            pendingPath = null;
                            received = 0;
                            receivedEpoch = null;
                            startEpoch = epoch();
                            stoppingAtStart = stopping();
                            stopSeen = false;
                        }

                        private Long epoch() {
                            FlowComponent c = getFlowComponent();
                            return c == null || c.getTopLevelFlow() == null ? null
                                    : c.getTopLevelFlow().getNodeManager().epochNumber;
                        }

                        private boolean stopping() {
                            return getFlowComponent() != null && getFlowComponent().isStopping();
                        }

                        @Override
                        public void receive(int channel, Event event, ImmutableStemma position) throws Exception {
                            long at = ((OrdinalPosition) position.getLowSourcePosition()).ordinal();
                            Long now = epoch();
                            if (mode.startsWith("pathb")) {
                                boolean replay = at < received
                                        || (at == received && receivedEpoch != null && !receivedEpoch.equals(now));
                                if (stopping()) {
                                    stopSeen = true;
                                }
                                if (replay && stopSeen && !stoppingAtStart && now != null && !now.equals(startEpoch)) {
                                    append("restart@" + at);
                                    if (mode.startsWith("pathb-close")) {
                                        close();
                                        inRetryLoop = mode.endsWith("-retry");
                                    }
                                    init(props, Map.of(), null, null);
                                    filter = durable == null ? -1
                                            : ((OrdinalPosition) durable.getLowSourcePosition()).ordinal();
                                    getFlowComponent().setIsStopping(false);
                                }
                                if (at > received) {
                                    received = at;
                                    receivedEpoch = now;
                                }
                                if (at <= filter) {
                                    return;
                                }
                            }
                            super.receive(channel, event, position);
                        }

                        @Override
                        public void processEvent(int channel, Event event, ImmutableStemma position) throws Exception {
                            if (isClosed) {
                                return;   // as AbstractWriterApp: a closed writer applies nothing
                            }
                            long at = ((OrdinalPosition) position.getLowSourcePosition()).ordinal();
                            pending.add(((WAEvent) event).metadata.get("id") + "@" + at);
                            pendingPath = position.toPaths().get(0);
                            if (pending.size() >= 2) {
                                apply();
                            }
                        }

                        private void apply() throws Exception {
                            if (pending.isEmpty()) {
                                return;
                            }
                            for (String line : pending) {
                                append(line);
                            }
                            int n = pending.size();
                            pending.clear();
                            durable = pendingPath;
                            if (receiptCallback != null) {
                                receiptCallback.ack(n);
                            }
                        }

                        private void append(String line) throws Exception {
                            Files.writeString(Paths.get(log), line + "\\n",
                                    StandardOpenOption.CREATE, StandardOpenOption.APPEND);
                        }

                        @Override public void flush() throws Exception { if (!isClosed) { apply(); } }
                        @Override public void processEvent(int channel, Event event) { }
                        @Override public Position getEndpointCheckpoint() {
                            return durable == null ? null : new Position(List.of(durable));
                        }
                        @Override public void cleanup() { }
                        @Override public boolean isDiscarded(Event event) { return false; }
                        @Override public RetryPolicy getRetryPolicy(Property property) { return null; }
                    }
                    """);
}

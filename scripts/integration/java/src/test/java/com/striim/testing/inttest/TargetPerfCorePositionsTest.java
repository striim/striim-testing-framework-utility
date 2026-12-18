package com.striim.testing.inttest;

import static org.junit.jupiter.api.Assertions.assertEquals;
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

import com.webaction.proc.events.WAEvent;

/**
 * {@link TargetPerfCore} with and without {@code target.positions}: by default each event carries
 * a position and the writer is told RECOVERY is on; with {@code positions: false} each event
 * arrives with a null position and RECOVERY is off, as {@code IntegrationProcessor}'s no-recovery
 * path does. The ack count, the window's write evidence, still accumulates in both.
 *
 * <p>The stub writer logs {@code recovery=<flag>} at init and {@code pos} or {@code null} per
 * event, and acks what it holds at each flush: against the positions it got, or count-only.</p>
 */
class TargetPerfCorePositionsTest {

    @TempDir
    Path tempDir;

    private List<String> drive(boolean positions, Path log) throws Exception {
        List<WAEvent> templates = List.of(new WAEvent(), new WAEvent(), new WAEvent());
        TargetPerfCore core = TargetPerfCore.build(stubWriterJar(), Map.of("Log", log.toString()),
                null, null, null, positions, new ArrayList<>(templates));
        try {
            for (WAEvent event : templates) {
                core.processEvent(event);
            }
            assertEquals(0, core.acknowledgedEvents(), "nothing is acked before the flush");
            core.endOfWindow();
            assertEquals(3, core.acknowledgedEvents());
        } finally {
            core.close();
        }
        return Files.readAllLines(log);
    }

    @Test
    void byDefaultEveryEventCarriesAPositionAndRecoveryIsOn() throws Exception {
        assertEquals(List.of("recovery=true", "pos", "pos", "pos"),
                drive(true, tempDir.resolve("on.log")));
    }

    @Test
    void positionsFalseDeliversNullPositionsWithRecoveryOffAndStillCountsAcks() throws Exception {
        assertEquals(List.of("recovery=false", "null", "null", "null"),
                drive(false, tempDir.resolve("off.log")));
    }

    private File stubWriterJar() throws Exception {
        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        assumeTrue(compiler != null, "No system Java compiler available; skipping stub-writer test");

        Path jarPath = tempDir.resolve("perfposwriter.jar");
        if (Files.exists(jarPath)) {
            return jarPath.toFile();
        }
        Path srcDir = tempDir.resolve("writer-src");
        Path classesDir = tempDir.resolve("writer-classes");
        Path pkgDir = srcDir.resolve("com/example/perfposwriter");
        Files.createDirectories(pkgDir);
        Files.createDirectories(classesDir);

        Path writerFile = pkgDir.resolve("PerfPosWriter.java");
        Files.writeString(writerFile, """
                package com.example.perfposwriter;

                import java.nio.file.Files;
                import java.nio.file.Paths;
                import java.nio.file.StandardOpenOption;
                import java.util.ArrayList;
                import java.util.List;
                import java.util.Map;

                import com.webaction.event.Event;
                import com.webaction.proc.RetriableWriter;
                import com.webaction.recovery.Acknowledgeable;
                import com.webaction.recovery.ImmutableStemma;
                import com.webaction.recovery.Stemma;
                import com.webaction.source.lib.prop.Property;
                import com.webaction.source.lib.prop.RetryPolicy;
                import com.webaction.uuid.UUID;

                public class PerfPosWriter extends RetriableWriter implements Acknowledgeable {
                    private String log;
                    private int held;
                    private final List<Stemma> positions = new ArrayList<>();

                    @Override
                    public void init(Map<String, Object> properties, Map<String, Object> formatter,
                            UUID stream, String distributionID) throws Exception {
                        super.init(properties, formatter, stream, distributionID);
                        log = (String) properties.get("Log");
                        write("recovery=" + isRecoveryEnabled);
                    }

                    private void write(String line) throws Exception {
                        Files.writeString(Paths.get(log), line + "\\n",
                                StandardOpenOption.CREATE, StandardOpenOption.APPEND);
                    }

                    @Override
                    public void processEvent(int channel, Event event, ImmutableStemma position)
                            throws Exception {
                        write(position == null ? "null" : "pos");
                        held++;
                        if (position != null) {
                            positions.add(position);
                        }
                    }

                    @Override
                    public void processEvent(int channel, Event event) {
                    }

                    @Override
                    public void flush() {
                        if (positions.isEmpty()) {
                            receiptCallback.ack(held);
                        } else {
                            receiptCallback.ack(held, new ArrayList<>(positions));
                        }
                        held = 0;
                        positions.clear();
                    }

                    @Override public void cleanup() { }
                    @Override public boolean isDiscarded(Event event) { return false; }
                    @Override public RetryPolicy getRetryPolicy(Property property) { return null; }
                }
                """);

        int result = compiler.run(null, null, null,
                "-cp", System.getProperty("java.class.path"),
                "-d", classesDir.toString(), writerFile.toString());
        if (result != 0) {
            throw new IllegalStateException("Compiling the stub writer failed (exit " + result + ")");
        }

        Manifest manifest = new Manifest();
        manifest.getMainAttributes().put(Attributes.Name.MANIFEST_VERSION, "1.0");
        manifest.getMainAttributes().putValue("Striim-Service-Implementation",
                "com.example.perfposwriter.PerfPosWriter");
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
}

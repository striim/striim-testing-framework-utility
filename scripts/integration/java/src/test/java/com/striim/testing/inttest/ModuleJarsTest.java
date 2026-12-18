package com.striim.testing.inttest;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.junit.jupiter.api.Assumptions.assumeTrue;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

/**
 * {@link ModuleJars#findModuleDir}: only under the project root when one is set, else the walk. And
 * the jar's release: read from the install, never a fixed series.
 */
class ModuleJarsTest {

    private static final String RELATIVE = "java/OpenProcessors/NoSuchModuleForModuleJarsTest";

    /**
     * A dir the walk finds from any framework checkout: surefire runs in this module, and walking up
     * reaches the checkout root, whose {@code scripts/integration/java} is this module.
     */
    private static final String WALKABLE = "scripts/integration/java";

    private static Path module(Path root, String relative) throws Exception {
        Path module = Files.createDirectories(root.resolve(relative));
        Files.writeString(module.resolve("pom.xml"), "<project/>");
        return module;
    }

    @Test
    void aModuleUnderTheProjectRootIsFound(@TempDir Path root) throws Exception {
        Path module = module(root, RELATIVE);

        assertEquals(module, ModuleJars.findModuleDir(RELATIVE, root.toString()));
    }

    @Test
    void theProjectRootWinsOverTheWalk(@TempDir Path root) throws Exception {
        assumeTrue(ModuleJars.findModuleDir(WALKABLE, null) != null, "the walk must find " + WALKABLE);
        Path module = module(root, WALKABLE);

        assertEquals(module, ModuleJars.findModuleDir(WALKABLE, root.toString()));
    }

    @Test
    void aSetRootLackingTheModuleIsNotAMatchEvenWhereTheWalkWouldBe(@TempDir Path root) throws Exception {
        assumeTrue(ModuleJars.findModuleDir(WALKABLE, null) != null, "the walk must find " + WALKABLE);
        Files.createDirectories(root.resolve(WALKABLE).resolve("pom.xml"));   // a DIRECTORY, not a pom

        assertNull(ModuleJars.findModuleDir(WALKABLE, root.toString()));
    }

    @Test
    void noProjectRootMeansTheWalkAlone() {
        assertNull(ModuleJars.findModuleDir(RELATIVE, null));
        assertNull(ModuleJars.findModuleDir(RELATIVE, "  "));
    }

    @Test
    void aProjectRootThatDoesNotExistIsRefused(@TempDir Path root) {
        String missing = root.resolve("no-such-dir").toString();

        IllegalStateException e = assertThrows(IllegalStateException.class,
                () -> ModuleJars.findModuleDir(RELATIVE, missing));
        assertTrue(e.getMessage().contains("does not exist"), e.getMessage());
    }

    @Test
    void aRelativeProjectRootIsRefused() {
        IllegalStateException e = assertThrows(IllegalStateException.class,
                () -> ModuleJars.findModuleDir(RELATIVE, "."));
        assertTrue(e.getMessage().contains("not an absolute path"), e.getMessage());
    }

    @Test
    void aLeadingTildeSlashIsTheUserHome() {
        IllegalStateException e = assertThrows(IllegalStateException.class,
                () -> ModuleJars.findModuleDir(RELATIVE, "~/no-such-dir-for-ModuleJarsTest"));
        String expanded = Path.of(System.getProperty("user.home"), "no-such-dir-for-ModuleJarsTest").toString();
        assertTrue(e.getMessage().contains("does not exist: " + expanded), e.getMessage());
        assertFalse(e.getMessage().contains("/~/"), e.getMessage());
    }

    @Test
    void anotherUsersTildeIsRefusedAsRelative() {
        IllegalStateException e = assertThrows(IllegalStateException.class,
                () -> ModuleJars.findModuleDir(RELATIVE, "~test-user/x"));
        assertTrue(e.getMessage().contains("not an absolute path"), e.getMessage());
    }

    private static Path install(Path root, String... libJars) throws Exception {
        Path lib = Files.createDirectories(root.resolve("lib"));
        for (String jar : libJars) {
            Files.writeString(lib.resolve(jar), "");
        }
        return root;
    }

    private static Path target(Path module, String... jars) throws Exception {
        Path target = Files.createDirectories(module.resolve("target"));
        for (String jar : jars) {
            Files.writeString(target.resolve(jar), "");
        }
        return module;
    }

    @Test
    void theReleaseIsReadFromThePlatformJar(@TempDir Path root) throws Exception {
        Path home = install(root, "Platform-5.2.0.6A.jar", "Platform-5.2.0.6A-sources.jar", "Common-5.2.0.6A.jar");

        assertEquals(new ModuleJars.Release("5.2.0.6A", "5.2", "11"), ModuleJars.releaseOf(home));
    }

    @Test
    void aFiveFourInstallKeepsSeriesFiveFourAndJava17(@TempDir Path root) throws Exception {
        assertEquals(new ModuleJars.Release("5.4.0.6G", "5.4", "17"),
                ModuleJars.releaseOf(install(root, "Platform-5.4.0.6G.jar")));
    }

    @Test
    void anInstallWithoutAPlatformJarIsRefusedNamingItsLib(@TempDir Path root) throws Exception {
        IllegalStateException e = assertThrows(IllegalStateException.class,
                () -> ModuleJars.releaseOf(install(root, "Common-5.2.0.6A.jar")));
        assertTrue(e.getMessage().contains("no Platform-*.jar under " + root.resolve("lib")), e.getMessage());
    }

    @Test
    void anInstallWithTwoPlatformJarsIsRefused(@TempDir Path root) throws Exception {
        IllegalStateException e = assertThrows(IllegalStateException.class,
                () -> ModuleJars.releaseOf(install(root, "Platform-5.2.0.6A.jar", "Platform-5.4.0.6G.jar")));
        assertTrue(e.getMessage().contains("ambiguous install"), e.getMessage());
    }

    @Test
    void aSeriesOtherThanTheInstallsIsRefused() {
        ModuleJars.Release fiveTwo = new ModuleJars.Release("5.2.0.6A", "5.2", "11");

        IllegalStateException e = assertThrows(IllegalStateException.class,
                () -> ModuleJars.requireSeries(fiveTwo, "5.4"));
        assertTrue(e.getMessage().contains("*-5.4.jar but STRIIM_HOME is 5.2.0.6A"), e.getMessage());
        ModuleJars.requireSeries(fiveTwo, "5.2");
    }

    @Test
    void anotherSeriesJarIsNeverTheMatch(@TempDir Path root) throws Exception {
        Path module = target(root, "ReferenceOpV1-5.4.jar", "ReferenceOpV1-5.4-sources.jar");

        assertNull(ModuleJars.globSeriesJar(module, "5.2"));
        assertTrue(ModuleJars.hasOtherSeriesJar(module, "5.2"));
        assertEquals(module.resolve("target/ReferenceOpV1-5.4.jar"), ModuleJars.globSeriesJar(module, "5.4"));
        assertFalse(ModuleJars.hasOtherSeriesJar(module, "5.4"));
    }

    @Test
    void onlyModuleJarsCountAsAnotherSeries(@TempDir Path root) throws Exception {
        Path module = target(root, "ReferenceOpV1-5.2.jar", "ReferenceOpV1-5.4-javadoc.jar",
                "ReferenceOpV1-5.4.0.6G.jar", "original-ReferenceOpV1-5.4.jar");

        assertFalse(ModuleJars.hasOtherSeriesJar(module, "5.2"));
        assertEquals(module.resolve("target/ReferenceOpV1-5.2.jar"), ModuleJars.globSeriesJar(module, "5.2"));
    }

    @Test
    void mavenIsGivenTheInstallsRelease() {
        assertEquals(List.of("-DSTRIIM_VERSION=5.2.0.6A", "-DSTRIIM_SERIES=5.2", "-DJAVA_RELEASE=11"),
                ModuleJars.releaseArgs(new ModuleJars.Release("5.2.0.6A", "5.2", "11")));
        assertEquals(List.of(), ModuleJars.releaseArgs(new ModuleJars.Release(null, "5.4", null)));
        assertEquals(List.of(), ModuleJars.releaseArgs(null));
    }
}

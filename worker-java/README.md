# worker-java (Optional Nds4j 3D Renderer & Independent NSBMD Oracle)

`PdsmsWorker.java` provides a headless, pure-JVM JSON CLI bridge to **Nds4j** (`https://github.com/turtleisaac/Nds4j`, GPL-3.0) for:
- Independent NSBMD byte-exact round-trip & vertex-count oracle (`inspect`, `verify`)
- Textured software 3D chunk rendering (`render`, off-screen PNG, no display/OpenGL required)
- Self-contained glTF 2.0 export (`gltf`)

## Pinned Nds4j Commit

- Repository: `https://github.com/turtleisaac/Nds4j`
- Pinned commit validated in Phase 0: `d6d1148966367250158101ab40eb8f90fc427a1e`
- License: **GPL-3.0** (kept strictly out-of-process; not vendored into this repository).

## Local Build (JDK 17+, zero Maven network required)

```bash
git clone https://github.com/turtleisaac/Nds4j.git /path/to/Nds4j
git -C /path/to/Nds4j checkout d6d1148966367250158101ab40eb8f90fc427a1e

mkdir -p worker-java/build/nds4j worker-java/build/worker
find /path/to/Nds4j/src/main/java -name "*.java" > /tmp/nds4j_srcs.txt
javac --release 17 -d worker-java/build/nds4j @/tmp/nds4j_srcs.txt
javac --release 17 -cp worker-java/build/nds4j -d worker-java/build/worker worker-java/src/PdsmsWorker.java
```

Then set environment variables (or `projects.json`):
```bash
export PDSMS_NDS4J_CLASSES=/path/to/worker-java/build/nds4j
export PDSMS_JAVA_WORKER_CLASSES=/path/to/worker-java/build/worker
```

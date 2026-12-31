import io.github.turtleisaac.nds4j.g3d.*;
import java.awt.Graphics2D;
import java.awt.geom.AffineTransform;
import java.awt.image.BufferedImage;
import java.io.*;
import java.nio.file.*;
import java.util.*;
import javax.imageio.ImageIO;

/**
 * Headless CLI / JSON worker bridging PDSMS-MCP to pinned Nds4j (GPL-3.0, out-of-process).
 *
 * Commands (strictly typed CLI args, never shell-evaluated):
 *   health
 *   inspect <nsbmd_path> [nsbtx_path]
 *   render  <nsbmd_path> <nsbtx_path> <out_png> <width> <height> <yaw_deg> <pitch_deg> [flip_z]
 *   gltf    <nsbmd_path> <nsbtx_path> <out_gltf>
 *   verify  <orig_nsbmd_path> <edited_nsbmd_path> <expected_edited_shape_idx>
 */
public final class PdsmsWorker {
    private static String jsonEscape(String s) {
        if (s == null) return "null";
        StringBuilder sb = new StringBuilder("\"");
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c == '\\') sb.append("\\\\");
            else if (c == '"') sb.append("\\\"");
            else if (c == '\n') sb.append("\\n");
            else if (c == '\r') sb.append("\\r");
            else sb.append(c);
        }
        sb.append("\"");
        return sb.toString();
    }

    private static BufferedImage flipVertical(BufferedImage src) {
        BufferedImage dst = new BufferedImage(src.getWidth(), src.getHeight(), BufferedImage.TYPE_INT_ARGB);
        Graphics2D g = dst.createGraphics();
        AffineTransform at = AffineTransform.getScaleInstance(1, -1);
        at.translate(0, -src.getHeight());
        g.drawImage(src, at, null);
        g.dispose();
        return dst;
    }

    public static void main(String[] args) throws Exception {
        System.setProperty("java.awt.headless", "true");
        if (args.length < 1) {
            System.out.println("{\"ok\":false,\"error\":\"missing command\"}");
            System.exit(2);
        }
        String cmd = args[0];
        try {
            switch (cmd) {
                case "health": {
                    System.out.println(
                        "{\"ok\":true,\"worker\":\"pdsms-nds4j\",\"java_version\":"
                            + jsonEscape(System.getProperty("java.version"))
                            + ",\"capabilities\":{\"render_3d\":true,\"gltf_export\":true,\"nsbmd_oracle\":true}}"
                    );
                    break;
                }
                case "inspect": {
                    byte[] bmd = Files.readAllBytes(Path.of(args[1]));
                    ModelSet ms = new ModelSet(bmd);
                    boolean noopExact = Arrays.equals(bmd, ms.save());
                    Model m = ms.getModels().get(0);
                    TextureSet ts = (args.length >= 3 && !args[2].isEmpty())
                        ? new TextureSet(Files.readAllBytes(Path.of(args[2])))
                        : ms.getEmbeddedTextures();
                    StringBuilder sb = new StringBuilder();
                    sb.append("{\"ok\":true");
                    sb.append(",\"model_name\":").append(jsonEscape(m.getName()));
                    sb.append(",\"noop_byte_exact\":").append(noopExact);
                    sb.append(",\"nodes\":").append(m.getNodeCount());
                    sb.append(",\"materials\":").append(m.getMaterials().size());
                    sb.append(",\"meshes\":").append(m.getMeshes().size());
                    sb.append(",\"vertex_count\":").append(m.getVertexCount());
                    sb.append(",\"expected_vertex_count\":").append(m.getExpectedVertexCount());
                    sb.append(",\"pos_scale\":").append(m.getPositionScale());
                    sb.append(",\"textures_resolved\":").append(ts != null ? ts.getTextures().size() : 0);
                    sb.append("}");
                    System.out.println(sb.toString());
                    break;
                }
                case "render": {
                    byte[] bmd = Files.readAllBytes(Path.of(args[1]));
                    TextureSet ts = !args[2].isEmpty()
                        ? new TextureSet(Files.readAllBytes(Path.of(args[2])))
                        : null;
                    Path outPng = Path.of(args[3]);
                    int w = Integer.parseInt(args[4]);
                    int h = Integer.parseInt(args[5]);
                    double yaw = Double.parseDouble(args[6]);
                    double pitch = Double.parseDouble(args[7]);
                    boolean flipNorthUp = args.length >= 9 && Boolean.parseBoolean(args[8]);

                    ModelSet ms = new ModelSet(bmd);
                    Model m = ms.getModels().get(0);
                    BufferedImage img = SoftwareRenderer.render(m, ts, w, h, yaw, pitch);
                    if (flipNorthUp) {
                        img = flipVertical(img);
                    }
                    if (outPng.getParent() != null) Files.createDirectories(outPng.getParent());
                    ImageIO.write(img, "PNG", outPng.toFile());
                    System.out.println(
                        "{\"ok\":true,\"output_png\":" + jsonEscape(outPng.toAbsolutePath().toString())
                            + ",\"width\":" + w + ",\"height\":" + h
                            + ",\"renderer\":\"nds4j_software_renderer\",\"simulated\":true}"
                    );
                    break;
                }
                case "gltf": {
                    byte[] bmd = Files.readAllBytes(Path.of(args[1]));
                    TextureSet ts = !args[2].isEmpty()
                        ? new TextureSet(Files.readAllBytes(Path.of(args[2])))
                        : null;
                    Path outGltf = Path.of(args[3]);
                    ModelSet ms = new ModelSet(bmd);
                    Model m = ms.getModels().get(0);
                    if (outGltf.getParent() != null) Files.createDirectories(outGltf.getParent());
                    GltfExporter.write(m, ts, outGltf.toFile());
                    System.out.println(
                        "{\"ok\":true,\"output_gltf\":" + jsonEscape(outGltf.toAbsolutePath().toString()) + "}"
                    );
                    break;
                }
                case "verify": {
                    byte[] origB = Files.readAllBytes(Path.of(args[1]));
                    byte[] editB = Files.readAllBytes(Path.of(args[2]));
                    java.util.Set<Integer> allowed = new java.util.HashSet<>();
                    for (String token : args[3].split(",")) allowed.add(Integer.parseInt(token));
                    int allowedIdx = Integer.parseInt(args[3].split(",")[0]);
                    TextureSet ts = (args.length >= 5 && !args[4].isEmpty())
                        ? new TextureSet(Files.readAllBytes(Path.of(args[4])))
                        : null;
                    ModelSet msO = new ModelSet(origB);
                    ModelSet msE = new ModelSet(editB);
                    Model mO = msO.getModels().get(0);
                    Model mE = msE.getModels().get(0);
                    boolean vtxMatch = mE.getVertexCount() == mE.getExpectedVertexCount();
                    int untouched = 0;
                    int changedOther = 0;
                    int origCount = mO.getMeshes().size();
                    int editCount = mE.getMeshes().size();
                    for (int i = 0; i < Math.min(origCount, editCount); i++) {
                        boolean eq = Arrays.equals(
                            mO.getMeshes().get(i).getRawDisplayList(),
                            mE.getMeshes().get(i).getRawDisplayList()
                        );
                        if (!allowed.contains(i)) {
                            if (eq) untouched++;
                            else changedOther++;
                        }
                    }
                    // Any appended shape also needs explicit authorization.
                    for (int i = origCount; i < editCount; i++) if (!allowed.contains(i)) changedOther++;
                    if (editCount < origCount) changedOther += origCount - editCount;
                    int missingTextures = 0;
                    int missingPalettes = 0;
                    String editedMatName = null;
                    String editedTexName = null;
                    String editedPalName = null;
                    if (allowedIdx >= 0 && allowedIdx < editCount) {
                        Model.Material em = mE.getMeshes().get(allowedIdx).getMaterial();
                        if (em != null) {
                            editedMatName = em.getName();
                            editedTexName = em.getTextureName();
                            editedPalName = em.getPaletteName();
                        }
                    }
                    if (ts != null) {
                        for (Model.Mesh mesh : mE.getMeshes()) {
                            Model.Material mat = mesh.getMaterial();
                            if (mat == null) continue;
                            if (mat.getTextureName() != null && ts.getTexture(mat.getTextureName()) == null) {
                                missingTextures++;
                            }
                            if (mat.getPaletteName() != null && ts.getPalette(mat.getPaletteName()) == null) {
                                missingPalettes++;
                            }
                        }
                    }
                    boolean allOk = vtxMatch && changedOther == 0 && missingTextures == 0 && missingPalettes == 0;
                    System.out.println(
                        "{\"ok\":" + allOk
                            + ",\"orig_verts\":" + mO.getVertexCount()
                            + ",\"edit_verts\":" + mE.getVertexCount()
                            + ",\"expected_verts\":" + mE.getExpectedVertexCount()
                            + ",\"orig_meshes\":" + origCount
                            + ",\"edit_meshes\":" + editCount
                            + ",\"orig_materials\":" + mO.getMaterials().size()
                            + ",\"edit_materials\":" + mE.getMaterials().size()
                            + ",\"vertex_count_exact\":" + vtxMatch
                            + ",\"untouched_other_meshes\":" + untouched
                            + ",\"unexpected_changed_meshes\":" + changedOther
                            + ",\"missing_textures\":" + missingTextures
                            + ",\"missing_palettes\":" + missingPalettes
                            + ",\"edited_material\":" + jsonEscape(editedMatName)
                            + ",\"edited_texture\":" + jsonEscape(editedTexName)
                            + ",\"edited_palette\":" + jsonEscape(editedPalName)
                            + "}"
                    );
                    break;
                }
                default:
                    System.out.println("{\"ok\":false,\"error\":\"unknown command\"}");
                    System.exit(2);
            }
        } catch (Throwable t) {
            System.out.println("{\"ok\":false,\"error\":" + jsonEscape(t.toString()) + "}");
            System.exit(1);
        }
    }
}

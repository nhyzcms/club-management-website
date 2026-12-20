/**
 * Build-seam: pre-compress Live2D model binaries into `.gz` siblings.
 *
 * `.moc3` (Cubism 3/4 model data) gzips ~5× (2.39 MB → ~0.48 MB) but is served as
 * `application/octet-stream`, which is not in nginx's gzip_types — so without a
 * pre-compressed file it ships raw over the site's 3 Mbps egress. nginx
 * `gzip_static on;` picks `<name>.gz` up automatically (see
 * scripts/nginx-compression.conf).
 *
 * Only `.moc3` is handled; textures are WebP/PNG and JSON is compressed on the
 * fly by nginx's gzip module.
 */
const fs = require("fs");
const path = require("path");
const zlib = require("zlib");

const distRoot = path.join(__dirname, "..", "dist", "live2d");
const TARGETS = new Set([".moc3"]);

function walk(dir, hits) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const abs = path.join(dir, entry.name);
    if (entry.isDirectory()) walk(abs, hits);
    else if (TARGETS.has(path.extname(entry.name).toLowerCase())) hits.push(abs);
  }
  return hits;
}

function main() {
  if (!fs.existsSync(distRoot)) {
    console.error(`gzip-live2d: missing directory ${distRoot}`);
    process.exit(1);
  }
  const hits = walk(distRoot, []);
  if (!hits.length) {
    console.log("gzip-live2d: no .moc3 files in dist/live2d (skipped)");
    return;
  }
  for (const abs of hits) {
    const src = fs.readFileSync(abs);
    const gz = zlib.gzipSync(src, { level: 9 });
    fs.writeFileSync(`${abs}.gz`, gz);
    const ratio = ((gz.length / src.length) * 100).toFixed(0);
    console.log(
      `gzip-live2d: ${path.relative(distRoot, abs)} ${src.length} → ${gz.length} B (${ratio}%)`,
    );
  }
}

main();

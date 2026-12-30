/**
 * Build-seam check for 看板娘 Live2D static assets.
 * Hooked at the end of `npm run build`. No test runner.
 */
const fs = require("fs");
const path = require("path");
const { createHash } = require("crypto");
const { sha256: expectedChunks } = require("./live2d-chunks.json");
const { fingerprint } = require("./version-live2d");

const distRoot = path.join(__dirname, "..", "dist", "live2d");
const required = [
  "runtime/live2d.min.js",
  "runtime/live2dcubismcore.min.js",
  "catalog.json",
  "widget/waifu.css",
  "widget/waifu-tips.js",
  "widget/waifu-tips.json",
  "widget/chunk/index.js",
  "widget/chunk/index2.js",
];

function fail(message) {
  console.error(`assert-live2d-dist: ${message}`);
  process.exit(1);
}

if (!fs.existsSync(distRoot)) {
  fail(`missing directory ${distRoot}`);
}

for (const rel of required) {
  const abs = path.join(distRoot, rel);
  if (!fs.existsSync(abs)) {
    fail(`missing ${path.join("dist", "live2d", rel)}`);
  }
}
for (const [file, checksum] of Object.entries(expectedChunks)) {
  const contents = fs.readFileSync(path.join(distRoot, "widget", file), "utf8").replace(/\r\n/g, "\n");
  if (createHash("sha256").update(contents).digest("hex") !== checksum) {
    fail(`widget chunk digest mismatch: ${file}`);
  }
}

const catalogPath = path.join(distRoot, "catalog.json");
let catalog;
try {
  catalog = JSON.parse(fs.readFileSync(catalogPath, "utf8"));
} catch (err) {
  fail(`catalog.json is not valid JSON: ${err.message}`);
}

if (catalog.version !== 1 || !Array.isArray(catalog.models) || catalog.models.length < 1) {
  fail("catalog.json must have version 1 and a non-empty models array");
}

const tips = JSON.parse(fs.readFileSync(path.join(distRoot, "widget/waifu-tips.json"), "utf8"));
const paths = new Set(tips.models.flatMap(model => model.paths));
if (!/^[a-f0-9]{20}$/.test(catalog.tipsVersion)) fail("missing tips version");

for (const model of catalog.models) {
  if (!model.id || !model.entry) {
    fail("every catalog model must have id and entry");
  }
  const source = path.join(__dirname, "..", "vendor/live2d/models", model.id);
  if (!model.entry.startsWith(`models/${model.id}.${fingerprint(source)}.assets/`)) {
    fail("model fingerprint mismatch: " + model.entry);
  }
  if (!paths.has("/static/live2d/" + model.entry)) {
    fail("unversioned model or stale widget path: " + model.entry);
  }
  const entryPath = path.join(distRoot, model.entry);
  if (!fs.existsSync(entryPath)) {
    fail(`model entry missing: ${model.entry}`);
  }
}

const licenseHits = [];
function walk(dir) {
  for (const name of fs.readdirSync(dir, { withFileTypes: true })) {
    const abs = path.join(dir, name.name);
    if (name.isDirectory()) walk(abs);
    else if (/^license/i.test(name.name)) licenseHits.push(abs);
    else if (name.name.endsWith(".moc3") && !fs.existsSync(abs + ".gz")) fail("missing gzip: " + abs);
  }
}
walk(distRoot);
if (licenseHits.length < 1) {
  fail("no LICENSE text copied into dist/live2d");
}

console.log(
  `assert-live2d-dist: ok (${catalog.models.length} models, licenses=${licenseHits.length})`,
);

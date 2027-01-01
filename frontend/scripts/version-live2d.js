// 模型内部用相对路径引用纹理、动作等，
// 对整个模型目录做内容寻址，保留目录内部的文件名和层级。
const fs = require("node:fs");
const path = require("node:path");
const { createHash } = require("node:crypto");
const { sha256: upstreamChunks } = require("./live2d-chunks.json");

function fingerprint(dir) {
  const hash = createHash("sha256");
  function visit(folder, prefix) {
    for (const name of fs.readdirSync(folder).sort()) {
      const file = path.join(folder, name);
      if (fs.statSync(file).isDirectory()) {
        visit(file, prefix + name + "/");
      } else {
        const bytes = fs.readFileSync(file);
        hash.update(JSON.stringify([prefix + name, bytes.length])).update(bytes);
      }
    }
  }
  visit(dir, "");
  return hash.digest("hex").slice(0, 20);
}

function live2dPattern(root) {
  const catalogPath = path.join(root, "catalog.json");
  const tipsPath = path.join(root, "widget", "waifu-tips.json");
  const catalog = JSON.parse(fs.readFileSync(catalogPath, "utf8"));
  const tips = JSON.parse(fs.readFileSync(tipsPath, "utf8"));
  const entries = new Map();
  const folders = new Map();
  for (const model of catalog.models) {
    const dir = "models/" + model.id;
    if (!/^[a-z0-9_-]+$/i.test(model.id) || !model.entry.startsWith(dir + "/")) {
      throw new Error("Unexpected Live2D model path: " + model.entry);
    }
    const source = path.join(root, dir);
    const dest = dir + "." + fingerprint(source) + ".assets";
    folders.set(dir, dest);
    const oldEntry = model.entry;
    model.entry = dest + oldEntry.slice(dir.length);
    entries.set("/static/live2d/" + oldEntry, "/static/live2d/" + model.entry);
  }
  for (const model of tips.models) {
    model.paths = model.paths.map(entry => entries.get(entry) ?? entry);
  }
  const json = JSON.stringify(tips);
  catalog.tipsVersion = createHash("sha256").update(json).digest("hex").slice(0, 20);
  // 直接将资源输出到带版本的目录，避免重复构建时重命名与旧目录冲突。
  return {
    from: root,
    toType: "file",
    info({ absoluteFilename }) {
      const rel = path.relative(root, absoluteFilename).split(path.sep).join("/");
      return rel.startsWith("widget/") && Object.hasOwn(upstreamChunks, rel.slice("widget/".length))
        ? { minimized: true }
        : {};
    },
    to({ absoluteFilename }) {
      const rel = path.relative(root, absoluteFilename).split(path.sep).join("/");
      return "live2d/" + rel.replace(/^models\/[^/]+/, dir => folders.get(dir) ?? dir);
    },
    transform(content, filename) {
      if (path.normalize(filename) === catalogPath) return JSON.stringify(catalog);
      if (path.normalize(filename) === tipsPath) return json;
      return content;
    },
  };
}

module.exports = { fingerprint, live2dPattern };

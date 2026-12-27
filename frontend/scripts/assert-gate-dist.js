/**
 * Build-seam check for the inline gate bundle (challenge / blocked / throttle pages).
 * Hooked at the end of `npm run build`. No test runner.
 */
const fs = require("fs");
const path = require("path");

const distRoot = path.join(__dirname, "..", "dist", "gate");
if (!fs.existsSync(distRoot)) {
  console.error(`assert-gate-dist: missing directory ${distRoot}`);
  process.exit(1);
}
const files = fs.readdirSync(distRoot).filter((name) => /^gate\.[0-9a-f]+\.js$/.test(name));
if (!files.length) {
  console.error(`assert-gate-dist: no gate.<hash>.js in ${distRoot}`);
  process.exit(1);
}
const full = path.join(distRoot, files[0]);
const stat = fs.statSync(full);
const content = fs.readFileSync(full, "utf8");
if (stat.size < 2000) {
  console.error(`assert-gate-dist: bundle suspiciously small (${stat.size} bytes)`);
  process.exit(1);
}
if (!content.includes("crypto.subtle.digest")) {
  console.error("assert-gate-dist: PoW digest call missing in gate bundle");
  process.exit(1);
}
// Search the generated bundle for a standalone hostname reference.
if (/(?:^|[^\w.-])challenges\.cloudflare\.com(?![\w.-])/i.test(content)) {
  console.error("assert-gate-dist: gate bundle must not reference Cloudflare Turnstile");
  process.exit(1);
}
console.log(`assert-gate-dist: ok (${files[0]}, ${(stat.size / 1024).toFixed(1)} KB)`);

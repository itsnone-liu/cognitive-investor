import { readFileSync } from "node:fs";
import YAML from "yaml";

const p = "D:\\dsh\\alpha\\home\\profiles\\alpha\\cordis.patch.yml";
const doc = YAML.parseDocument(readFileSync(p, "utf8"));
const js = doc.toJS();

let found = null;
function walk(node) {
  if (Array.isArray(node)) { for (const v of node) walk(v); }
  else if (node && typeof node === "object") {
    if (node.id === "subagent-model-selection-settings") found = node;
    for (const v of Object.values(node)) walk(v);
  }
}
walk(js);

if (!found) { console.log("subagent-model-selection-settings: NOT FOUND"); process.exit(1); }
const cfg = found.config || {};
const allowed = cfg.allowedModels || [];
console.log("enabled:", cfg.enabled);
console.log("allowed:", allowed.map((r) => `${r.provider}/${r.model}`).join(", "));
const bad = allowed.filter((r) => !String(r.provider).includes("tokenplan"));
console.log(bad.length === 0 ? "OK: only bailian tokenplan" : "PROBLEM: " + JSON.stringify(bad));

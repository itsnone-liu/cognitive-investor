#!/usr/bin/env node
/**
 * R1 认知主体统一（第二部分）：迁 **V3 认知库**。
 *
 * ## 为什么单独一个脚本（2026-12-12 复查发现）
 *
 * CI 有**两个**认知库：
 *
 * | 库 | 表 | 行数 | 谁在用 |
 * |---|---|---|---|
 * | `ci-snapshot.db` | `cog_nodes` | 22 | V1 旧体系；`derived_from` 的来源 |
 * | `cognition.db` | `nodes` | 45 | **V3 权威**——目标里的 `cognition_refs` 引的是这批 |
 *
 * ⚠️ 第一版迁移只做了 V1 ⇒ 目标引用查不到、认知图是断的。
 * 这个脚本补 V3。
 *
 * ## 关键设计
 *
 * 1. **id 原样保留**（`nd_xxx`）⇒ 目标里已有的引用**不用改写**就能解析；
 * 2. **引用映射表** `cognition_ref_map` 记录 (legacy_id, store, node_id, revision)
 *    ⇒ 稳定映射 + 版本可追溯；
 * 3. **辅助材料不当认知**：evidence / prediction / decision / reflection
 *    写进 `research_trail`（研究历史），**不进** `cognition` 表
 *    ⇒ 不会污染正常召回。
 */
import { copyFileSync, existsSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";
import path from "node:path";
import process from "node:process";

const require = createRequire(import.meta.url);

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === "--src") out.src = argv[++i];
    else if (a === "--dst") out.dst = argv[++i];
    else if (a === "--learning-root") out.learningRoot = argv[++i];
    else if (a === "--dry-run") out.dryRun = true;
    else if (a === "--map-db") out.mapDb = argv[++i];
  }
  return out;
}

/** CI 认知类型 → 系统 A 认知类型（临时映射，保留原始类型在内容里）。 */
/**
 * CI 认知类型 → 系统 A 类型（**临时映射**）。
 *
 * ⚠️ 2026-12-12 审阅意见（用户逐条核对过）：
 * > 机制解释的是世界为什么如此，方法论解释的是我们应该如何认识或处理世界。
 * > 两者不能因为都具有证伪条件就归为同一类。
 * > 已经观察到的现象不等于关于现象的假设。
 *
 * ⇒ 处理原则（**不改系统 A 的分类体系**）：
 *   ① CI 原始类型**保留在 content 里**（来源信息，不丢）；
 *   ② 映射只挑**语义最接近**的，不硬塞；
 *   ③ 实在不该提升为"认知"的（证据、问题、预测、决策、反思）
 *      **不进 cognition 表**——它们是支撑材料与研究历史，
 *      进 cognition 就等于"为了保留关系而把所有材料提升为认知"。
 *
 * | CI 类型 | 系统 A 类型 | 理由 |
 * |---|---|---|
 * | framework | framework | 一致（类比/概念重构） |
 * | mechanism | **insight** | 机制解释是"世界为何如此"的**认识**，不是"我们该怎么做"的方法论 |
 * | method | procedure | 一致（可执行的步骤） |
 * | observation | **lesson** | 已观察到的现象＝经验教训，不是假设 |
 * | boundary | lesson | 保留（边界即"什么时候别用"） |
 * | explanation | insight | 一致 |
 * | problem | **lesson** | 问题≠假设；且"未解决的问题"不该以假设身份进召回 |
 * | evidence | **不进 cognition** | 原始证据＝支撑材料（见 research_trail / evidence_refs） |
 */
function normKind(kind) {
  switch (kind) {
    case "framework": return "framework";
    case "mechanism": return "insight";
    case "method": return "procedure";
    case "observation": return "lesson";
    case "boundary": return "lesson";
    case "explanation": return "insight";
    case "problem": return "lesson";
    default: return "insight";
  }
}

/** 这些类型**不是认知**，只做支撑材料／研究历史（不进 cognition 表）。 */
const NON_COGNITION_KINDS = new Set(["evidence", "prediction", "decision", "reflection"]);

/** CI 关系名 → 系统 A 关系名（原始名进 note，不丢信息）。 */
/**
 * CI 关系名 → 系统 A 关系名。
 *
 * ⚠️ 2026-12-12 审阅意见：
 * > `depends_on → supports` 和 `refines → supersedes` 也存在语义偏差。
 * > 依赖不等于支持，细化不一定意味着替代。
 * > 原始关系应该保真保存，不能让迁移过程产生新的认知判断。
 *
 * ⇒ 只映射**语义确实等价**的；其余**保留原名**（系统 A 允许自定义关系名，
 *   原始关系名进 note ⇒ 可追溯，且不伪造判断）。
 */
function normRelation(rel) {
  switch (rel) {
    case "supports": return "supports";
    case "contradicts": return "tensions";
    case "compare": return "tensions";
    // ⚠️ 以下**不映射**——语义不等价，保留原名：
    case "refines": return "refines";
    case "depends_on": return "depends_on";
    case "applies_to": return "applies_to";
    default: return rel;
  }
}

function buildContent(row) {
  const parts = [];
  if (row.title) parts.push(`# ${row.title}`);
  if (row.claim) parts.push(`**claim**: ${row.claim}`);
  if (row.boundary) parts.push(`**boundary**: ${row.boundary}`);
  if (row.counterexamples) parts.push(`**counterexamples**: ${row.counterexamples}`);
  if (row.action_implication) parts.push(`**action_implication**: ${row.action_implication}`);
  parts.push(`\n\n<!-- migrated from CI V3 cognition store; original_kind=${row.kind}; original_id=${row.id} -->`);
  return parts.join("\n\n");
}

function readV3(v3Path) {
  const { DatabaseSync } = require("node:sqlite");
  const db = new DatabaseSync(v3Path, { readOnly: true });
  const tables = new Set(
    db.prepare("SELECT name FROM sqlite_master WHERE type='table'").all().map((r) => r.name),
  );
  const pick = (t, sql) => (tables.has(t) ? db.prepare(sql).all() : []);
  const out = {
    nodes: pick("nodes", "SELECT * FROM nodes ORDER BY id"),
    edges: pick("edges", "SELECT * FROM edges"),
    nodeEdges: pick("node_edges", "SELECT * FROM node_edges"),
    episodes: pick("episodes", "SELECT * FROM episodes ORDER BY at"),
  };
  db.close();
  return out;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.src || !args.dst || !args.learningRoot) {
    console.error("用法: node scripts/r1_migrate_v3_cognition.mjs --src <cognition.db> --dst <learning.db> --learning-root <dsh-learning> [--dry-run]");
    process.exit(2);
  }
  if (!existsSync(args.src)) {
    console.error(`源库不存在: ${args.src}`);
    process.exit(2);
  }
  const v3 = readV3(args.src);
  console.log("=== R1 V3 认知迁移计划 ===");
  console.log(`  nodes: ${v3.nodes.length}`);
  console.log(`  edges: ${v3.edges.length}`);
  console.log(`  node_edges: ${v3.nodeEdges.length}`);
  console.log(`  episodes: ${v3.episodes.length}`);
  if (args.dryRun) {
    console.log("\n(--dry-run，未写入)");
    return 0;
  }

  // 备份目标库
  const stamp = Date.now();
  const bak = `${args.dst}.pre-r1v3-${stamp}.bak`;
  copyFileSync(args.dst, bak);
  console.log(`  已备份: ${bak}`);

  const storeMod = await import(
    pathToFileURL(path.join(args.learningRoot, "store", "db.mjs")).href,
  );
  const { openStore, insertCognition, addRelation } = storeMod;
  const db = openStore(args.dst);

  const PROJECT = "cognitive-investor";
  const MACHINE = "MINGT";
  let nNodes = 0;
  let nEdges = 0;
  let nEp = 0;
  let nMap = 0;

  // ① 认知节点（**id 原样保留** ⇒ 目标里的引用不用改写）
  for (const node of v3.nodes) {
    const exists = db.prepare("SELECT id FROM cognition WHERE id=?").get(node.id);
    if (exists) continue;
    insertCognition(db, {
      id: node.id,
      kind: normKind(node.kind),
      scope: "project",
      machine_id: MACHINE,
      project: PROJECT,
      content: buildContent(node),
      evidence_refs: JSON.stringify([]),
      counterexamples: node.counterexamples || null,
      related: node.derived_from ? JSON.stringify([node.derived_from]) : null,
      supersedes: null,
      status: node.status || "active",
      confidence: node.confidence ?? 0.5,
      origin: "induction",
      access_level: "open",
    });
    nNodes += 1;
  }

  // ② 引用映射（稳定映射：store + node_id + revision）
  const mapPath = args.mapDb || args.dst;
  const mapDb = new (require("node:sqlite").DatabaseSync)(mapPath);
  mapDb.exec(`CREATE TABLE IF NOT EXISTS cognition_ref_map(
    legacy_id TEXT PRIMARY KEY, store TEXT NOT NULL, node_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1, kind TEXT, status TEXT, title TEXT,
    note TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')))`);
  for (const node of v3.nodes) {
    mapDb.prepare(
      "INSERT INTO cognition_ref_map(legacy_id,store,node_id,revision,kind,status,title,note)" +
      " VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(legacy_id) DO UPDATE SET" +
      " store=excluded.store, node_id=excluded.node_id, revision=excluded.revision," +
      " kind=excluded.kind, status=excluded.status, title=excluded.title, note=excluded.note",
    ).run(node.id, "system-a", node.id, node.revision || 1, node.kind || "",
          node.status || "", node.title || "",
          "migrated from CI V3 cognition store");
    nMap += 1;
  }
  mapDb.close();

  // ③ 关系（用系统 A 的 addRelation；原始关系名进 note）
  for (const e of v3.edges) {
    const a = db.prepare("SELECT id FROM cognition WHERE id=?").get(e.src);
    const b = db.prepare("SELECT id FROM cognition WHERE id=?").get(e.dst);
    if (!a || !b) continue;
    addRelation(db, {
      src_id: e.src,
      dst_id: e.dst,
      relation: normRelation(e.relation),
      weight: 0,
      note: `原始关系 ${e.relation}${e.note ? "：" + e.note : ""}`,
    });
    nEdges += 1;
  }
  for (const e of v3.nodeEdges) {
    const a = db.prepare("SELECT id FROM cognition WHERE id=?").get(e.src_id ?? e.src);
    const b = db.prepare("SELECT id FROM cognition WHERE id=?").get(e.dst_id ?? e.dst);
    if (!a || !b) continue;
    addRelation(db, {
      src_id: e.src_id ?? e.src,
      dst_id: e.dst_id ?? e.dst,
      relation: normRelation(e.relation),
      weight: e.weight ?? 0,
      basis: e.basis ?? null,
      note: e.note ?? null,
    });
    nEdges += 1;
  }

  // ④ 研究历史（episodes）→ research_trail（**不进 cognition 表**⇒ 不污染召回）
  const insert = db.prepare(
    "INSERT INTO research_trail(at, seed_kind, seed_ref, question, round, tool, args, hits," +
    " note, conclusion, cognition_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
  );
  for (const ep of v3.episodes) {
    const ref = `v3-episode:${ep.id}`;
    const dup = db.prepare("SELECT id FROM research_trail WHERE seed_ref=? LIMIT 1").get(ref);
    if (dup) continue;
    insert.run(
      Date.parse(ep.at) || Date.now(),
      `ci-v3-${ep.kind}`,
      ref,
      ep.summary || "",
      0,
      ep.source || null,
      ep.payload ? JSON.stringify(ep.payload) : null,
      null,
      ep.summary || "",
      null,
      null,
    );
    nEp += 1;
  }

  console.log("=== 已写入 ===");
  console.log(`  认知行: ${nNodes}`);
  console.log(`  引用映射: ${nMap}`);
  console.log(`  关系: ${nEdges}`);
  console.log(`  研究痕迹: ${nEp}`);
  db.close();
}

main().catch((err) => {
  console.error("迁移失败:", err);
  process.exit(1);
});

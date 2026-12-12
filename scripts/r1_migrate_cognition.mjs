#!/usr/bin/env node
/**
 * R1 认知主体统一：把 CI 原有认知**保真迁入系统 A**。
 *
 * ## 为什么不是"两个库合并"
 *
 * 用户 2026-12-12 的决定：
 * > CI 原有认知保真迁入系统 A；原始研究证据保留来源及历史记录；
 * > 目标中的认知引用建立稳定映射，不丢失历史依据；
 * > 新产生的认知统一进入系统 A；认知召回统一使用系统 A；
 * > 认知修订与重构复用系统 A 的现有机制。
 *
 * ⇒ 这不是"把表搬过去"，而是**让系统 A 成为唯一的认知主体**。
 *
 * ## 三条保真原则
 *
 * 1. **不丢 id**：CI 的 `nd_xxx` 原样作为系统 A 的 `id`。
 *    ⇒ 目标里的 `cognition_refs` **不用改**。
 * 2. **不丢历史**：CI 的 `cog_versions`（每个节点的历次修订）
 *    迁成系统 A 的 `supersedes` 链——**这是系统 A 现有的修订机制**
 *    （`learner/lifecycle.mjs: markSuperseded`），不是新造一套。
 * 3. **不丢来源**：证据 / 预测 / 决策 / 反思各自落到系统 A 的对应位置，
 *    **带原始 id** 以便回溯。
 *
 * ## 用法
 *
 *   node scripts/r1_migrate_cognition.mjs --src <ci-snapshot.db> \
 *        --dst <learning.db> [--dry-run] [--json]
 *
 * ⚠️ 用系统 A **自己的 store API** 落库（`insertCognition` / `addRelation`），
 *    不绕过它的机制——绕过就会得到"数据进去了但索引/关系/召回都不认"的库。
 */
import { copyFileSync, existsSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";
import path from "node:path";
import process from "node:process";

const require = createRequire(import.meta.url);

function parseArgs(argv) {
  const out = { src: "", dst: "", dryRun: false, json: false, learningRoot: "" };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === "--src") out.src = argv[++i];
    else if (a === "--dst") out.dst = argv[++i];
    else if (a === "--learning-root") out.learningRoot = argv[++i];
    else if (a === "--dry-run") out.dryRun = true;
    else if (a === "--json") out.json = true;
  }
  return out;
}

/* ── CI kind → 系统 A kind ───────────────────────────────────────
 *
 * 按**认知论角色**映射，不按领域，也不按名字硬套。
 * 依据：系统 A docs/12-cognition-structure-layer.md 的 kind 语义。
 *
 * | CI kind        | 角色                    | 系统 A     |
 * |----------------|-------------------------|------------|
 * | framework      | 组织性框架              | framework  |
 * | mechanism      | 因果机制（带证伪条件）  | methodology|
 * | method         | 可操作方法              | procedure  |
 * | observation    | 观察到的现象（待验证）  | hypothesis |
 * | boundary       | 适用边界（何时不该做）  | lesson     |
 * | explanation    | 对现象的解释            | insight    |
 * | problem        | 待解决的问题            | hypothesis |
 * | evidence       | 证据                    | env_fact   |
 */
const KIND_MAP = {
  framework: "framework",
  mechanism: "methodology",
  method: "procedure",
  observation: "hypothesis",
  boundary: "lesson",
  explanation: "insight",
  problem: "hypothesis",
  evidence: "env_fact",
};

/* ── CI 关系 → 系统 A 关系 ───────────────────────────────────────
 *
 * 系统 A 的词汇是 supports / tensions / supersedes / analogy_of
 * （store/db.mjs: RELATIONS），且**只允许这四种**。
 * CI 的 depends_on / applies_to / supports / contradicts / refines
 * 需要归并——但**不能丢信息**：原始关系名与说明一起进 note。
 */
const RELATION_MAP = {
  supports: "supports",
  contradicts: "tensions",
  refines: "supersedes",
  depends_on: "supports",
  applies_to: "supports",
};

function normKind(kind) {
  return KIND_MAP[kind] || "hypothesis";
}

function normRelation(rel) {
  return RELATION_MAP[rel] || null;
}

/* ── CI 侧读取 ─────────────────────────────────────────────────── */

function readCi(srcPath, learningRoot) {
  // ⚠️ 用 Node 内置的 `node:sqlite`（系统 A 的 store 也是用它）
  //    —— 不引入新依赖，也和目标库同一套 SQLite 行为。
  const { DatabaseSync } = require("node:sqlite");
  const db = new DatabaseSync(srcPath, { readOnly: true });
  const tables = new Set(
    db.prepare("SELECT name FROM sqlite_master WHERE type='table'").all().map((r) => r.name),
  );
  const has = (t) => tables.has(t);
  const q = (sql, ...args) => (has(sql.includes("FROM ") ? sql.split("FROM ")[1].split(" ")[0] : "") ? db.prepare(sql).all(...args) : []);

  const nodes = has("cog_nodes") ? db.prepare("SELECT * FROM cog_nodes ORDER BY id").all() : [];
  const versions = has("cog_versions")
    ? db.prepare("SELECT * FROM cog_versions ORDER BY node_id, version").all()
    : [];
  const edges = has("cog_edges") ? db.prepare("SELECT * FROM cog_edges").all() : [];
  const problems = has("problems") ? db.prepare("SELECT * FROM problems").all() : [];
  const explanations = has("explanations") ? db.prepare("SELECT * FROM explanations").all() : [];
  const evidence = has("evidence") ? db.prepare("SELECT * FROM evidence").all() : [];
  const predictions = has("predictions") ? db.prepare("SELECT * FROM predictions").all() : [];
  const decisions = has("decisions") ? db.prepare("SELECT * FROM decisions").all() : [];
  const reflections = has("reflections") ? db.prepare("SELECT * FROM reflections").all() : [];
  const worldModel = has("world_model") ? db.prepare("SELECT * FROM world_model").all() : [];
  const revisionLog = has("revision_log") ? db.prepare("SELECT * FROM revision_log").all() : [];

  db.close();
  return { nodes, versions, edges, problems, explanations, evidence, predictions, decisions, reflections, worldModel, revisionLog };
}

/* ── 内容组装 ─────────────────────────────────────────────────── */

/**
 * 把一条 CI 认知组装成系统 A 的 `content`。
 *
 * ⚠️ **不丢字段**：CI 节点有 claim/boundary/counter_examples/action_implication
 * 四个语义位，系统 A 只有一个 `content` ⇒ 全部带上，标明来源。
 * `counterexamples` 另有专列（系统 A 的 `counterexamples`），单独填。
 */
function buildContent(row) {
  const parts = [];
  if (row.title) parts.push(`# ${row.title}`);
  if (row.claim) parts.push(`**claim**: ${row.claim}`);
  if (row.boundary) parts.push(`**boundary**: ${row.boundary}`);
  if (row.counter_examples) parts.push(`**counter_examples**: ${row.counter_examples}`);
  if (row.action_implication) parts.push(`**action_implication**: ${row.action_implication}`);
  if (row.statement) parts.push(`**statement**: ${row.statement}`);
  if (row.phenomenon) parts.push(`**phenomenon**: ${row.phenomenon}`);
  if (row.gap) parts.push(`**gap**: ${row.gap}`);
  if (row.existing_view) parts.push(`**existing_view**: ${row.existing_view}`);
  if (row.observable) parts.push(`**observable**: ${row.observable}`);
  if (row.resolution) parts.push(`**resolution**: ${row.resolution}`);
  if (row.falsifiers) parts.push(`**falsifiers**: ${row.falsifiers}`);
  if (row.distinguishing_predictions) parts.push(`**distinguishing_predictions**: ${row.distinguishing_predictions}`);
  if (row.action_diff) parts.push(`**action_diff**: ${row.action_diff}`);
  if (row.horizon) parts.push(`**horizon**: ${row.horizon}`);
  parts.push(`*(migrated from CI cognition store; original id ${row.id}; kind ${row.kind}; status ${row.status}; version ${row.version})*`);
  return parts.join("\n\n");
}

function buildEvidenceRefs(row, evidenceById) {
  const refs = [];
  let raw = row.evidence_ids;
  if (typeof raw === "string") {
    try {
      raw = JSON.parse(raw || "[]");
    } catch {
      raw = [];
    }
  }
  for (const id of raw || []) {
    const ev = evidenceById.get(id);
    if (ev) {
      refs.push(ev.source_url || ev.path || ev.title || id);
    } else {
      refs.push(id);
    }
  }
  return refs;
}

/**
 * 迁移其余五种节点类型。
 *
 * ⚠️ 它们**不是**"认知"（不参与召回/抽象），但它们是 `cog_edges` 的端点。
 * ⇒ 落到系统 A 的 `episode` 表？—— 不合适（episode 是"经历"）。
 * ⇒ 决定：也落 `cognition` 表，但用**明确的 kind 区分**，scope=project，
 *    access_level=open，status 视其性质而定。
 *    这样关系两端都在同一个表里，`addRelation` 的外键语义成立。
 */
function migrateAuxiliary(db, ci, storeMod, evidenceById) {
  const MACHINE = "MINGT";
  const PROJECT = "cognitive-investor";
  let n = 0;

  const put = (row, kind, content, status, refs) => {
    if (db.prepare("SELECT id FROM cognition WHERE id=?").get(row.id)) return;
    storeMod.insertCognition(db, {
      id: row.id,
      kind,
      scope: "project",
      machine_id: MACHINE,
      project: PROJECT,
      content,
      evidence_refs: JSON.stringify(refs || []),
      counterexamples: null,
      related: null,
      supersedes: null,
      status,
      confidence: 0.5,
      origin: "external",
      access_level: "open",
    });
    n += 1;
  };

  for (const row of ci.problems) {
    put(row, "hypothesis",
      `# ${row.title}\n\n**statement**: ${row.statement || ""}\n\n`
      + `**phenomenon**: ${row.phenomenon || ""}\n\n**gap**: ${row.gap || ""}\n\n`
      + `**observable**: ${row.observable || ""}\n\n**status**: ${row.status || ""}`
      + `\n\n*(migrated from CI problems; original id ${row.id})*`,
      row.status === "closed" ? "retired" : "candidate", []);
  }

  for (const row of ci.explanations) {
    put(row, "insight",
      `# ${row.statement}\n\n**problem_id**: ${row.problem_id || ""}\n\n`
      + `**differs_from**: ${row.differs_from || ""}\n\n`
      + `**falsifiers**: ${row.falsifiers || ""}\n\n`
      + `**action_diff**: ${row.action_diff || ""}\n\n**status**: ${row.status || ""}`
      + `\n\n*(migrated from CI explanations; original id ${row.id})*`,
      "candidate", []);
  }

  for (const row of ci.evidence) {
    put(row, "env_fact",
      `# ${row.title || row.id}\n\n${row.excerpt || ""}\n\n`
      + `**source_url**: ${row.source_url || ""}\n\n**publisher**: ${row.publisher || ""}\n\n`
      + `**published_at**: ${row.published_at || ""}\n\n**reliability**: ${row.reliability || ""}`
      + `\n\n*(migrated from CI evidence; original id ${row.id})*`,
      "active", [row.source_url || row.path || row.id]);
  }

  for (const row of ci.predictions) {
    put(row, "hypothesis",
      `# ${row.statement}\n\n**source_kind**: ${row.source_kind || ""}\n\n`
      + `**source_id**: ${row.source_id || ""}\n\n**criteria**: ${row.criteria || ""}\n\n`
      + `**status**: ${row.status || ""}\n\n**outcome**: ${row.outcome || ""}`
      + `\n\n*(migrated from CI predictions; original id ${row.id})*`,
      row.status === "confirmed" ? "active" : "candidate", []);
  }

  for (const row of ci.reflections) {
    put(row, "lesson",
      `# ${row.kind || "reflection"}\n\n${row.content || ""}\n\n`
      + `**trigger**: ${row.trigger || ""}\n\n**outcome**: ${row.outcome || ""}`
      + `\n\n*(migrated from CI reflections; original id ${row.id})*`,
      "candidate", []);
  }

  return n;
}

/**
 * 决策 / 反思 / 预测 / 世界模型 / 修订日志 → 系统 A 的 `research_trail`。
 *
 * ⚠️ 为什么用 `research_trail` 而不是 `cognition`：
 *   它们是**过程痕迹**（做过什么、预测过什么、改过什么），
 *   不是"可召回的认知" ⇒ 放进 cognition 会污染召回。
 *   `research_trail` 正好是"研究痕迹"的载体（seed_kind/tool/args/note/conclusion）。
 *
 * ⚠️ **带原始 id**（放 `seed_ref`）⇒ 任何一条都能回溯到 CI 原库。
 */
function migrateTrail(db, ci) {
  const insert = db.prepare(
    `INSERT INTO research_trail(at, seed_kind, seed_ref, question, round, tool, args,
                                hits, note, conclusion, cognition_id)
     VALUES(?,?,?,?,?,?,?,?,?,?,?)`,
  );
  // ⚠️ **幂等**：`research_trail` 没有唯一约束，
  //    重复跑迁移会把每条痕迹**再写一遍**（实测：跑两次 ⇒ 198 条 = 99×2）。
  // ⇒ 插入前按 seed_ref 查重。
  const seen = new Set(
    db.prepare("SELECT seed_ref FROM research_trail WHERE seed_ref IS NOT NULL")
      .all().map((r) => r.seed_ref),
  );
  let n = 0;

  for (const row of ci.decisions) {
    if (seen.has(row.id)) continue;
    seen.add(row.id);
    insert.run(
      Date.parse(row.trade_date ? `${row.trade_date}T00:00:00Z` : "") || Date.now(),
      "ci-decision", row.id,
      row.thesis || row.kind || "",
      0, "decision",
      JSON.stringify({ kind: row.kind, chosen: row.chosen, alternatives: row.alternatives,
                       model_target: row.model_target, model_name: row.model_name,
                       expected: row.expected, falsifier: row.falsifier,
                       sealed_hash: row.sealed_hash }),
      null,
      row.thesis || "",
      row.chosen || "",
      row.cognitive_version || null,
    );
    n += 1;
  }

  for (const row of ci.reflections) {
    if (seen.has(row.id)) continue;
    seen.add(row.id);
    insert.run(
      Date.parse(row.ts || row.created_at) || Date.now(),
      "ci-reflection", row.id,
      row.trigger || row.kind || "",
      0, "reflection",
      JSON.stringify({ kind: row.kind, trade_date: row.trade_date }),
      null, row.content || "", row.outcome || "", null,
    );
    n += 1;
  }

  for (const row of ci.predictions) {
    if (seen.has(row.id)) continue;
    seen.add(row.id);
    insert.run(
      Date.parse(row.created_at) || Date.now(),
      "ci-prediction", row.id,
      row.statement || "",
      0, "prediction",
      JSON.stringify({ source_kind: row.source_kind, source_id: row.source_id,
                       check_date: row.check_date, criteria: row.criteria,
                       outcome: row.outcome, evidence_id: row.evidence_id }),
      null, row.statement || "", row.status || "", null,
    );
    n += 1;
  }

  for (const row of ci.worldModel) {
    if (seen.has(row.id)) continue;
    seen.add(row.id);
    insert.run(
      Date.parse(row.as_of || row.updated_at) || Date.now(),
      "ci-world-model", row.id,
      "world model snapshot",
      0, "world_model",
      JSON.stringify({ as_of: row.as_of }),
      null, row.content || "", "", null,
    );
    n += 1;
  }

  for (const row of ci.revisionLog) {
    const ref = `${row.node_id}@v${row.to_version}`;
    if (seen.has(ref)) continue;
    seen.add(ref);
    insert.run(
      Date.parse(row.ts) || Date.now(),
      "ci-revision", `${row.node_id}@v${row.to_version}`,
      `${row.node_id} v${row.from_version} -> v${row.to_version}`,
      0, "revision",
      JSON.stringify({ change_kind: row.change_kind, trigger: row.trigger,
                       evidence_ids: row.evidence_ids, decision_impact: row.decision_impact }),
      null, row.note || row.trigger || "", row.change_kind || "", row.node_id,
    );
    n += 1;
  }

  return n;
}

/* ── 主流程 ───────────────────────────────────────────────────── */

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.src || !args.dst) {
    console.error("用法: node scripts/r1_migrate_cognition.mjs --src <ci.db> --dst <learning.db> [--dry-run]");
    process.exit(2);
  }
  if (!existsSync(args.src)) {
    console.error(`源库不存在: ${args.src}`);
    process.exit(2);
  }

  const learningRoot = args.learningRoot
    || process.env.CI_LEARNING_ROOT
    || "D:/dsh/dsh-learning";
  const ci = readCi(args.src, learningRoot);

  // 版本按 node 归组
  const versionsByNode = new Map();
  for (const v of ci.versions) {
    if (!versionsByNode.has(v.node_id)) versionsByNode.set(v.node_id, []);
    versionsByNode.get(v.node_id).push(v);
  }
  // 关系两端都要能映射
  // ⚠️ cog_edges 的两端**不止** cog_nodes：实测有 6 种前缀
  //    （nd_ 认知 / ev_ 证据 / pb_ 问题 / ex_ 解释 / pr_ 预测 / rf_ 反思）
  //    ⇒ 关系要活，**六种都要迁**，否则 16 条边会变成悬空引用。
  const nodeIds = new Set(ci.nodes.map((n) => n.id));
  for (const row of ci.problems) nodeIds.add(row.id);
  for (const row of ci.explanations) nodeIds.add(row.id);
  for (const row of ci.evidence) nodeIds.add(row.id);
  for (const row of ci.predictions) nodeIds.add(row.id);
  for (const row of ci.reflections) nodeIds.add(row.id);
  const mappable = ci.edges.filter((e) => nodeIds.has(e.src) && nodeIds.has(e.dst));

  const plan = {
    nodes: ci.nodes.length,
    versions: ci.versions.length,
    edges_total: ci.edges.length,
    edges_mappable: mappable.length,
    edges_unmappable: ci.edges.length - mappable.length,
    problems: ci.problems.length,
    explanations: ci.explanations.length,
    evidence: ci.evidence.length,
    predictions: ci.predictions.length,
    decisions: ci.decisions.length,
    reflections: ci.reflections.length,
    world_model: ci.worldModel.length,
    revision_log: ci.revisionLog.length,
  };

  console.log("=== R1 认知迁移计划 ===");
  for (const [k, v] of Object.entries(plan)) console.log(`  ${k}: ${v}`);

  if (args.dryRun) {
    console.log("\n(--dry-run，未写入)");
    if (args.json) console.log(JSON.stringify(plan, null, 2));
    return;
  }

  // ── 打开系统 A 的 store（用它自己的 API）──
  const storeMod = await import(
    pathToFileURL(path.join(learningRoot, "store", "db.mjs")).href
  );

  // ⚠️ **先备份**：迁移不可逆（目标库是权威）。
  if (!args.dryRun && existsSync(args.dst)) {
    const backup = `${args.dst}.pre-r1-${Date.now()}.bak`;
    copyFileSync(args.dst, backup);
    console.log(`  已备份: ${backup}`);
  }
  const db = storeMod.openStore(args.dst);

  const evidenceById = new Map(ci.evidence.map((e) => [e.id, e]));
  const MACHINE = "MINGT";
  const PROJECT = "cognitive-investor";

  // ① 认知节点（含版本链）
  const insertedIds = new Set();
  let inserted = 0;
  let skipped = 0;

  for (const node of ci.nodes) {
    const exists = db.prepare("SELECT id FROM cognition WHERE id=?").get(node.id);
    if (exists) {
      skipped += 1;
      continue;
    }
    const versions = versionsByNode.get(node.id) || [];
    const maxV = versions.length ? Math.max(...versions.map((v) => v.version)) : node.version;

    // 逐版本建链：v1 → v2 → … → 最新
    let prevId = null;
    const chain = [];
    for (const v of versions.sort((a, b) => a.version - b.version)) {
      const id = v.version === maxV ? node.id : `${node.id}__v${v.version}`;
      chain.push({ id, version: v.version, supersedes: prevId, versionRow: v });
      prevId = id;
    }
    if (!chain.length) {
      chain.push({ id: node.id, version: node.version, supersedes: null, versionRow: null });
    }

    for (const link of chain) {
      const vr = link.versionRow;
      const isLatest = link.id === node.id;
      const content = buildContent({
        ...node,
        claim: vr?.claim || node.claim,
        boundary: vr?.boundary || node.boundary,
      });
      storeMod.insertCognition(db, {
        id: link.id,
        kind: normKind(node.kind),
        scope: "project",
        machine_id: MACHINE,
        project: PROJECT,
        content,
        evidence_refs: JSON.stringify(buildEvidenceRefs(node, evidenceById)),
        counterexamples: node.counter_examples || null,
        related: null,
        supersedes: link.supersedes,
        status: isLatest ? (node.status === "active" ? "active" : node.status || "candidate") : "retired",
        confidence: 0.5,
        origin: "external",
        access_level: "open",
      });
      // 系统 A 的修订机制：旧版本标 superseded，新版本 supersedes 指向它
      if (link.supersedes) {
        db.prepare("UPDATE cognition SET lifecycle='superseded', lifecycle_reason=?, "
          + "status='retired', retired_reason=? WHERE id=?")
          .run(`被 ${link.id} 取代`, `被 ${link.id} 取代`, link.supersedes);
      }
      inserted += 1;
    }
    insertedIds.add(node.id);
  }

  // ② 关系（用系统 A 的 addRelation；原始关系名进 note，不丢信息）
  let rels = 0;
  let relSkipped = 0;
  for (const e of mappable) {
    const relation = normRelation(e.relation);
    if (!relation) {
      relSkipped += 1;
      continue;
    }
    const note = e.note ? `${e.note}（原始关系 ${e.relation}）` : `原始关系 ${e.relation}`;
    storeMod.addRelation(db, {
      src_id: e.src,
      dst_id: e.dst,
      relation,
      weight: 0,
      basis: "migrated-from-ci",
      note,
    });
    rels += 1;
  }

  // ③ 决策 / 反思 / 预测 / 世界模型 / 修订日志
  //    ⇒ 落到系统 A 的 `research_trail`（它本来就是"研究痕迹"的载体）。
  const trail = migrateTrail(db, ci);

  // ④ 其余五种节点类型（问题/解释/证据/预测/反思）
  //    —— 它们是认知关系的另一端，不迁就会留下悬空引用。
  const otherInserted = migrateAuxiliary(db, ci, storeMod, evidenceById);

  console.log(`\n=== 已写入 ===`);
  console.log(`  认知行: ${inserted}（跳过已存在 ${skipped}）`);
  console.log(`  辅助节点: ${otherInserted}`);
  console.log(`  研究痕迹: ${trail}`);
  console.log(`  关系: ${rels}（跳过 ${relSkipped}）`);
  db.close();
}

main().catch((err) => {
  console.error("迁移失败:", err);
  process.exit(1);
});

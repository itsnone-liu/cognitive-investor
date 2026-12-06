"""导入适配器测试：只读 CI 库、映射到经历/节点、二次导入不重复。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.ingest import ingest_ci

DDL = """
CREATE TABLE decisions(id TEXT PRIMARY KEY, trade_date TEXT, kind TEXT, thesis TEXT,
  chosen TEXT, alternatives TEXT, cognitive_version TEXT, expected TEXT, falsifier TEXT,
  model_target TEXT, model_name TEXT, evidence_ids TEXT, sealed_hash TEXT, created_at TEXT,
  account TEXT);
CREATE TABLE predictions(id TEXT PRIMARY KEY, source_kind TEXT, source_id TEXT,
  statement TEXT, check_date TEXT, criteria TEXT, status TEXT, outcome TEXT,
  evidence_id TEXT, created_at TEXT, checked_at TEXT);
CREATE TABLE reflections(id TEXT PRIMARY KEY, ts TEXT, trade_date TEXT, kind TEXT,
  trigger TEXT, content TEXT, outcome TEXT, created_at TEXT);
CREATE TABLE fills(id INTEGER PRIMARY KEY, order_id TEXT, account_id TEXT, trade_date TEXT,
  code TEXT, side TEXT, qty INTEGER, price REAL, gross REAL, commission REAL,
  stamp_duty REAL, transfer_fee REAL, slippage_cost REAL, net_cash_flow REAL,
  executed_at TEXT, bar_open REAL);
CREATE TABLE runs(id TEXT PRIMARY KEY, task_type TEXT, trade_date TEXT, status TEXT,
  started_at TEXT, finished_at TEXT, step INTEGER, messages_json TEXT, error TEXT,
  model_used TEXT, prompt_tokens INTEGER, completion_tokens INTEGER, transcript_path TEXT);
CREATE TABLE cog_nodes(id TEXT PRIMARY KEY, kind TEXT, title TEXT, claim TEXT,
  problem_id TEXT, boundary TEXT, counter_examples TEXT, action_implication TEXT,
  evidence_ids TEXT, status TEXT, version INTEGER, supersedes TEXT, superseded_by TEXT,
  created_at TEXT, updated_at TEXT);
CREATE TABLE cog_edges(src TEXT, dst TEXT, relation TEXT, note TEXT, created_at TEXT);
CREATE TABLE problems(id TEXT PRIMARY KEY, title TEXT, statement TEXT, goal TEXT,
  phenomenon TEXT, existing_view TEXT, gap TEXT, observable TEXT, status TEXT,
  priority INTEGER, opened_at TEXT, updated_at TEXT, closed_at TEXT, resolution TEXT);
CREATE TABLE explanations(id TEXT PRIMARY KEY, problem_id TEXT, statement TEXT,
  differs_from TEXT, distinguishing_predictions TEXT, falsifiers TEXT, action_diff TEXT,
  horizon TEXT, status TEXT, verdict TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE evidence(id TEXT PRIMARY KEY, kind TEXT, title TEXT, source_url TEXT,
  publisher TEXT, published_at TEXT, fetched_at TEXT, available_at TEXT, reliability REAL,
  excerpt TEXT, content_hash TEXT, path TEXT, tags TEXT, created_at TEXT);
"""


@pytest.fixture()
def ci_db(tmp_path: Path) -> Path:
    path = tmp_path / "ci.db"
    conn = sqlite3.connect(path)
    conn.executescript(DDL)
    conn.execute("INSERT INTO decisions VALUES('d1','2026-12-01','hold','承接不足','空仓',"
                 "'','','','若量能恢复则错','tp-pro','m','[]','h','2026-12-01T08:10:00','alpha')")
    conn.execute("INSERT INTO predictions VALUES('p1','','','创业板收复 2444',"
                 "'2026-12-02','收盘价>2444','refuted','未收复',NULL,'2026-12-01T08:20:00','')")
    conn.execute("INSERT INTO reflections VALUES('r1','2026-12-04T18:33:41','2026-12-04',"
                 "'contradiction','','我之前说的承接恢复不实','','')")
    conn.execute("INSERT INTO fills VALUES(1,'o1','alpha','2026-12-01','510300','buy',100,"
                 "4.19,419,5,0,0.004,0.2,-424.2,'2026-12-01T13:09:06',4.188)")
    conn.execute("INSERT INTO runs VALUES('run1','noon','2026-11-30','error','2026-11-30T11:33:00',"
                 "'2026-11-30T11:40:00',3,'[]','all_targets_failed','',100,50,'')")
    conn.execute("INSERT INTO cog_nodes VALUES('nd_a','method','仓位分层 P3','regime-aware',"
                 "'pb1','趋势完好时','五层在小样本无法区分','乘数=0 即空仓','[]','active',1,'','',"
                 "'2026-11-10','2026-11-10')")
    conn.execute("INSERT INTO cog_nodes VALUES('nd_b','boundary','吸筹不可识别','NO-GO',"
                 "'pb1','','','','[]','active',1,'','','2026-11-11','2026-11-11')")
    conn.execute("INSERT INTO cog_edges VALUES('nd_a','nd_b','depends','门控依赖可观测性',"
                 "'2026-11-11')")
    conn.execute("INSERT INTO problems VALUES('pb1','筹码观测不足','现有手段无法识别主体',"
                 "'','','','','','open',1,'2026-11-05','2026-11-05',NULL,NULL)")
    conn.execute("INSERT INTO explanations VALUES('x1','pb1','份额变化含申赎不可分离','',"
                 "'','若份额与净申购同步则错','','季度','open','','2026-11-06','2026-11-06')")
    conn.execute("INSERT INTO evidence VALUES('e1','web','交易所份额公告','http://x','交易所',"
                 "'2026-11-01','2026-11-02','2026-11-02',0.9,'份额周环比 +2%','h','','[]',"
                 "'2026-11-02')")
    conn.commit()
    conn.close()
    return path


def test_ingest_maps_events_and_cognition(ci_db: Path, tmp_path: Path) -> None:
    store = CognitionStore(tmp_path / "a.db")
    rep = ingest_ci(ci_db, store)
    assert rep.episodes == 5                     # 决策/预测/反思/成交/失败run
    assert rep.nodes == 3                        # 2 个导入节点 + 1 个解释
    assert rep.problems == 1 and rep.evidence == 1
    kinds = store.stats()
    assert kinds["nodes_active"] == 3 and kinds["episodes"] == 5

    # 认知是"导入"不是"重种"：标题带 [导入]，derived_from 保留原 id
    imported = [n for n in store.nodes() if n["derived_from"] == "nd_a"]
    assert imported and imported[0]["title"].startswith("[导入]")
    assert imported[0]["boundary"] == "趋势完好时"

    # 结构关系也搬过来了
    nb = {n["id"] for n in store.neighbors(imported[0]["id"])}
    assert nb


def test_ingest_is_idempotent(ci_db: Path, tmp_path: Path) -> None:
    store = CognitionStore(tmp_path / "a.db")
    ingest_ci(ci_db, store)
    before = store.stats()
    rep2 = ingest_ci(ci_db, store)
    after = store.stats()
    assert rep2.episodes == 0 and rep2.nodes == 0 and rep2.problems == 0
    assert after["episodes"] == before["episodes"]
    assert after["nodes_all"] == before["nodes_all"]
    assert after["evidence"] == before["evidence"]


def test_failed_run_becomes_episode(ci_db: Path, tmp_path: Path) -> None:
    store = CognitionStore(tmp_path / "a.db")
    ingest_ci(ci_db, store)
    errs = store.episodes(kind="run_error")
    assert len(errs) == 1 and "all_targets_failed" in errs[0]["summary"]


def test_read_only_source_untouched(ci_db: Path, tmp_path: Path) -> None:
    """导入不得改写 CI 的库。"""
    before = ci_db.stat().st_mtime_ns
    store = CognitionStore(tmp_path / "a.db")
    ingest_ci(ci_db, store)
    assert ci_db.stat().st_mtime_ns == before


def test_recall_over_ingested_data(ci_db: Path, tmp_path: Path) -> None:
    store = CognitionStore(tmp_path / "a.db")
    ingest_ci(ci_db, store)
    out = store.recall("仓位分层 乘数", budget_tokens=1000, project="cognitive-investor")
    assert any("仓位分层" in i["text"] for i in out["items"])
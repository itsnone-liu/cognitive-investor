"""种下起始认知（阶段 0）。

做两件事：
1. 把用户提供的两条初始认知（宏观大资金运动 / 微观支撑承接）写成**可修订**的框架节点；
2. 把既有 Capital Decision Program 已冻结的研究结论作为"起点证据"入库，
   标注为待检验，不当教条。

这些认识是起点，不是答案。Agent 有权补充、修订甚至推翻，但必须写明理由与依据。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ci.app import build  # noqa: E402

SEED_NODES = [
    dict(
        kind="framework",
        title="宏观：研究大资金运动",
        claim="市场的主要驱动来自大资金的配置与撤离。研究应回答：资金从哪里来、受什么约束、"
              "为什么配置或撤离、怎样作用于市场与板块。国家队/险资/公募/私募/外资/产业资本/"
              "游资/散户是初始分析视角，不是必须保留的最终分类。",
        boundary="这是用户提供的初始认知，作为研究起点而非结论。若发现更好的组织方式"
                 "（如按约束类型而非主体类型划分），可以重构。",
        counter_examples="",
        action_implication="决定研究优先看资金面（两融、ETF 份额、板块资金流、政策口径），"
                           "而不是只看价格形态。",
    ),
    dict(
        kind="framework",
        title="微观：研究支撑与承接",
        claim="个股层面的关键是成本、潜在卖压、买入能力、筹码交换、持续性与失效信号。"
              "支撑不是一个价格位置，而是特定条件下购买能力与出售压力暂时形成的关系。",
        boundary="不能仅凭价格在某条线附近反弹就断言机构在吸筹。需要区分主动吸筹、被动买入、"
                 "卖压减少、短暂托底、派发中的对敲。",
        action_implication="入场判断要看承接是否真实、能否持续，而不是看是否触到某条线。",
    ),
    dict(
        kind="mechanism",
        title="系统的价值在于提高赢家质量，而不是「找到不跌的股票」",
        claim="既有研究（Capital Decision Program，2026-10 冻结）测得：CONFIRM 流后续 BROKEN 率"
              "仍达 58.4%。说明该体系的贡献不在「筛出不跌股票」，而在于提高赢家质量、改善入场、"
              "并用仓位与退出控制错误成本。",
        boundary="结论来自 2018-2026 A 股样本与特定特征族；跨市场或制度大变后需重新验证。",
        counter_examples="",
        action_implication="不要指望单一信号高胜率；把风险管理放在仓位与退出上，"
                           "而不是不断加条件追求「更准」。",
    ),
    dict(
        kind="method",
        title="仓位分层 P3（regime-aware）",
        claim="默认仓位政策为 P3：20% 基座 + T3 跳档 + 盈利跳档 + regime 乘数"
              "（BULL 1.0 / BEAR 0.5 / OTHER 0.75）；UNDERCUT 减半，BROKEN 归零。",
        boundary="参数为当时样本内标定，未做前瞻验证；regime 判定本身可能滞后。",
        action_implication="开仓不是全有全无，而是按分层与市场态缩放。",
    ),
    dict(
        kind="method",
        title="BROKEN 硬退出",
        claim="一旦结构破坏（BROKEN），执行硬退出，不因「再等等」而保留。",
        boundary="硬退出会在假破位时付出代价；这是为控制尾部风险接受的成本。",
        action_implication="持仓出现破位即减/清，不用叙事为亏损找理由。",
    ),
    dict(
        kind="boundary",
        title="吸筹信号不可识别（NO-GO）",
        claim="在现有数据条件下，无法可靠识别「主力吸筹」。ETF 份额变化不等于国家队买入；"
              "成本带反弹不等于机构吸筹；量价形态不等于主体意图。",
        boundary="不是「永远不可能」，而是「用现有数据与当前方法做不到」。"
                 "若获得主体级数据或更好的识别方法，可重新开启。",
        action_implication="禁止把资金主体意图当作已证实事实写进决策依据。",
    ),
    dict(
        kind="boundary",
        title="户数集中度看涨不可用（NO-GO）",
        claim="以股东户数集中推断看涨，在既有检验中未成立。",
        boundary="样本与方法所限。",
        action_implication="不要用它作为独立买入理由。",
    ),
    dict(
        kind="boundary",
        title="REBASE（早期回踩）禁止早入场",
        claim="结构重建早期的回踩信号质量弱，不应据此提前建仓。",
        boundary="",
        action_implication="宁可错过第一波，等结构确认。",
    ),
]

SEED_PROBLEMS = [
    dict(
        title="为什么同样的流动性/政策背景，有些板块得到持续配置，有些没有？",
        statement="观察到：在相近的宏观流动性与政策环境下，板块之间的资金持续性差异巨大。"
                  "有些板块能连续数周获得增量配置，有些只有一两天的脉冲。既有解释停留在"
                  "「资金偏好」「景气度」这类笼统说法，无法给出可检验的区分标准。",
        goal="找出能事前区分「持续配置」与「脉冲」的可观察条件。",
        phenomenon="同一政策口径下板块资金流持续性差异大；脉冲板块往往在 3-5 日内回吐。",
        existing_view="按主体分类（公募/游资/外资）解释，但主体行为不可直接观测。",
        gap="缺少「什么样的约束会让资金必须持续买入」这一层的解释。",
        observable="若找到条件，应能对未参与建模的板块做出事前区分，并改变实际配置决策。",
        priority=3,
    ),
    dict(
        title="为什么一些成本区域出现有效承接，另一些只是短暂停顿？",
        statement="观察到：价格回到成本密集区时，有的形成持续承接并上行，有的只是短暂停顿后"
                  "继续下跌。既有方法用成本带位置+成交量判断，但样本外失效频繁。",
        goal="区分「真承接」与「停顿」的可观察标志。",
        phenomenon="成本带反弹后 5-10 日走势分化明显，且与反弹当日量能关系不稳定。",
        existing_view="成本带 + 放量 = 承接。",
        gap="放量既可能是承接也可能是派发换手，单看量无法区分。",
        observable="应能提出在反弹当日就能观察、且事后可验证的区分指标，并改变入场决策。",
        priority=3,
    ),
    dict(
        title="宏观资金约束怎样转化为板块与个股的购买能力？这条传导链是否必要？",
        statement="既有框架默认「宏观资金→板块→个股」的传导链，但中间环节缺乏证据，"
                  "且宏观数据（社融、两融）存在发布滞后与修订问题。需要检验：这条链是否真的"
                  "提供了超出个股层面信息的增量解释力。",
        goal="判断是否应保留宏观层，还是用更直接的观测替代。",
        phenomenon="宏观指标与板块表现的对应关系在不同时期不稳定；部分时期完全脱钩。",
        existing_view="宏观流动性决定股市资金总量，再分配到板块。",
        gap="有效样本（宏观 episode）极少，日频回归会制造虚假大 N。",
        observable="若传导链成立，应能在宏观变量变化后观察到可预期的板块资金变化；"
                   "若不能，应简化框架。",
        priority=2,
    ),
]


def main() -> int:
    app = build()
    cog = app.cognition

    existing = {n["title"] for n in cog.nodes("active")}
    added_nodes = 0
    for spec in SEED_NODES:
        if spec["title"] in existing:
            continue
        cog.add_node(**spec)
        added_nodes += 1

    open_titles = {p["title"] for p in cog.problems(limit=100)}
    added_problems = 0
    for spec in SEED_PROBLEMS:
        if spec["title"] in open_titles:
            continue
        cog.open_problem(**spec)
        added_problems += 1

    if not cog.world_model():
        cog.set_world_model(
            "截至 2026-11-02：A 股处于 10 月末急跌后的修复反弹阶段（11-02 沪指 3638 点 +1.08%，"
            "两市成交约 1.78 万亿，传媒/AI 应用领涨，银行煤炭等防御板块走弱）。"
            "资金面数据（capital-observer）停留在 2026-09-16，已过期，不能当作当前状态。"
            "本认识待每日更新。",
            as_of="2026-11-02")

    cog.export_markdown()
    print(f"seeded: nodes+{added_nodes}, problems+{added_problems}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
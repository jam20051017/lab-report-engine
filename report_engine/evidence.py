"""证据包：先检索，后写作。

与「先写后查」的区别是根本性的：
- 先写后查：模型凭记忆写，再去文献库找依据，找不到就标红——但错误已经进了正文。
- 先检后写：先把真实文献检索进「证据包」，写作阶段只允许引用包内文献（[E1]、[E2]…），
  包外内容一律不许写。正文里每个外部陈述都必然指向一条可点开的真实题录。

证据包一旦构建完成，写作与审计都以它为唯一外部事实来源。
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from . import config
from .verify import search_literature

# 每个实验范式对应一组「必答议题」。这些议题是报告的论证骨架。
TOPIC_LIBRARY: dict[str, list[dict[str, str]]] = {
    "repeat_dose_tox": [
        {"name": "试验设计依据", "section": "试验目的",
         "query": "repeated dose toxicity study design 28-day rodent",
         "claim": "28 天重复给药毒性试验是支持后续临床给药方案剂量选择的核心非临床研究。"},
        {"name": "NOAEL 判定方法", "section": "结论",
         "query": "no observed adverse effect level determination repeated dose toxicity",
         "claim": "无毒反应剂量的确定需结合剂量-效应关系与靶器官判断，一般取未见生物学意义改变的最高剂量。"},
        {"name": "停药恢复期与可逆性", "section": "讨论",
         "query": "recovery period reversibility repeated dose toxicity study",
         "claim": "设置停药恢复期观察是区分适应性改变与真性毒性损伤的关键设计。"},
        {"name": "组织病理学评价", "section": "讨论",
         "query": "histopathology target organ toxicity evaluation rodent",
         "claim": "组织病理学检查是判定药物毒性靶器官与损伤性质的金标准。"},
        {"name": "脏器系数", "section": "观察与检测指标",
         "query": "organ weight coefficient toxicity study rodent",
         "claim": "脏器系数变化需结合脏器绝对重量与组织病理学结果综合判断。"},
    ],
    "acute_tox": [
        {"name": "急性毒性试验设计", "section": "试验目的",
         "query": "acute toxicity study single dose LD50 determination",
         "claim": "急性毒性试验用于评估单次给药的毒性特征与剂量-反应关系。"},
        {"name": "替代方法", "section": "讨论",
         "query": "3Rs alternative methods acute toxicity testing",
         "claim": "急性毒性评价应遵循替代、减少、优化原则，优先采用已获认可的替代方法。"},
    ],
    "genotoxicity": [
        {"name": "遗传毒性组合试验", "section": "试验设计",
         "query": "genotoxicity test battery Ames micronucleus chromosomal aberration",
         "claim": "遗传毒性评价通常采用细菌回复突变、染色体畸变与微核等组合试验。"},
        {"name": "Ames 试验", "section": "试验步骤",
         "query": "Ames test bacterial reverse mutation assay OECD 471",
         "claim": "细菌回复突变试验是检测基因点突变的标准化方法。"},
    ],
    "safety_pharm": [
        {"name": "安全药理核心组合", "section": "试验目的",
         "query": "safety pharmacology core battery cardiovascular respiratory central nervous system",
         "claim": "安全药理核心组合试验评价受试物对心血管、呼吸与中枢神经系统的影响。"},
        {"name": "hERG 与 QT 间期", "section": "讨论",
         "query": "hERG inhibition QT prolongation cardiac safety",
         "claim": "hERG 通道抑制与 QT 间期延长是评估药物心脏安全性的关键指标。"},
    ],
    "efficacy_invivo": [
        {"name": "药效学评价", "section": "试验目的",
         "query": "pharmacodynamic efficacy evaluation animal model dose-response",
         "claim": "药效学试验通过疾病模型评价受试物的治疗作用与量效关系。"},
    ],
    "cell_assay": [
        {"name": "细胞活力检测", "section": "检测方法",
         "query": "cell viability assay CCK-8 MTT comparison",
         "claim": "CCK-8 与 MTT 法均用于检测细胞活力，前者操作更简便且灵敏度更高。"},
        {"name": "IC50 拟合", "section": "数据处理",
         "query": "IC50 determination nonlinear regression dose-response curve",
         "claim": "半数抑制浓度通常由剂量-反应曲线经非线性回归拟合得到。"},
    ],
    "pharmacokinetics": [
        {"name": "非房室模型参数", "section": "数据处理",
         "query": "non-compartmental analysis pharmacokinetic parameters AUC Cmax",
         "claim": "非房室模型分析是药代动力学参数计算的常用方法，主要参数包括 AUC 与 Cmax。"},
    ],
    "general": [
        {"name": "方法学依据", "section": "材料与方法",
         "query": "experimental methodology reproducibility reporting standard",
         "claim": "实验方法应完整记录关键参数以保证结果的可重复性。"},
    ],
}

# 由原始数据里观察到的具体现象触发的议题
FINDING_TOPICS: list[tuple[tuple[str, ...], dict[str, str]]] = [
    (("alt", "丙氨酸氨基转移酶", "转氨酶"), {
        "name": "转氨酶与肝损伤", "section": "讨论",
        "query": "alanine aminotransferase elevation drug induced liver injury biomarker",
        "claim": "血清丙氨酸氨基转移酶升高是药物性肝损伤常用的敏感指标，其升高幅度常与肝细胞损伤程度相关。",
    }),
    (("ast", "谷草转氨酶"), {
        "name": "AST 的临床意义", "section": "讨论",
        "query": "aspartate aminotransferase liver injury marker",
        "claim": "天冬氨酸氨基转移酶升高需结合丙氨酸氨基转移酶等指标共同判断损伤部位与程度。",
    }),
    (("肝细胞肥大", "肝小叶", "肝细胞"), {
        "name": "肝细胞肥大的机制", "section": "讨论",
        "query": "centrilobular hepatocyte hypertrophy enzyme induction rodent",
        "claim": "肝小叶中心性肝细胞肥大通常提示代谢酶诱导或适应性反应，需结合肝重与酶学指标综合判定其性质。",
    }),
    (("脂肪变性", "脂变"), {
        "name": "肝脂肪变性", "section": "讨论",
        "query": "hepatic steatosis drug induced lipid accumulation mechanism",
        "claim": "肝脂肪变性提示脂质代谢紊乱，其可逆性需通过恢复期观察判定。",
    }),
    (("体重", "摄食"), {
        "name": "体重与摄食量", "section": "观察与检测指标",
        "query": "body weight food consumption toxicity study rat",
        "claim": "体重与摄食量是反映动物整体状态与给药耐受性的常规指标。",
    }),
    (("血液学", "白细胞", "红细胞", "血红蛋白"), {
        "name": "血液学指标", "section": "观察与检测指标",
        "query": "hematology parameters toxicity study interpretation rodent",
        "claim": "血液学指标用于评价受试物对造血系统的影响，需结合骨髓检查综合判断。",
    }),
    (("肌酐", "尿素氮", "肾"), {
        "name": "肾功能的评价", "section": "讨论",
        "query": "serum creatinine blood urea nitrogen renal toxicity biomarker",
        "claim": "血清肌酐与尿素氮是评价肾功能的常用指标，但敏感性有限，需结合组织病理学。",
    }),
    (("微核", "多染红细胞"), {
        "name": "微核试验", "section": "试验步骤",
        "query": "micronucleus test polychromatic erythrocyte OECD 474",
        "claim": "微核试验通过计数多染红细胞微核率评价染色体损伤。",
    }),
    (("细胞活力", "cck-8", "mtt", "ic50"), {
        "name": "细胞活力与 IC50", "section": "检测方法",
        "query": "cell viability CCK-8 MTT assay IC50 determination",
        "claim": "细胞活力检测是体外毒性评价的基础，半数抑制浓度由剂量-反应曲线拟合得到。",
    }),
    (("凋亡", "流式"), {
        "name": "细胞凋亡检测", "section": "检测方法",
        "query": "flow cytometry apoptosis annexin V propidium iodide",
        "claim": "流式细胞术结合膜联蛋白 V 与碘化丙啶双染是检测细胞凋亡的常用方法。",
    }),
]


def plan_topics(profile: dict, bundle: dict) -> list[dict[str, str]]:
    """议题 = 范式必备议题 + 资料中实际观察到的现象触发议题。"""
    topics = [dict(t) for t in TOPIC_LIBRARY.get(profile["id"], TOPIC_LIBRARY["general"])]
    text = (bundle.get("text") or "").lower()
    used = {t["name"] for t in topics}
    for keywords, topic in FINDING_TOPICS:
        if any(k in text for k in keywords) and topic["name"] not in used:
            topics.append(dict(topic))
            used.add(topic["name"])
    return topics


def _pick(hits: list[dict]) -> dict | None:
    """取相关度最高的那篇（OpenAlex 默认按相关度排序，不要自作聪明改成按被引排）。

    按被引次数降序会把「银纳米粒免疫毒性」这种高被引但跑题的论文顶上来，
    摘要是有了，可它跟本试验的 NOAEL 判定毫无关系——证据包一旦跑题，
    后面所有引用都是形式正确、内容错位的。摘要仍然是硬门槛。
    """
    for h in hits:
        if h.get("title") and h.get("abstract"):
            return h
    return None


def _fetch_topic(topic: dict, per_topic: int) -> dict:
    hits = search_literature(topic["query"], per_topic)
    if not hits:
        # 长检索式容易归零，退化为前三个词再试一次
        shorter = " ".join(topic["query"].split()[:3])
        if shorter != topic["query"]:
            hits = search_literature(shorter, per_topic)
    primary = _pick(hits)
    return {
        "topic": topic["name"],
        "section": topic.get("section", "讨论"),
        "claim": topic.get("claim", ""),
        "query": topic["query"],
        "hits": [
            {k: h.get(k, "") for k in ("title", "authors", "journal", "year", "doi", "pmid", "url", "cited_by")}
            for h in hits[:per_topic]
        ],
        "primary": {k: primary.get(k, "") for k in ("title", "authors", "journal", "year", "doi", "pmid", "url", "cited_by")} if primary else None,
        "abstract": (primary or {}).get("abstract", "")[:1600],
        "quote": "",
    }


def gather(profile: dict, bundle: dict, per_topic: int = 3) -> list[dict]:
    """并发检索全部议题，产出带编号的证据包。失败议题保留空占位，绝不编造。"""
    topics = plan_topics(profile, bundle)
    pack: list[dict] = []
    with ThreadPoolExecutor(max_workers=config.VERIFY_WORKERS) as pool:
        futures = {pool.submit(_fetch_topic, t, per_topic): t for t in topics}
        results = {}
        for fut in as_completed(futures):
            t = futures[fut]
            try:
                results[t["name"]] = fut.result()
            except Exception as exc:
                results[t["name"]] = {
                    "topic": t["name"], "section": t.get("section", "讨论"),
                    "claim": t.get("claim", ""), "query": t["query"],
                    "hits": [], "primary": None, "abstract": "",
                    "quote": "", "error": type(exc).__name__,
                }
    for t in topics:
        pack.append(results[t["name"]])

    for i, item in enumerate(pack, 1):
        item["id"] = f"E{i}"
    return pack


def anchor_index(pack: list[dict]) -> dict[str, dict]:
    return {item["id"]: item for item in pack}


def usable(pack: list[dict]) -> list[dict]:
    return [p for p in pack if p.get("primary")]


CITE_RE = re.compile(r"\[(E\d+)\]")


def strip_cites(text: str) -> str:
    return CITE_RE.sub("", text).strip()


def cite_ids(text: str) -> list[str]:
    return CITE_RE.findall(text)

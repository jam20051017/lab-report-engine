"""实验类型判定。

判定策略是「可解释优先」：
1. 规则指纹先打分（办法学术语、动物种属、给药方式、检测指标、样本量特征）
2. 模型只在规则打平时兜底，且必须给出证据句
3. 置信度低于阈值不硬生成，转人工澄清

之所以不直接让模型选，是因为模板选错的代价远高于多问一句。
"""
from __future__ import annotations

import re
from typing import Any

from . import config
from .llm import get_llm

STD_SECTIONS_COMMON = ["摘要", "试验目的", "受试物信息", "试验设计", "结果", "讨论", "结论"]

EXPERIMENT_TYPES: list[dict[str, Any]] = [
    {
        "id": "repeat_dose_tox",
        "name": "重复给药毒性试验",
        "desc": "28 天 / 90 天 / 更长周期连续给药，含恢复期观察",
        "fingerprints": {
            "重复给药": 3, "连续给药": 3, "长期毒性": 2, "28天": 2, "90天": 2,
            "恢复期": 3, "剂量组": 2, "组织病理学": 2, "临床病理": 2, "血液学": 2,
            "NOAEL": 3, "无毒反应剂量": 3, "脏器系数": 2, "灌胃": 2, "解剖": 1,
            "病理检查": 2, "血液生化": 2, "对照组": 1, "给药组": 1,
        },
        "sections": [
            "摘要", "试验目的", "受试物与对照品", "试验动物与饲养管理",
            "剂量设计与分组", "给药方案", "观察与检测指标", "结果", "讨论", "结论",
        ],
        "search_hint": "repeated dose {days}-day toxicity study {species}",
    },
    {
        "id": "acute_tox",
        "name": "急性毒性试验",
        "desc": "单次或 24h 内多次给药，观察 14 天",
        "fingerprints": {
            "急性毒性": 3, "单次给药": 3, "半数致死": 3, "LD50": 3, "最大耐受量": 2,
            "MTD": 2, "14天": 2, "死亡": 1, "毒性反应": 2, "半数致死量": 3,
        },
        "sections": ["摘要", "试验目的", "受试物信息", "试验动物", "剂量设计", "给药与观察", "结果", "讨论", "结论"],
        "search_hint": "single dose acute toxicity {species} LD50",
    },
    {
        "id": "genotoxicity",
        "name": "遗传毒性试验",
        "desc": "Ames / 微核 / 染色体畸变 / hprt 等",
        "fingerprints": {
            "遗传毒性": 3, "致突变": 3, "Ames": 3, "微核": 3, "染色体畸变": 3,
            "hprt": 3, "回复突变": 3, "沙门氏菌": 2, "骨髓": 2, "多染红细胞": 3,
            "基因突变": 2, "致畸": 1,
        },
        "sections": ["摘要", "试验目的", "受试物信息", "试验系统", "试验设计", "试验步骤", "结果", "评价与结论"],
        "search_hint": "genotoxicity {assay} {substance}",
    },
    {
        "id": "safety_pharm",
        "name": "安全药理学试验",
        "desc": "心血管 / 呼吸 / 中枢神经系统影响",
        "fingerprints": {
            "安全药理": 3, "hERG": 3, "QT间期": 3, "心血管系统": 2, "呼吸系统": 2,
            "中枢神经系统": 2, "心率": 1, "血压": 1, "心电图": 2, "膜片钳": 2,
        },
        "sections": ["摘要", "试验目的", "受试物信息", "试验动物", "给药方案", "观测指标", "结果", "结论"],
        "search_hint": "safety pharmacology core battery cardiovascular {substance}",
    },
    {
        "id": "efficacy_invivo",
        "name": "体内药效学试验",
        "desc": "疾病模型给药，观察疗效指标",
        "fingerprints": {
            "药效学": 3, "模型组": 3, "阳性药": 2, "抑瘤率": 3, "耳肿胀": 2,
            "镇痛": 2, "量效关系": 2, "造模": 3, "肿瘤体积": 2, "体重增长": 1,
            "给药组": 1, "空白对照": 1,
        },
        "sections": ["摘要", "试验目的", "受试物信息", "模型建立", "分组与给药", "观测指标", "结果", "讨论", "结论"],
        "search_hint": "{model} model efficacy {substance}",
    },
    {
        "id": "cell_assay",
        "name": "体外细胞试验",
        "desc": "细胞系培养、处理与表型检测",
        "fingerprints": {
            "细胞系": 3, "培养基": 2, "传代": 2, "CCK-8": 3, "MTT": 3, "IC50": 3,
            "流式细胞": 3, "转染": 2, "孵育": 2, "细胞活力": 2, "凋亡": 2,
            "血清": 1, "双抗": 1, "培养皿": 1,
        },
        "sections": ["摘要", "试验目的", "细胞系与培养条件", "处理设计", "检测方法", "结果", "讨论", "结论"],
        "search_hint": "{cell_line} cells {assay} {substance}",
    },
    {
        "id": "pharmacokinetics",
        "name": "药代动力学试验",
        "desc": "血药浓度 - 时间曲线与参数计算",
        "fingerprints": {
            "药代": 3, "血药浓度": 3, "AUC": 3, "Cmax": 3, "T1/2": 2, "半衰期": 2,
            "生物利用度": 3, "LC-MS/MS": 3, "采血点": 2, "血浆": 2, "内标": 1,
            "药时曲线": 3,
        },
        "sections": ["摘要", "试验目的", "受试物信息", "试验动物", "给药与采血", "样品分析", "数据处理", "结果", "结论"],
        "search_hint": "pharmacokinetics {species} {substance} AUC Cmax",
    },
    {
        "id": "general",
        "name": "通用实验报告",
        "desc": "未命中特定范式，按通用科研报告结构生成",
        "fingerprints": {},
        "sections": ["摘要", "试验目的", "材料与方法", "结果", "讨论", "结论"],
        "search_hint": "{topic}",
    },
]

_TYPE_INDEX = {t["id"]: t for t in EXPERIMENT_TYPES}


def get_type(type_id: str) -> dict[str, Any]:
    return _TYPE_INDEX.get(type_id, _TYPE_INDEX["general"])


def _evidence_sentences(text: str, keyword: str, limit: int = 2) -> list[str]:
    out: list[str] = []
    for sent in re.split(r"[。\n；;]", text):
        if keyword in sent:
            s = sent.strip()
            if 4 <= len(s) <= 120:
                out.append(s)
            if len(out) >= limit:
                break
    return out


def _score_types(text: str) -> list[dict]:
    results = []
    for t in EXPERIMENT_TYPES:
        if not t["fingerprints"]:
            continue
        total = sum(t["fingerprints"].values())
        matched = {kw: w for kw, w in t["fingerprints"].items() if kw in text}
        if len(matched) < 2:
            continue
        raw = sum(matched.values())
        conf = min(1.0, raw / (total * 0.45))
        evidence: list[str] = []
        for kw in sorted(matched, key=lambda k: -matched[k])[:3]:
            evidence.extend(_evidence_sentences(text, kw, 1))
        results.append({
            "id": t["id"],
            "name": t["name"],
            "confidence": round(conf, 3),
            "matched": sorted(matched, key=lambda k: -matched[k])[:10],
            "evidence": evidence[:3],
        })
    results.sort(key=lambda r: -r["confidence"])
    return results


# ---- 结构化字段抽取（供模板槽位填充与报告写作复用） ----
# 每个字段配多条候选正则，按顺序匹配，先命中者优先——比堆一条超长正则更可控。
FIELD_PATTERNS: dict[str, list[str]] = {
    "test_article": [
        r"(?:受试物|供试品|样品)(?:名称)?\s*(?:[:：]|为|是)\s*([A-Za-z0-9\u4e00-\u9fa5\-（）()·／/]{2,24})",
        r"(?:受试物|供试品)名称\s*[:：]\s*([^\n，。；]{2,24})",
    ],
    "batch_no": [
        r"(?:生产)?批号\s*(?:[:：]|为)?\s*([A-Za-z0-9\-／/]{4,20})",
    ],
    "route": [
        r"(?:给药途径|给药方式|染毒途径)\s*(?:[:：]|为|是)?\s*(?:经)?\s*([\u4e00-\u9fa5]{2,8})",
        r"经\s*([\u4e00-\u9fa5]{2,6})\s*(?:给药|染毒)",
    ],
    "species": [
        r"((?:SD|Wistar|F344|ICR|KM|C57BL/6|BALB/c|NOD/SCID|B6C3F1|BALB/c-nu|db/db|ob/ob)\s*(?:大鼠|小鼠|兔|犬)?)",
        r"(Beagle\s*犬?|新西兰\s*兔|日本大耳白\s*兔|食蟹猴|豚鼠)",
        r"(SPF\s*级\s*)?(大鼠|小鼠|家兔|犬)",
    ],
    "dose": [
        r"(\d+(?:\.\d+)?\s*(?:[、,，/]\s*\d+(?:\.\d+)?){1,4}\s*(?:mg/kg|g/kg|μg/kg|mg/mL|U/kg))",
        r"(\d+(?:\.\d+)?\s*(?:mg/kg|g/kg|μg/kg|mg/mL|U/kg))",
    ],
    "duration": [
        r"(?:连续给药|给药周期|连续)\s*(?:为)?\s*(\d+\s*(?:天|日|周|个月))",
        r"给药\s*(\d+\s*(?:天|日|周|个月))",
    ],
    "group_size": [
        r"每组\s*(?:雌雄各|各)?\s*(\d+)\s*只",
        r"(\d+)\s*只\s*/\s*组",
    ],
    "recovery": [
        r"恢复期\s*(?:为|时长)?\s*(\d+\s*(?:天|日|周))",
    ],
    "noael": [
        r"NOAEL\s*(?:为|[:：])?\s*(\d+(?:\.\d+)?\s*(?:mg/kg)?)",
        r"无毒反应剂量[^\d]{0,10}(\d+(?:\.\d+)?\s*(?:mg/kg)?)",
    ],
    "cell_line": [
        r"\b(A549|HepG2|Hela|HeLa|MCF-7|RAW264\.7|SH-SY5Y|HK-2|Caco-2|293T|PC12|HUVEC|THP-1|U251|SW480)\b",
    ],
    "appearance": [
        r"性状\s*(?:[:：]|为)\s*([^\n。；]{2,30})",
        r"外观\s*(?:[:：]|为)\s*([^\n。；]{2,30})",
    ],
    "purity": [
        r"纯度\s*(?:[:：]|为)?\s*(\d+(?:\.\d+)?\s*%)",
    ],
    "husbandry": [
        r"饲养条件\s*(?:[:：]|为)\s*([^\n。]{4,80})",
    ],
    "license": [
        r"(?:生产)?许可证号\s*(?:[:：]|为)?\s*([A-Za-z0-9\u4e00-\u9fa5（）()\-]{6,30})",
    ],
}

LIST_FIELDS = {"dose", "species", "duration"}


def _clean_value(val: str) -> str:
    return val.strip(" 　:：为是，,。;；")


def _dedupe(values: list[str]) -> list[str]:
    """去掉被更长值包含的短值，例如 450 mg/kg ⊂ 50、150、450 mg/kg。"""
    uniq = list(dict.fromkeys(values))
    out = []
    for v in uniq:
        if any(v != o and v in o for o in uniq):
            continue
        out.append(v)
    return out


def extract_fields(bundle: dict) -> dict[str, Any]:
    text = bundle["text"]
    fields: dict[str, Any] = {}
    for name, patterns in FIELD_PATTERNS.items():
        hits: list[str] = []
        for pattern in patterns:
            for m in re.finditer(pattern, text, flags=re.IGNORECASE):
                val = _clean_value(m.group(1) if m.groups() else m.group(0))
                if val and val not in hits:
                    hits.append(val)
            if hits:
                break  # 命中即停，避免后续弱规则引入噪声
        if not hits:
            continue
        if name in LIST_FIELDS:
            hits = _dedupe(hits)
            fields[name] = hits[0] if len(hits) == 1 else hits
        else:
            fields[name] = hits[0]
    return fields


FIELD_LABELS = {
    "test_article": "受试物名称",
    "batch_no": "批号",
    "route": "给药途径",
    "species": "动物种属品系",
    "dose": "剂量设置",
    "duration": "给药周期",
    "group_size": "每组动物数",
    "recovery": "恢复期",
    "noael": "NOAEL",
    "cell_line": "细胞系",
    "appearance": "性状",
    "purity": "纯度",
    "husbandry": "饲养条件",
    "license": "生产许可证号",
}

_LLM_SYS = (
    "你是药理毒理学实验报告的资深审阅人。"
    "只根据给定资料判断实验类型，不要臆测。"
    "若资料不足以判断，confidence 给出低值。"
)


def classify(bundle: dict) -> dict[str, Any]:
    """返回 {type_id, type_name, confidence, matched, evidence, alternatives, needs_clarification, fields, method}"""
    text = bundle["text"]
    scored = _score_types(text)
    fields = extract_fields(bundle)
    llm = get_llm()

    chosen = scored[0] if scored else {"id": "general", "name": "通用实验报告", "confidence": 0.0, "matched": [], "evidence": []}
    method = "rule"

    # 规则打平或全部未命中时，才请模型兜底
    ambiguous = (not scored) or (len(scored) > 1 and scored[0]["confidence"] - scored[1]["confidence"] < 0.12)
    if llm.available and ambiguous:
        catalog = "\n".join(f"- {t['id']}: {t['name']}（{t['desc']}）" for t in EXPERIMENT_TYPES)
        prompt = (
            f"可选实验类型：\n{catalog}\n\n资料正文（截断）：\n{text[:6000]}\n\n"
            '返回 JSON：{"type_id":"...","confidence":0到1,"evidence":["原文依据句"],"reason":"一句话理由"}'
        )
        data = llm.json_call(_LLM_SYS, prompt, max_tokens=600)
        if isinstance(data, dict) and data.get("type_id") in _TYPE_INDEX:
            t = _TYPE_INDEX[data["type_id"]]
            chosen = {
                "id": t["id"],
                "name": t["name"],
                "confidence": float(data.get("confidence") or 0.5),
                "matched": chosen.get("matched", []),
                "evidence": [str(e) for e in (data.get("evidence") or [])][:3] or chosen.get("evidence", []),
            }
            method = "rule+llm"

    chosen["needs_clarification"] = chosen["confidence"] < config.CLASSIFY_MIN_CONFIDENCE
    chosen["alternatives"] = [s for s in scored[1:4]]
    chosen["fields"] = fields
    chosen["method"] = method
    chosen["desc"] = get_type(chosen["id"])["desc"]
    return chosen

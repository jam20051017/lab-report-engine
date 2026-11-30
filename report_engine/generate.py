"""报告正文生成。

写作阶段的外部事实来源被严格限定为「证据包」（evidence.py）。
规则只有两条：
  1. 本试验的事实与数值 → 只能来自上传的原始资料
  2. 任何外部陈述 → 必须挂证据包里的锚点 [E1]…，包外文献一律不许引

写不出来就留【待补充】，不留无依据的漂亮话。
"""
from __future__ import annotations

import re
from typing import Any

from .classify import FIELD_LABELS, get_type
from .llm import get_llm

SECTION_RECIPES: dict[str, dict[str, list[str]]] = {
    "摘要": {"kw": ["目的", "方法", "结果", "结论"], "fields": ["test_article"]},
    "试验目的": {"kw": ["目的", "旨在", "评价", "考察", "研究"], "fields": []},
    "受试物信息": {"kw": ["受试物", "供试品", "批号", "纯度", "性状"], "fields": ["test_article", "batch_no"]},
    "受试物与对照品": {"kw": ["受试物", "供试品", "批号", "对照品", "溶媒", "纯度"], "fields": ["test_article", "batch_no"]},
    "试验动物": {"kw": ["动物", "种属", "品系", "周龄", "体重", "饲养"], "fields": ["species"]},
    "试验动物与饲养管理": {"kw": ["动物", "种属", "品系", "周龄", "体重", "饲养", "环境", "许可证"], "fields": ["species"]},
    "剂量设计与分组": {"kw": ["剂量", "分组", "每组", "对照组", "低剂量", "中剂量", "高剂量"], "fields": ["dose", "group_size"]},
    "给药方案": {"kw": ["给药", "途径", "灌胃", "腹腔", "静脉", "次/日", "连续"], "fields": ["route", "duration"]},
    "给药与观察": {"kw": ["给药", "观察", "记录", "死亡"], "fields": ["route", "duration"]},
    "试验设计": {"kw": ["设计", "分组", "剂量", "对照"], "fields": ["dose", "group_size"]},
    "观察与检测指标": {"kw": ["指标", "观察", "检测", "测定", "称重", "采血", "病理"], "fields": []},
    "检测方法": {"kw": ["方法", "检测", "试剂", "仪器", "步骤", "孵育"], "fields": []},
    "试验步骤": {"kw": ["步骤", "操作", "处理", "孵育", "培养"], "fields": []},
    "数据处理": {"kw": ["统计", "处理", "分析", "计算", "拟合"], "fields": []},
    "材料与方法": {"kw": ["材料", "方法", "试剂", "仪器"], "fields": []},
    "结果": {"kw": ["结果", "升高", "降低", "显著", "未见", "增加", "减少", "差异"], "fields": ["noael", "recovery"]},
    "讨论": {"kw": [], "fields": []},
    "结论": {"kw": ["在本试验条件下", "综上", "结论", "认为", "因此", "提示"], "fields": ["noael"]},
    "评价与结论": {"kw": ["在本试验条件下", "综上", "结论", "评价", "阳性", "阴性"], "fields": []},
}

FALLBACK_NOTE = "【待补充：本节在原始资料与证据包中均无可用依据，系统留空而非编造】"


def _sentences(bundle: dict) -> list[str]:
    out: list[str] = []
    for block in bundle["blocks"]:
        if block["type"] == "table":
            out.append("[数据表] " + block["text"][:400].replace("\n", "；"))
            continue
        if block.get("heading"):
            continue  # 标题不是句子，混进来只会产出「资料中相关记载：四、剂量设计」这类垃圾
        for s in re.split(r"[。；]\s*", block["text"]):
            s = s.strip(" ，、\t")
            if 8 <= len(s) <= 200:
                out.append(s)
    return out


def _pick(sents: list[str], keywords: list[str], limit: int = 4) -> list[str]:
    scored = []
    for s in sents:
        hits = sum(1 for k in keywords if k in s)
        if hits:
            scored.append((hits, len(s), s))
    scored.sort(key=lambda x: (-x[0], x[1]))
    picked: list[str] = []
    for _, _, s in scored:
        if all(s not in p and p not in s for p in picked):
            picked.append(s)
        if len(picked) >= limit:
            break
    return picked


def _field_line(fields: dict, keys: list[str]) -> str:
    parts = []
    for k in keys:
        if k not in fields:
            continue
        v = fields[k]
        v = "、".join(v) if isinstance(v, list) else str(v)
        parts.append(f"{FIELD_LABELS.get(k, k)}为{v}")
    return "，".join(parts)


def _data_body(name: str, bundle: dict, fields: dict, sents: list[str]) -> str:
    """只写来自原始资料的内容，一句外部表述都不掺。"""
    recipe = SECTION_RECIPES.get(name, {"kw": [name], "fields": []})
    picked = _pick(sents, recipe["kw"], limit=4)
    field_line = _field_line(fields, recipe["fields"])

    if name in ("摘要", "结论", "评价与结论"):
        body = []
        if field_line and (name == "摘要" or not picked):
            body.append(f"本试验{field_line}。")
        if picked:
            body.append("；".join(picked[:3]) + "。")
        return "".join(body)

    chunks = []
    if field_line:
        chunks.append(f"{field_line}。")
    if picked:
        chunks.append("；".join(picked) + "。")
    return "".join(chunks)


def _topic_claims(name: str, pack: list[dict] | None) -> str:
    """本节对应的、已被检索到的外部议题陈述，每条都带锚点。

    锚点必须落在句号之内。「……金标准。[E4]」这种写法，标记会被断句切到下一句去，
    结果就是 A 句的文献挂到了 B 句头上——引用错位比没有引用更危险。
    """
    if not pack:
        return ""
    out = []
    for item in pack:
        if item.get("section") != name:
            continue
        if not item.get("claim") or not item.get("primary"):
            continue
        sentence = item["claim"].rstrip("。； ")
        out.append(f"{sentence}[{item['id']}]。")
    return "".join(out)


_LLM_SYS = (
    "你是药理毒理学研究报告的撰写专家，熟悉 NMPA/FDA/OECD 的报告体例。"
    "绝对铁律：外部论述只能引用我给你的「证据包」编号，且必须写成 [E1] 这种形式；"
    "证据包里没有的内容，一个字都不许写。本试验事实与数值只能来自资料原文。"
    "宁可将某节写短或写【待补充：xxx】，也不许用通用套话填充。"
)


def _llm_grounded(
    order: list[str], pack: list[dict], bundle_text: str, type_name: str, max_chars: int
) -> dict[str, str]:
    llm = get_llm()
    if not llm.available:
        return {}

    usable = [p for p in pack if p.get("primary")]
    if not usable:
        return {}

    pack_text = "\n".join(
        f"[{p['id']}] 议题：{p['topic']}\n题名：{p['primary'].get('title', '')}\n"
        f"来源：{p['primary'].get('journal', '')} {p['primary'].get('year', '')} "
        f"DOI：{p['primary'].get('doi', '')}\n摘要：{p['abstract'][:900]}"
        for p in usable
    )
    outline = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(order))
    prompt = (
        f"实验类型：{type_name}\n\n"
        f"=== 资料原文（本试验事实与数值的唯一来源）===\n{bundle_text[:max_chars]}\n\n"
        f"=== 证据包（外部论述的唯一来源）===\n{pack_text}\n\n"
        f"请按以下章节撰写：\n{outline}\n\n"
        "要求：每处外部论述后紧跟 [E1] 这样的锚点；本试验数据句不加锚点；"
        "每节 100-300 字。\n"
        '严格返回 JSON：{"章节名": "正文"}'
    )
    data = llm.json_call(_LLM_SYS, prompt, max_tokens=4000)
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for name in order:
        val = data.get(name)
        if isinstance(val, str) and val.strip():
            out[name] = val.strip()
    return out


def write_report(
    profile: dict,
    bundle: dict,
    template_sections: list[str] | None = None,
    pack: list[dict] | None = None,
    max_chars: int = 12000,
) -> dict[str, Any]:
    """返回 {sections, mode, order, type_name}"""
    t = get_type(profile["id"])
    order = list(template_sections or t["sections"])
    fields = profile.get("fields", {})
    sents = _sentences(bundle)
    sections: dict[str, str] = {}
    mode = "grounded-deterministic"

    if pack:
        llm_out = _llm_grounded(order, pack, bundle["text"], t["name"], max_chars)
        if llm_out:
            sections.update(llm_out)
            mode = "grounded-llm"

    for name in order:
        if sections.get(name):
            continue
        body = _data_body(name, bundle, fields, sents)
        body += _topic_claims(name, pack)
        sections[name] = body or FALLBACK_NOTE

    return {"sections": sections, "mode": mode, "order": order, "type_name": t["name"]}


def render_markdown(title: str, sections: dict[str, str], order: list[str] | None = None) -> str:
    order = order or list(sections)
    lines = [f"# {title}", ""]
    for name in order:
        lines.append(f"## {name}")
        lines.append(sections.get(name, ""))
        lines.append("")
    return "\n".join(lines)

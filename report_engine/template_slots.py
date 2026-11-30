"""Word 模板的标黄区域槽位化与回填。

为什么需要「槽位化」这一步，而不是每次直接盖着标黄段落写？

因为 Word 里一段标黄文字经常被拆成十几个 run（换过格式、拼写检查、多作者编辑、
不同输入法），直接按 run 匹配必然漏字错位。正确做法是：
  一次性把每个标黄段整体折叠成一个 {{Sxx}} 占位符（保留首个 run 的格式），
  同时产出槽位清单（编号、原始提示文字、上下文位置）。
之后填充就退化为「填空题」——可校验、可回填、可 diff、缺什么一目了然。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.text import WD_COLOR_INDEX
from docx.oxml.ns import qn

PLACEHOLDER_RE = re.compile(r"\{\{(S\d+)\}\}")


def _is_highlighted(run) -> bool:
    try:
        hl = run.font.highlight_color
    except Exception:
        return False
    if hl is None:
        return False
    return hl != WD_COLOR_INDEX.AUTO


def _iter_paragraphs(doc):
    """遍历正文与表格中的全部段落，附带位置描述。"""
    for i, p in enumerate(doc.paragraphs):
        yield p, f"正文第{i + 1}段"
    for ti, table in enumerate(doc.tables):
        for ri, row in enumerate(table.rows):
            for ci, cell in enumerate(row.cells):
                for p in cell.paragraphs:
                    yield p, f"表{ti + 1}第{ri + 1}行第{ci + 1}列"


def _collect_spans(paragraph) -> list[dict]:
    """把连续标黄的 run 合并为一个 span。

    规则：run 被标黄则归入当前 span；未被标黄但内容为纯空白，且前后都是标黄，
    视为 span 内部的分隔（常见于中文与英文混排、拼写检查插入）。
    """
    spans: list[dict] = []
    current: list | None = None
    gap: list = []

    for run in paragraph.runs:
        if _is_highlighted(run):
            if current is None:
                current = [run]
            else:
                current.extend(gap)
                current.append(run)
            gap = []
        else:
            if current is not None:
                if run.text.strip() == "":
                    gap.append(run)
                    continue
                spans.append({"runs": current})
                current = None
                gap = []
    if current is not None:
        spans.append({"runs": current})
    return spans


def slotize(src: str | Path, out: str | Path) -> dict[str, Any]:
    """把模板中的标黄区域替换为 {{Sxx}}，输出槽位化模板与槽位清单。"""
    doc = Document(str(src))
    slots: list[dict] = []
    seq = 0

    for paragraph, location in _iter_paragraphs(doc):
        spans = _collect_spans(paragraph)
        if not spans:
            continue
        full = paragraph.text
        for span in spans:
            runs = span["runs"]
            raw = "".join(r.text for r in runs)
            if not raw.strip():
                continue
            seq += 1
            slot_id = f"S{seq:02d}"
            # 首个 run 承载占位符并保留其格式；其余 run 清空
            runs[0].text = "{{" + slot_id + "}}"
            try:
                runs[0].font.highlight_color = None
            except Exception:
                pass
            for r in runs[1:]:
                r.text = ""
                try:
                    r.font.highlight_color = None
                except Exception:
                    pass
            slots.append({
                "id": slot_id,
                "label": raw.strip(),
                "location": location,
                "context": full[:160],
                "max_chars": max(12, len(raw.strip()) * 3),
            })

    out_path = Path(out)
    doc.save(str(out_path))

    remaining = _count_highlights(Document(str(out_path)))
    return {
        "slot_template": str(out_path),
        "slots": slots,
        "count": len(slots),
        "leftover_highlights": remaining,
    }


def _count_highlights(doc) -> int:
    n = 0
    for p, _ in _iter_paragraphs(doc):
        for r in p.runs:
            if _is_highlighted(r) and r.text.strip():
                n += 1
    return n


def _replace_in_paragraph(paragraph, mapping: dict[str, str]) -> int:
    """优先按 run 原位替换；跨 run 的占位符做段落级重建。"""
    replaced = 0
    for run in paragraph.runs:
        if "{{" not in run.text:
            continue
        new_text, n = PLACEHOLDER_RE.subn(lambda m: mapping.get(m.group(1), m.group(0)), run.text)
        if n:
            run.text = new_text
            replaced += n

    joined = "".join(r.text for r in paragraph.runs)
    if "{{" in joined and PLACEHOLDER_RE.search(joined):
        # 占位符被拆散，整段重建（保留首 run 格式）
        rebuilt = PLACEHOLDER_RE.sub(lambda m: mapping.get(m.group(1), m.group(0)), joined)
        if paragraph.runs:
            paragraph.runs[0].text = rebuilt
            for r in paragraph.runs[1:]:
                r.text = ""
            replaced += 1
    return replaced


def fill(slot_template: str | Path, values: dict[str, str], out: str | Path) -> dict[str, Any]:
    """按槽位清单回填，产出成品 docx，并报告未填项。"""
    doc = Document(str(slot_template))
    for paragraph, _ in _iter_paragraphs(doc):
        _replace_in_paragraph(paragraph, values)
    doc.save(str(out))

    text = "\n".join(p.text for p in Document(str(out)).paragraphs)
    missing = sorted(set(PLACEHOLDER_RE.findall(text)))
    return {
        "output": str(out),
        "filled": len(values) - len(missing),
        "missing": missing,
        "unresolved_placeholders": [f"{{{{{m}}}}}" for m in missing],
    }


def doc_to_text(path: str | Path) -> str:
    """导出纯文本，用于前端预览与论断抽取。"""
    doc = Document(str(path))
    parts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def append_paragraphs(path: str | Path, heading: str, lines: list[str]) -> None:
    """在 Word 末尾追加一段内容（用于参考文献表）。

    模板里通常没有参考文献的位置，但报告必须自带题录——
    否则读者拿着正文里的 [3] 无处可查，严格性就落空了。
    """
    doc = Document(str(path))
    doc.add_paragraph("")
    doc.add_heading(heading, level=1)
    for line in lines:
        p = doc.add_paragraph(line)
        p.paragraph_format.space_after = 0
    doc.save(str(path))


# ---- 槽位取值建议 ----
# 值可以是单个字段名，也可以是元组（一个槽位需要拼多个字段，例如「性状、纯度」）
_LABEL_TO_FIELD: list[tuple[tuple[str, ...], str | tuple[str, ...]]] = [
    (("受试物", "供试品", "样品名称", "化合物名称"), "test_article"),
    (("批号", "生产批"), "batch_no"),
    (("给药途径", "给药方式", "染毒途径", "给药方法"), "route"),
    (("种属", "品系", "动物品种", "实验动物"), "species"),
    (("剂量", "分组", "剂量组", "给药剂量"), "dose"),
    (("给药周期", "试验周期", "连续给药", "给药期限"), "duration"),
    (("每组", "动物数", "样本量", "例数"), "group_size"),
    (("恢复期",), "recovery"),
    (("noael", "无毒反应", "无可见有害"), "noael"),
    (("细胞系", "细胞株"), "cell_line"),
    (("性状", "外观", "纯度", "含量"), ("appearance", "purity")),
    (("饲养条件", "许可证", "屏障环境"), ("husbandry", "license")),
]

# 标黄文字是「要写一段话」而不是「要填一个值」时，优先用对应章节的正文。
_GENERATIVE_HINTS: list[tuple[tuple[str, ...], str]] = [
    (("摘要",), "摘要"),
    (("结论", "评价"), "结论"),
    (("讨论",), "讨论"),
    (("结果", "发现", "所见", "病理改变"), "结果"),
    (("目的",), "试验目的"),
]

# 需要生成而非抽取的槽位
GENERATIVE_SLOT_HINTS = ("摘要", "结论", "结果", "主要发现", "讨论", "评价", "综合分析", "病理", "建议")


def _split_multi(value: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[、,，/]", value) if p.strip()]
    return parts if len(parts) > 1 else [value]


def suggest_values(
    slots: list[dict],
    fields: dict[str, Any],
    draft_sections: dict[str, str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """把资料里抽到的字段映射到槽位。

    返回 (values, pending)。pending 里的槽位需要模型生成或人工补录——
    原型阶段宁可在报告里留下显式待补标记，也不编一个数字。
    """
    values: dict[str, str] = {}
    pending: list[str] = []
    draft_sections = draft_sections or {}
    section_names = list(draft_sections)

    # 同名的标黄槽位往往要按顺序分填不同值（例如表格里逐行的剂量）
    groups: dict[str, list[str]] = {}
    for slot in slots:
        groups.setdefault(slot["label"], []).append(slot["id"])

    for slot in slots:
        label = slot["label"]
        low = label.lower()

        # 1) 先判断这是不是「写一段话」的槽位
        section_hit = None
        for keywords, target in _GENERATIVE_HINTS:
            if any(k in low for k in keywords):
                section_hit = target
                break
        if section_hit:
            body = draft_sections.get(section_hit)
            if not body:
                body = next(
                    (draft_sections[n] for n in section_names if section_hit in n or n in section_hit),
                    None,
                )
            if body:
                values[slot["id"]] = body
                continue

        # 2) 再按关键词找字段，取匹配关键字最长的那一个（避免「剂量-效应关系」误判成剂量字段）
        best_field, best_len = None, 0
        for keywords, field in _LABEL_TO_FIELD:
            names = (field,) if isinstance(field, str) else field
            if not any(n in fields for n in names):
                continue
            for k in keywords:
                if k.lower() in low and len(k) > best_len:
                    best_field, best_len = names, len(k)
        if best_field:
            group = groups.get(label, [slot["id"]])
            idx = group.index(slot["id"]) if slot["id"] in group else 0

            # 一个槽位可能对应多个字段（如「性状、纯度」），按顺序拼接；
            # 若某个字段的内容已被另一个字段覆盖（纯度⊂性状），就不要重复拼一遍
            pieces: list[str] = []
            for name in best_field:
                if name not in fields:
                    continue
                v = fields[name]
                pieces.append("、".join(v) if isinstance(v, list) else str(v))
            pieces = [p for p in pieces if not any(p != o and p in o for o in pieces)]
            if not pieces:
                pending.append(slot["id"])
                continue

            parts: list[str] = []
            for piece in pieces:
                parts.extend(_split_multi(piece))

            if len(group) > 1 and len(parts) >= len(group):
                values[slot["id"]] = parts[idx]
            elif len(group) > 1:
                values[slot["id"]] = parts[idx % len(parts)]
            else:
                values[slot["id"]] = "；".join(pieces)
            continue

        # 3) 退到章节名直接匹配
        matched = next((n for n in section_names if n in label or label in n), None)
        if matched and draft_sections.get(matched):
            values[slot["id"]] = draft_sections[matched]
            continue

        pending.append(slot["id"])

    return values, pending

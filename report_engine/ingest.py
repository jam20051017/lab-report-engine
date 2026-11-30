"""资料解析：把上传的文件统一成可用的文本块。

不做过度结构化——实验资料的格式千变万化，硬套 schema 只会适得其反。
这里只保留「段落 / 表格」两种块，附带来源文件名，方便后续引用定位。
"""
from __future__ import annotations

import csv
import io
import re
from pathlib import Path

SUPPORTED = {".docx", ".pdf", ".txt", ".md", ".csv", ".tsv", ".json"}


def _read_docx(path: Path) -> list[dict]:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(str(path))
    blocks: list[dict] = []
    body = doc.element.body
    for child in body.iterchildren():
        tag = child.tag.split("}")[-1]
        if tag == "p":
            text = Paragraph(child, doc).text.strip()
            if text:
                style = Paragraph(child, doc).style
                blocks.append({
                    "type": "para",
                    "text": text,
                    "heading": bool(style is not None and style.name and style.name.lower().startswith("heading")),
                    "source": path.name,
                })
        elif tag == "tbl":
            rows = []
            for row in Table(child, doc).rows:
                cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                if any(cells):
                    rows.append(cells)
            if rows:
                blocks.append({
                    "type": "table",
                    "rows": rows,
                    "text": "\n".join(" | ".join(r) for r in rows),
                    "source": path.name,
                })
    return blocks


def _read_pdf(path: Path) -> list[dict]:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    blocks: list[dict] = []
    for i, page in enumerate(reader.pages):
        text = (page.extract_text() or "").strip()
        if not text:
            continue
        for para in re.split(r"\n{2,}|\r\n{2,}", text):
            para = para.strip()
            if len(para) >= 2:
                blocks.append({
                    "type": "para",
                    "text": para,
                    "heading": False,
                    "source": f"{path.name}#p{i + 1}",
                })
    return blocks


def _read_text(path: Path) -> list[dict]:
    raw = path.read_text(encoding="utf-8", errors="ignore")
    if path.suffix.lower() in (".csv", ".tsv"):
        delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
        rows = [r for r in csv.reader(io.StringIO(raw), delimiter=delimiter) if any(x.strip() for x in r)]
        if rows:
            return [{
                "type": "table",
                "rows": rows,
                "text": "\n".join(" | ".join(r) for r in rows),
                "source": path.name,
            }]
    return [
        {"type": "para", "text": p.strip(), "heading": False, "source": path.name}
        for p in re.split(r"\n\s*\n", raw)
        if p.strip()
    ]


def load_document(path: str | Path) -> dict:
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix not in SUPPORTED:
        raise ValueError(f"暂不支持的文件类型: {suffix}")
    if suffix == ".docx":
        blocks = _read_docx(p)
    elif suffix == ".pdf":
        blocks = _read_pdf(p)
    else:
        blocks = _read_text(p)
    return {"name": p.name, "path": str(p), "kind": suffix.lstrip("."), "blocks": blocks}


def build_bundle(docs: list[dict]) -> dict:
    """合并多份资料，产出统一的检索文本与索引。"""
    all_blocks: list[dict] = []
    for doc in docs:
        for b in doc["blocks"]:
            b["doc"] = doc["name"]
            all_blocks.append(b)
    text = "\n".join(b["text"] for b in all_blocks)
    return {
        "docs": [d["name"] for d in docs],
        "blocks": all_blocks,
        "text": text,
        "chars": len(text),
        "tables": [b for b in all_blocks if b["type"] == "table"],
    }


def guess_title(bundle: dict) -> str:
    """标题猜测：优先取最像标题的短段落。"""
    for b in bundle["blocks"][:12]:
        t = b["text"].strip()
        if b.get("heading") and 6 <= len(t) <= 60:
            return t
    for b in bundle["blocks"][:8]:
        t = b["text"].strip()
        if 6 <= len(t) <= 50 and not t.endswith("。"):
            return t
    return "实验报告"

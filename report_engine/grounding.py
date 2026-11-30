"""锚定审计：报告里每句话都必须有出处，否则不许留在正文里。

三类句子，三种待遇：
  data        与本试验原始数据一致 → 保留，标注「原始数据」
  cited       带 [En] 锚点且锚点可核验 → 保留，正文标序号并进参考文献
  ungrounded  既非数据也无可核验文献 → 直接删除

「可核验」是确定性判定，不看模型脸色：
  1. 锚点必须存在于证据包（不许凭空引用）
  2. 文献必须有 DOI 或 PMID，且能被 Crossref / OpenAlex 解析
  3. 若附有引文，必须是摘要原文的子串（防编造引文）

审计必须在「重新编号之前」做——一旦 [E3] 变成 [3]，就再也分不清
这是文献锚点还是正文里的普通方括号了。
"""
from __future__ import annotations

import re
from typing import Any

from .evidence import CITE_RE, cite_ids
from .verify import NUM_RE, _source_overlap, validate_doi, validate_pmid

SKIP_SECTIONS = {"参考文献"}
NUM_CITE_RE = re.compile(r"\[(\d+)\]")


def _norm(text: str) -> str:
    return re.sub(r"[\W_]+", "", (text or "").lower())


def collect_values(fields: dict | None) -> set[str]:
    """资料里抽到的结构化字段值。用它们判断「这句话是不是在陈述本试验事实」。"""
    out: set[str] = set()
    for v in (fields or {}).values():
        for item in (v if isinstance(v, list) else [v]):
            s = str(item).strip()
            if len(s) >= 3:
                out.add(s)
    return out


def split_sentences(body: str) -> list[str]:
    parts = re.split(r"(?<=[。；!?])", body or "")
    return [p.strip() for p in parts if p.strip()]


def _num_in(num: str, text: str) -> bool:
    """数值是否独立出现在文本中。

    不能用 `num in text`：单个数字 "5" 会是 "50"、"150" 的子串，
    于是任何带 "5 mg" 的句子都会被判成「数据可溯源」，这是会产生假安全感的。
    """
    if not num:
        return False
    return re.search(rf"(?<![\d.]){re.escape(num)}(?![\d.])", text) is not None


def classify(sentence: str, bundle_text: str, known_values: set[str] | None = None) -> str:
    if CITE_RE.search(sentence):
        return "cited"
    if re.fullmatch(r"[【\[][^】\]]{0,200}[】\]]", sentence.strip()):
        return "note"                       # 待补充提示，不是论断
    for val in (known_values or ()):        # 「动物种属品系为 SD 大鼠」这类字段拼句
        if val in sentence:
            return "data"
    if bundle_text:
        if _source_overlap(sentence, bundle_text) >= 0.55:
            return "data"
        nums = NUM_RE.findall(sentence)
        if nums and all(_num_in(n, bundle_text) for n in nums):
            return "data"
    return "ungrounded"


def validate_quote(quote: str, abstract: str) -> bool:
    q, a = _norm(quote), _norm(abstract)
    if not q or not a:
        return False
    return q[:120] in a


def check_anchor(eid: str, pack_index: dict[str, dict]) -> dict:
    """锚点可核验性检查。返回 {ok, reason, ref}"""
    item = pack_index.get(eid)
    if not item:
        return {"ok": False, "reason": f"证据包中不存在 {eid}（疑似凭空引用）"}
    primary = item.get("primary")
    if not primary:
        return {"ok": False, "reason": f"{eid} 未检索到可用的文献"}

    doi = (primary.get("doi") or "").strip()
    pmid = (primary.get("pmid") or "").strip()
    meta = None
    ident = ""
    if doi:
        meta, ident = validate_doi(doi), f"DOI {doi}"
    elif pmid:
        meta, ident = validate_pmid(pmid), f"PMID {pmid}"
    if not meta:
        return {
            "ok": False,
            "reason": f"无法在 Crossref/OpenAlex 解析 {ident or '该文献'}，不能确认真实存在",
            "ref": primary,
        }

    if item.get("quote") and item.get("abstract"):
        if not validate_quote(item["quote"], item["abstract"]):
            return {
                "ok": False,
                "reason": f"{eid} 的引文不是该文摘要原文，判定为编造引文",
                "ref": primary,
            }

    return {"ok": True, "reason": f"{ident} 已解析", "ref": primary}


def clean_sections(
    sections: dict[str, str],
    order: list[str],
    bundle_text: str,
    known_values: set[str] | None = None,
) -> tuple[dict, list[dict]]:
    """删除无依据句子。这是「严格」二字唯一诚实的实现方式。"""
    cleaned: dict[str, str] = {}
    removed: list[dict] = []
    for name in order:
        body = sections.get(name, "")
        if not body or name in SKIP_SECTIONS:
            cleaned[name] = body
            continue
        kept: list[str] = []
        for sent in split_sentences(body):
            if classify(sent, bundle_text, known_values) == "ungrounded":
                removed.append({"section": name, "text": sent})
            else:
                kept.append(sent)
        cleaned[name] = "".join(kept)
    return cleaned, removed


def _authors_short(authors: str) -> str:
    parts = [a.strip() for a in (authors or "").split(",") if a.strip()]
    if not parts:
        return ""
    if len(parts) > 3:
        return ", ".join(parts[:3]) + ", et al"
    return ", ".join(parts)


def finalize(
    sections: dict[str, str],
    order: list[str],
    pack: list[dict],
    bundle_text: str,
    known_values: set[str] | None = None,
) -> dict:
    """清洗 → 审计 → 编号 → 参考文献。返回最终正文与溯源索引。"""
    pack_index = {p["id"]: p for p in pack}
    cleaned, removed = clean_sections(sections, order, bundle_text, known_values)

    # 按首次出现顺序给锚点编号
    number_of: dict[str, int] = {}
    for name in order:
        for eid in cite_ids(cleaned.get(name, "")):
            if eid not in number_of:
                number_of[eid] = len(number_of) + 1

    # 逐句审计（此时正文里还是 [E3] 形态，锚点可辨识）
    claims: list[dict] = []
    anchor_checks: dict[str, dict] = {}
    idx = 0
    for name in order:
        if name in SKIP_SECTIONS:
            continue
        for sent in split_sentences(cleaned.get(name, "")):
            kind = classify(sent, bundle_text, known_values)
            if kind == "note":
                continue
            idx += 1

            if kind == "cited":
                ok, reasons = True, []
                for eid in cite_ids(sent):
                    if eid not in anchor_checks:
                        anchor_checks[eid] = check_anchor(eid, pack_index)
                    chk = anchor_checks[eid]
                    if not chk["ok"]:
                        ok = False
                        reasons.append(chk["reason"])
                status = "cited_ok" if ok else "cited_invalid"
                note = "文献真实存在且可解析" if ok else "；".join(dict.fromkeys(reasons))
            elif kind == "data":
                nums = list(dict.fromkeys(NUM_RE.findall(sent)))
                missing = [n for n in nums if not _num_in(n, bundle_text)]
                status = "data_ok" if not missing else "data_mismatch"
                note = (
                    f"{len(nums)} 项数值与原始资料一致" if not missing
                    else "以下数值在原始资料中找不到：" + "、".join(missing[:5])
                )
            else:
                status, note = "ungrounded", "既无原始数据依据也无可核验文献锚点"

            claims.append({
                "id": f"C{idx:03d}",
                "section": name,
                "text": CITE_RE.sub(lambda m: f"[{number_of.get(m.group(1), '?')}]", sent),
                "kind": kind,
                "status": status,
                "note": note,
            })

    # 输出正文：锚点换成顺号
    final: dict[str, str] = {}
    for name in order:
        final[name] = CITE_RE.sub(
            lambda m: f"[{number_of.get(m.group(1), '?')}]", cleaned.get(name, "")
        )

    # 参考文献（只列正文实际引用到的，且标注是否可解析）
    refs: list[dict] = []
    for eid, num in sorted(number_of.items(), key=lambda kv: kv[1]):
        item = pack_index.get(eid) or {}
        primary = item.get("primary") or {}
        if not primary:
            continue
        if eid not in anchor_checks:
            anchor_checks[eid] = check_anchor(eid, pack_index)
        refs.append({
            "n": num,
            "eid": eid,
            "topic": item.get("topic", ""),
            "title": primary.get("title", ""),
            "authors": _authors_short(primary.get("authors", "")),
            "journal": primary.get("journal", ""),
            "year": primary.get("year", ""),
            "doi": primary.get("doi", ""),
            "pmid": primary.get("pmid", ""),
            "url": primary.get("url", "") or (f"https://doi.org/{primary.get('doi')}" if primary.get("doi") else ""),
            "cited_by": primary.get("cited_by", 0),
            "resolvable": bool(anchor_checks.get(eid, {}).get("ok")),
            "check": anchor_checks.get(eid, {}).get("reason", ""),
        })

    order_out = list(order)
    if refs:
        final["参考文献"] = "\n".join(
            f"[{r['n']}] {r['authors']}. {r['title']}[J]. {r['journal']}, {r['year']}."
            + (f" DOI: {r['doi']}." if r["doi"] else (f" PMID: {r['pmid']}." if r["pmid"] else ""))
            for r in refs
        )
        if "参考文献" not in order_out:
            order_out.append("参考文献")

    counts: dict[str, int] = {}
    for c in claims:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    total = max(1, len(claims))

    return {
        "sections": final,
        "order": order_out,
        "claims": claims,
        "references": refs,
        "removed": removed,
        "summary": {
            "total": len(claims),
            "counts": counts,
            "data": counts.get("data_ok", 0) + counts.get("data_mismatch", 0),
            "cited": counts.get("cited_ok", 0) + counts.get("cited_invalid", 0),
            "removed": len(removed),
            "refs": len(refs),
            "resolvable_refs": sum(1 for r in refs if r["resolvable"]),
            "coverage": round(
                (counts.get("cited_ok", 0) + counts.get("data_ok", 0)) / total, 3
            ),
            "invalid_citations": counts.get("cited_invalid", 0) + counts.get("data_mismatch", 0),
        },
    }

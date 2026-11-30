"""会话编排：资料 → 判定 → 生成 → 核验 → 对话式修订。

一次修订只重核受影响的章节，不重跑全量——否则改一句话就全量检索，又慢又贵。
"""
from __future__ import annotations

import difflib
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from . import config
from .classify import get_type
from .evidence import gather, usable
from .generate import render_markdown, write_report
from .grounding import collect_values, finalize
from .ingest import build_bundle, guess_title, load_document
from .llm import get_llm
from .template_slots import append_paragraphs, doc_to_text, fill, slotize, suggest_values

STATE_FILE = "session.json"


# ---------------------------------------------------------------- 持久化
# 后台核验线程会持续写会话状态，前端同时在轮询读。
# 必须原子写（临时文件 + os.replace），否则读者可能读到写了一半的 JSON。
_locks: dict[str, Any] = {}
_locks_guard = __import__("threading").Lock()


def _lock_for(sid: str):
    import threading

    with _locks_guard:
        if sid not in _locks:
            _locks[sid] = threading.RLock()
        return _locks[sid]


def _dir(sid: str) -> Path:
    d = config.SESSION_DIR / sid
    d.mkdir(parents=True, exist_ok=True)
    return d


def load(sid: str) -> dict:
    p = _dir(sid) / STATE_FILE
    if not p.exists():
        raise KeyError(f"会话不存在: {sid}")
    with _lock_for(sid):
        for attempt in range(4):
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                if attempt == 3:
                    raise
                time.sleep(0.05)
        raise KeyError(sid)


def save(state: dict) -> None:
    p = _dir(state["id"]) / STATE_FILE
    tmp = p.with_suffix(".json.tmp")
    with _lock_for(state["id"]):
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)


def new_session(title: str = "未命名实验") -> dict:
    sid = uuid.uuid4().hex[:12]
    state = {
        "id": sid,
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "title": title,
        "stage": "init",
        "mode": None,                    # template | freeform
        "materials": [],
        "profile": None,
        "template": None,
        "sections": {},
        "order": [],
        "verification": None,
        "versions": [],
        "messages": [],
        "stages": [],
        "llm": get_llm().available,
    }
    save(state)
    return state


# ---------------------------------------------------------------- 阶段记录
def _stage(state: dict, name: str, status: str, detail: str = "") -> None:
    for s in state["stages"]:
        if s["name"] == name:
            s.update({"status": status, "detail": detail})
            return
    state["stages"].append({"name": name, "status": status, "detail": detail})


def _say(state: dict, text: str, meta: dict | None = None) -> None:
    state["messages"].append({
        "role": "assistant",
        "text": text,
        "ts": time.strftime("%H:%M:%S"),
        "meta": meta or {},
    })


# ---------------------------------------------------------------- 主流程
def run_pipeline(
    sid: str,
    material_paths: list[str],
    template_path: str | None = None,
    verify: bool = True,
) -> dict:
    state = load(sid)
    state["material_paths"] = list(material_paths)
    state["template_path"] = template_path

    _stage(state, "资料解析", "running")
    docs = [load_document(p) for p in material_paths]
    bundle = build_bundle(docs)
    state["materials"] = [
        {"name": d["name"], "chars": sum(len(b["text"]) for b in d["blocks"])} for d in docs
    ]
    state["title"] = guess_title(bundle)
    _stage(state, "资料解析", "done", f"{len(docs)} 份资料，{bundle['chars']} 字符")
    save(state)

    _stage(state, "类型判定", "running")
    from .classify import classify
    profile = classify(bundle)
    state["profile"] = profile
    _stage(
        state, "类型判定", "done",
        f"{profile['name']}（置信度 {profile['confidence']:.2f}，{profile['method']}）",
    )
    save(state)

    if profile["needs_clarification"]:
        state["stage"] = "clarify"
        alts = profile.get("alternatives") or []
        lines = [f"资料更像 **{profile['name']}**，但把握不足（置信度只有 {profile['confidence']:.2f}）。"]
        if alts:
            lines.append("也可能是：")
            for i, a in enumerate(alts, 1):
                lines.append(f"{'①②③④'[i - 1]} {a['name']}（{a['confidence']:.2f}）")
            lines.append("")
            lines.append("回复序号确认类型，或直接说「按当前类型生成」。")
        else:
            lines.append("回复具体实验类型，或直接说「按当前类型生成」。")
        _say(state, "\n".join(lines), {"kind": "clarify", "options": [a["name"] for a in alts]})
        save(state)
        return state

    return _proceed(state, bundle, template_path, verify=verify)


def _proceed(state: dict, bundle: dict, template_path: str | None, verify: bool = True) -> dict:
    profile = state["profile"]
    sid = state["id"]
    state["bundle"] = {"text": bundle["text"], "blocks": bundle["blocks"], "chars": bundle["chars"]}
    state["bundle_text"] = bundle["text"]
    state["stage"] = "preparing"

    # --- 模板分支 ---
    if template_path:
        _stage(state, "模板槽位化", "running")
        try:
            slot_out = _dir(sid) / "template_slotized.docx"
            info = slotize(template_path, slot_out)
            state["template"] = {
                "source": template_path,
                "slotized": str(slot_out),
                "slots": info["slots"],
                "leftover_highlights": info["leftover_highlights"],
            }
            _stage(
                state, "模板槽位化", "done",
                f"识别 {info['count']} 个标黄槽位"
                + (f"，{info['leftover_highlights']} 处标黄未闭合" if info["leftover_highlights"] else ""),
            )
        except Exception as exc:
            state["template"] = None
            _stage(state, "模板槽位化", "failed", f"{type(exc).__name__}: {exc}")
        save(state)

    # --- 证据检索 → 生成 → 审计 → 回填 ---
    if not verify:
        state["stage"] = "gathering"
        _stage(state, "证据检索", "running", "正在检索权威文献建立证据包…")
        save(state)
        return state

    prepare_session(sid, state)
    return load(sid)


def prepare_session(sid: str, _state: dict | None = None) -> dict:
    """证据检索 → 正文生成 → 锚定审计 → 模板回填。

    顺序不能颠倒：必须先有证据包，写作才有可引用的边界；
    必须先审计定稿，回填进 Word 的引用编号才能与参考文献表一致。
    """
    state = _state or load(sid)
    profile = state["profile"]
    t = get_type(profile["id"])
    bundle = state.get("bundle") or {"text": state.get("bundle_text", ""), "blocks": [], "chars": 0}
    state["bundle_text"] = bundle.get("text", "")

    # 1 证据检索
    _stage(state, "证据检索", "running")
    save(state)
    try:
        pack = gather(profile, bundle)
        _stage(
            state, "证据检索", "done",
            f"{len(pack)} 个议题，{len(usable(pack))} 条可用文献",
        )
    except Exception as exc:
        pack = []
        _stage(state, "证据检索", "failed", f"{type(exc).__name__}: {exc}")
    state["evidence"] = pack
    save(state)

    # 2 正文生成（外部内容只能来自证据包）
    _stage(state, "正文生成", "running")
    draft = write_report(profile, bundle, t["sections"], pack=pack)
    # draft 保留 [E1] 形态的锚点，是审计的「原稿」；
    # sections 是审计后的成品（锚点已换成顺号）。审计永远从 draft 出发，
    # 否则第二次审计时 [E3] 早就变成 [3] 了，锚点全部丢失、参考文献直接归零。
    state["draft"] = dict(draft["sections"])
    state["order_base"] = list(draft["order"])
    state["sections"] = dict(draft["sections"])
    state["order"] = list(draft["order"])
    state["mode"] = "template" if state.get("template") else "freeform"
    _stage(state, "正文生成", "done", f"{len(draft['sections'])} 节，模式：{draft['mode']}")
    save(state)

    # 3 锚定审计（剔除无依据表述，给引用编号，生成参考文献）
    _stage(state, "锚定审计", "running")
    result = finalize(
        dict(state["draft"]),
        state["order_base"],
        pack,
        state["bundle_text"],
        collect_values(profile.get("fields")),
    )
    state["sections"] = result["sections"]
    state["order"] = result["order"]
    state["verification"] = {
        "claims": result["claims"],
        "references": result["references"],
        "removed": result["removed"],
        "citations": [],
        "summary": result["summary"],
    }
    s = result["summary"]
    _stage(
        state, "锚定审计", "done",
        f"{s['cited']} 句有文献锚点，{s['data']} 句溯源原始数据，剔除 {s['removed']} 句无依据表述",
    )
    save(state)

    # 4 模板回填（用定稿后的正文，引用编号与参考文献表一致）
    if state.get("template"):
        _stage(state, "模板回填", "running")
        slots = state["template"]["slots"]
        values, pending = suggest_values(slots, profile["fields"], state["sections"])
        labels = {s["id"]: s["label"] for s in slots}
        for pid in pending:
            values[pid] = f"【待补充：{labels.get(pid, pid)}】"

        filled_path = _dir(sid) / "report.docx"
        try:
            res = fill(state["template"]["slotized"], values, filled_path)
            if result["references"]:
                append_paragraphs(
                    filled_path,
                    "参考文献",
                    [
                        f"[{r['n']}] {r['authors']}. {r['title']}[J]. {r['journal']}, {r['year']}."
                        + (f" DOI: {r['doi']}." if r["doi"] else (f" PMID: {r['pmid']}." if r["pmid"] else ""))
                        for r in result["references"]
                    ],
                )
            state["template"]["filled"] = str(filled_path)
            state["template"]["values"] = values
            state["template"]["pending"] = pending
            state["template"]["missing"] = res["missing"] or []
            _stage(
                state, "模板回填", "done",
                f"填入 {len(values) - len(pending)} 项，待补 {len(pending)} 项",
            )
        except Exception as exc:
            _stage(state, "模板回填", "failed", f"{type(exc).__name__}: {exc}")
        save(state)

    state["stage"] = "ready"
    _snapshot(state, "初版生成")
    _compose_opening(state)
    save(state)
    return state


def _compose_opening(state: dict) -> None:
    profile = state["profile"]
    v = state["verification"] or {}
    s = v.get("summary", {})
    pack = state.get("evidence") or []
    refs = v.get("references") or []

    lines = [f"报告初稿已生成，走的是 **{profile['name']}** 的体例。"]

    if state["mode"] == "template":
        tpl = state["template"]
        miss = set(tpl.get("pending", []))
        lines.append(f"模板里识别出 {len(tpl['slots'])} 个标黄槽位，填入 {len(tpl['slots']) - len(miss)} 个。")
        if miss:
            labels = [sl["label"] for sl in tpl["slots"] if sl["id"] in miss]
            lines.append(
                f"剩下 {len(miss)} 个（{'、'.join(labels[:4])}{' 等' if len(labels) > 4 else ''}）"
                "资料里确实没有，我标了【待补充】，没有编。"
            )
    else:
        lines.append("没给模板，按该实验范式的标准章节结构组织。")

    lines.append("")
    lines.append("**这份报告是按「先查后写」生成的：**")
    lines.append(
        f"· 先从文献库检索到 {len(usable(pack))} 条真实文献，构成证据包；写作只能引用包内的东西。"
    )
    lines.append(
        f"· 正文中 {s.get('cited', 0)} 句挂了文献锚点，{s.get('data', 0)} 句溯源到你的原始数据。"
    )
    if refs:
        ok = s.get("resolvable_refs", 0)
        lines.append(f"· 参考文献 {len(refs)} 条，其中 {ok} 条已通过 Crossref/OpenAlex 解析确认真实存在。")
        bad = len(refs) - ok
        if bad:
            lines.append(f"· ⚠️ 有 {bad} 条文献无法解析，已在核验面板标红，请不要直接引用。")
    if s.get("removed"):
        lines.append(f"· 剔除了 {s['removed']} 句既无数据依据、也无文献锚点的表述——这类句子我宁可不要。")

    if not state["llm"]:
        lines.append("")
        lines.append(
            "当前未配置模型：中文论述来自内置领域语句库，其依据是「同主题的真实文献」；"
            "配置模型后可升级为「逐句译自摘要原文 + 引文子串校验」，那才是逐句级的严格。"
        )

    lines.append("")
    lines.append("可以直接说：「把结论改成……」、删掉某节、重新审计，或问「文献 3 是什么」。")
    _say(state, "\n".join(lines), {"kind": "report", "summary": s})


def _status_cn(status: str) -> str:
    return {
        "data_ok": "与原始数据一致", "data_mismatch": "数据对不上原始资料",
        "cited_ok": "文献锚点有效", "cited_invalid": "引用无法解析",
        "ungrounded": "无依据（已剔除）",
        "verified": "有文献支持", "related": "命中相关文献", "weak": "弱关联",
        "contradicts": "与文献矛盾", "not_found": "查无实据",
        "internal_ok": "与原始资料一致", "internal_mismatch": "数据对不上原始资料",
        "invalid_citation": "引用不存在", "skipped": "已跳过", "pending": "待核验",
    }.get(status, status)


# ---------------------------------------------------------------- 版本
def _snapshot(state: dict, note: str) -> None:
    state["versions"].append({
        "n": len(state["versions"]) + 1,
        "ts": time.strftime("%H:%M:%S"),
        "note": note,
        "sections": dict(state["sections"]),
    })
    state["versions"] = state["versions"][-12:]


# ---------------------------------------------------------------- 对话
INTENT_RULES: list[tuple[str, str]] = [
    ("export", r"导出|下载|生成\s*(?:word|docx)|存成"),
    ("reverify", r"重新核验|重新审计|再核|逐条核验|全部核验|核验一遍|审计一遍|再审一遍"),
    ("delete", r"删掉|删除|去掉|移除|不要这段"),
    ("rewrite", r"改成|改写|修改|调整为|润色|精简|缩短|扩写|补充|换成|替换"),
    ("explain", r"为什么|怎么判定|依据|来源|哪篇|出处|这条引用|解释一下|文献|证据包|^\s*C\d{3}"),
]


def detect_intent(text: str) -> str:
    for name, pattern in INTENT_RULES:
        if re.search(pattern, text):
            return name
    return "chat"


def _match_sections(state: dict, text: str) -> list[str]:
    hits = [name for name in state["order"] if name in text]
    if hits:
        return hits
    # 允许「摘要/结论」这类简称之外的模糊匹配
    for name in state["order"]:
        if len(name) >= 2 and name[:2] in text:
            hits.append(name)
    return hits


def handle_message(sid: str, text: str) -> dict:
    state = load(sid)
    state["messages"].append({"role": "user", "text": text, "ts": time.strftime("%H:%M:%S"), "meta": {}})

    if state["stage"] == "clarify":
        _resolve_clarification(state, text)
        # 澄清后可能已经跑完整个流程，必须以磁盘为准，不能用旧对象覆盖
        return load(sid)

    if state["stage"] != "ready":
        _say(state, "流程还没跑完，先把资料和模板发上来。")
        save(state)
        return state

    intent = detect_intent(text)

    if intent == "export":
        _do_export(state)
    elif intent == "reverify":
        _do_reverify(state)
    elif intent == "delete":
        _do_delete(state, text)
    elif intent == "rewrite":
        _do_rewrite(state, text)
    elif intent == "explain":
        _do_explain(state, text)
    else:
        _do_chat(state, text)

    save(state)
    return state


def _resolve_clarification(state: dict, text: str) -> None:
    from .classify import EXPERIMENT_TYPES, _TYPE_INDEX

    profile = state["profile"]
    chosen = None
    for i, ch in enumerate("①②③④"):
        if ch in text:
            alts = profile.get("alternatives") or []
            if i < len(alts):
                chosen = alts[i]["id"]
            break
    if chosen is None:
        for t in EXPERIMENT_TYPES:
            if t["name"] in text or t["id"] in text:
                chosen = t["id"]
                break
    if chosen is None and re.search(r"按当前|继续|就用|生成吧|开始", text):
        chosen = profile["id"]

    if chosen is None:
        _say(state, "没太确认你的意思。回一个序号，或者说「按当前类型生成」。")
        return

    t = _TYPE_INDEX[chosen]
    state["profile"]["id"] = chosen
    state["profile"]["name"] = t["name"]
    state["profile"]["desc"] = t["desc"]
    state["profile"]["needs_clarification"] = False
    if chosen != profile["id"]:
        state["profile"]["confidence"] = 1.0
        state["profile"]["method"] = "user"

    docs = []
    # 重新解析资料（原文件路径已随会话保存）
    from .ingest import build_bundle as _bb, load_document as _ld

    paths = state.get("material_paths") or []
    if paths:
        bundle = _bb([_ld(p) for p in paths])
        docs = bundle["docs"]
    else:
        bundle = {"docs": [], "blocks": [], "text": "", "chars": 0, "tables": []}
    _say(state, f"好，按 **{t['name']}** 的体例继续。")
    _proceed(state, bundle, state.get("template_path"))


def _need_llm(state: dict, what: str) -> bool:
    if get_llm().available:
        return False
    _say(
        state,
        f"「{what}」需要模型改写。当前没有配置 `REPORT_LLM_API_KEY`，我不会硬编一段文字塞给你。\n"
        "两个办法：\n"
        "· 直接给成品文字，例如「把结论改成：本试验条件下 NOAEL 为 150 mg/kg」。\n"
        "· 配好密钥后重启服务，这类指令就能自动执行。",
    )
    return True


def _do_export(state: dict) -> None:
    path = _build_docx(state)
    _say(
        state,
        f"已导出：`{Path(path).name}`（{len(state['sections'])} 节）。"
        + ("模板模式下导出的就是回填后的 Word 原件，样式未改动。" if state["mode"] == "template" else ""),
        {"kind": "file", "path": path, "name": Path(path).name},
    )


def _do_reverify(state: dict) -> None:
    _stage(state, "锚定审计", "running", "全量重新审计")
    _refresh_verification(state, list(state["order"]))
    _stage(state, "锚定审计", "done", "全量重新审计完成")
    _snapshot(state, "全量重新审计")

    v = state["verification"]
    s = v["summary"]
    bad = [c for c in v["claims"] if c["status"] in ("cited_invalid", "data_mismatch")]
    refs_bad = [r for r in v["references"] if not r["resolvable"]]

    lines = [
        f"重新审计完成：{s['cited']} 句有文献锚点，{s['data']} 句溯源原始数据，"
        f"参考文献 {s['refs']} 条（{s['resolvable_refs']} 条已确认可解析）。"
    ]
    if bad:
        lines.append("")
        lines.append(f"{len(bad)} 处需要处理：")
        for c in bad[:6]:
            lines.append(f"· 「{c['text'][:46]}…」→ {_status_cn(c['status'])}")
    if refs_bad:
        lines.append("")
        lines.append("无法解析的文献（不要直接引用）：")
        for r in refs_bad[:4]:
            lines.append(f"· [{r['n']}] {r['title'][:50]}（{r['journal']} {r['year']}）")
    if not bad and not refs_bad:
        lines.append("所有锚点均可解析，未见无依据表述。")
    _say(state, "\n".join(lines), {"kind": "report", "summary": s})


def _do_delete(state: dict, text: str) -> None:
    targets = _match_sections(state, text)
    if not targets:
        _say(state, "要删哪一节？现有章节：" + "、".join(state["order"]))
        return
    for name in targets:
        state["sections"][name] = ""
        if "draft" in state:
            state["draft"][name] = ""
    _snapshot(state, f"清空 {('、'.join(targets))}")
    _refresh_verification(state, targets)
    _say(state, f"已清空 {'、'.join(targets)}。相关论断已从核验队列移除。", {"kind": "diff", "sections": targets})


def _do_rewrite(state: dict, text: str) -> None:
    targets = _match_sections(state, text)

    # 优先识别「改成：xxx」这种直接替换——不依赖模型也能生效
    m = re.search(r"改(?:成|为)\s*[:：]?\s*(.+)$", text, flags=re.S)
    if m and targets:
        new_text = m.group(1).strip().strip("。") + "。"
        for name in targets:
            old = state["sections"].get(name, "")
            state["sections"][name] = new_text
            if "draft" in state:
                state["draft"][name] = new_text
            _say(state, _diff_text(old, new_text), {"kind": "diff", "sections": targets})
        _snapshot(state, f"直接改写 {('、'.join(targets))}")
        _refresh_verification(state, targets)
        return

    if not targets:
        _say(state, "要改哪一节？现有章节：" + "、".join(state["order"]))
        return
    if _need_llm(state, "按指令改写"):
        return

    name = targets[0]
    old = state["sections"].get(name, "")
    llm = get_llm()
    instruction = text
    new_text = llm.chat(
        "你是实验报告编辑。只改写指定章节，保持所有事实与数值不变，"
        "不得引入资料之外的数据或文献。只输出改写后的正文，不要解释。",
        f"章节：{name}\n当前正文：\n{old}\n\n改写要求：{instruction}",
        max_tokens=1200,
    )
    if not new_text:
        _say(state, f"模型调用失败：{llm.last_error or '未知错误'}")
        return
    state["sections"][name] = new_text.strip()
    if "draft" in state:
        state["draft"][name] = new_text.strip()
    _say(state, f"已更新 **{name}**：\n\n" + _diff_text(old, new_text.strip()), {"kind": "diff", "sections": [name]})
    _snapshot(state, f"模型改写 {name}")
    _refresh_verification(state, [name])


def _refresh_verification(state: dict, changed: list[str]) -> None:
    """重新跑一遍锚定审计。

    DOI 解析结果有缓存，重跑几乎不花网络时间；而审计必须基于全文重算，
    否则删除一句后引用编号会和参考文献表错位——这种错位比写错更难查。
    """
    pack = state.get("evidence") or []
    base_order = state.get("order_base") or [s for s in state["order"] if s != "参考文献"]
    result = finalize(
        dict(state.get("draft") or state["sections"]),
        base_order,
        pack,
        state.get("bundle_text", ""),
        collect_values((state.get("profile") or {}).get("fields")),
    )
    state["sections"] = result["sections"]
    state["order"] = result["order"]
    state["verification"] = {
        "claims": result["claims"],
        "references": result["references"],
        "removed": result["removed"],
        "citations": [],
        "summary": result["summary"],
    }
    s = result["summary"]
    _say(
        state,
        f"已重新审计 `{'、'.join(changed)}`：引用编号与参考文献表已同步，"
        f"当前 {s['cited']} 句有文献锚点、{s['data']} 句溯源原始数据。",
        {"kind": "verify"},
    )


def _do_explain(state: dict, text: str) -> None:
    profile = state["profile"]
    v = state.get("verification") or {}

    # 问「文献 3 是什么」
    rm = re.search(r"(?:文献|参考)\s*\[?(\d+)\]?", text)
    if rm:
        n = int(rm.group(1))
        ref = next((r for r in (v.get("references") or []) if r["n"] == n), None)
        if ref:
            _say(state, _ref_card(ref), {"kind": "ref", "ref": ref})
            return

    m = re.search(r"C\d{3}", text, flags=re.I)
    if m:
        cid = m.group(0).upper()
        claim = next((c for c in v.get("claims", []) if c["id"] == cid), None)
        if claim:
            _say(state, _claim_card(claim), {"kind": "claim", "claim": claim})
            return

    if re.search(r"判定|类型|为什么是", text):
        ev = profile.get("evidence") or []
        matched = profile.get("matched") or []
        lines = [
            f"判定为 **{profile['name']}**，置信度 {profile['confidence']:.2f}，方式：{profile['method']}。",
            f"命中特征词：{'、'.join(matched[:8]) if matched else '无'}",
        ]
        if ev:
            lines.append("")
            lines.append("原文证据：")
            for e in ev[:3]:
                lines.append(f"· 「{e}」")
        _say(state, "\n".join(lines), {"kind": "explain"})
        return

    if re.search(r"文献|证据包|检索", text):
        pack = [p for p in (state.get("evidence") or []) if p.get("primary")]
        if not pack:
            _say(state, "本次证据包里没有检索到可用文献。")
            return
        lines = [f"证据包共 {len(pack)} 条真实文献："]
        for p in pack[:8]:
            pr = p["primary"]
            lines.append(f"· {p['id']}（{p['topic']}）{pr['title'][:60]}｜{pr['journal']} {pr['year']}")
            if pr.get("doi"):
                lines.append(f"    DOI: {pr['doi']}")
        lines.append("")
        lines.append("说「文献 2」可以看某条被引文献的完整题录。")
        _say(state, "\n".join(lines), {"kind": "explain"})
        return

    bad = [c for c in v.get("claims", []) if c["status"] in ("cited_invalid", "data_mismatch")]
    if bad:
        lines = ["目前有问题的几处："]
        for c in bad[:5]:
            lines.append(f"· {c['id']}「{c['text'][:44]}…」→ {_status_cn(c['status'])}")
        lines.append("")
        lines.append("说「看 C001」可以展开详情。")
        _say(state, "\n".join(lines), {"kind": "explain"})
    else:
        _say(state, "当前所有句子都有可核验的出处：要么来自你的原始数据，要么挂着已解析的文献。", {"kind": "explain"})


def _ref_card(ref: dict) -> str:
    state_cn = "已确认可解析" if ref.get("resolvable") else "⚠️ 无法解析，请勿直接引用"
    lines = [
        f"**参考文献 [{ref['n']}]**（{state_cn}）",
        "",
        f"{ref['authors']}. {ref['title']}[J]. {ref['journal']}, {ref['year']}.",
    ]
    if ref["doi"]:
        lines.append(f"DOI: https://doi.org/{ref['doi']}")
    elif ref["pmid"]:
        lines.append(f"PMID: {ref['pmid']}")
    lines.append(f"引用次数：{ref.get('cited_by') or 0}｜对应议题：{ref.get('topic', '')}")
    return "\n".join(lines)


def _claim_card(claim: dict) -> str:
    kind_cn = {"data": "溯源原始数据", "cited": "文献支撑", "ungrounded": "无依据"}.get(claim.get("kind", ""), "")
    lines = [
        f"**{claim['id']}**（{claim['section']}｜{kind_cn}｜{_status_cn(claim['status'])}）",
        "", claim["text"], "",
    ]
    if claim.get("note"):
        lines.append(f"判定说明：{claim['note']}")
    return "\n".join(lines)


def _do_chat(state: dict, text: str) -> None:
    llm = get_llm()
    if llm.available:
        ctx = render_markdown(state["title"], state["sections"], state["order"])[:6000]
        reply = llm.chat(
            "你是实验报告的撰写助理。基于当前报告回答用户问题，不要编造报告里没有的数据。",
            f"当前报告：\n{ctx}\n\n用户：{text}",
            max_tokens=900,
        )
        if reply:
            _say(state, reply)
            return
    _say(
        state,
        "我可以帮你做这几件事：\n"
        "· 「把结论改成：……」——直接替换（改完自动重审）\n"
        "· 「删掉讨论」——清空某节\n"
        "· 「重新审计」——全量复核锚点与参考文献\n"
        "· 「文献 3」——查看第 3 条被引文献的完整题录\n"
        "· 「C005」——查看某句的出处判定\n"
        "· 「证据包」——列出本次检索到的全部真实文献\n"
        "· 「导出」——生成 Word（含参考文献表）\n"
        + ("· 其余改写类指令可以直接说。" if llm.available else "（配置模型后可自由对话与改写）"),
    )


def _diff_text(old: str, new: str) -> str:
    a = [s for s in re.split(r"(?<=[。；])", old) if s.strip()]
    b = [s for s in re.split(r"(?<=[。；])", new) if s.strip()]
    out: list[str] = []
    for line in difflib.unified_diff(a, b, lineterm="", n=0):
        if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
            continue
        if line.startswith("+"):
            out.append("＋ " + line[1:].strip())
        elif line.startswith("-"):
            out.append("－ " + line[1:].strip())
    return "\n".join(out) if out else "（内容无变化）"


def _build_docx(state: dict) -> str:
    """导出前重新回填。

    模板回填发生在生成阶段，但用户可能已经改过正文——直接返回旧文件会导出一份
    跟屏幕上不一致的报告，这种「导出的不是你看到的」比排版错误严重得多。
    """
    sid = state["id"]
    refs = (state.get("verification") or {}).get("references") or []

    if state["mode"] == "template" and state.get("template"):
        slots = state["template"]["slots"]
        values, pending = suggest_values(
            slots, (state.get("profile") or {}).get("fields", {}), state["sections"]
        )
        labels = {s["id"]: s["label"] for s in slots}
        for pid in pending:
            values[pid] = f"【待补充：{labels.get(pid, pid)}】"
        path = _dir(sid) / "report.docx"
        fill(state["template"]["slotized"], values, path)
        state["template"]["filled"] = str(path)
        state["template"]["values"] = values
        state["template"]["pending"] = pending
        if refs:
            append_paragraphs(
                path, "参考文献",
                [
                    f"[{r['n']}] {r['authors']}. {r['title']}[J]. {r['journal']}, {r['year']}."
                    + (f" DOI: {r['doi']}." if r["doi"] else (f" PMID: {r['pmid']}." if r["pmid"] else ""))
                    for r in refs
                ],
            )
        return str(path)

    from docx import Document
    from docx.shared import Pt

    doc = Document()
    doc.add_heading(state["title"], level=0)
    for name in state["order"]:
        body = state["sections"].get(name, "")
        if not body:
            continue
        if name == "参考文献":
            continue
        doc.add_heading(name, level=1)
        for para in body.split("\n"):
            if para.strip():
                p = doc.add_paragraph(para.strip())
                p.paragraph_format.first_line_indent = Pt(21)
    if refs:
        doc.add_heading("参考文献", level=1)
        for r in refs:
            doc.add_paragraph(
                f"[{r['n']}] {r['authors']}. {r['title']}[J]. {r['journal']}, {r['year']}."
                + (f" DOI: {r['doi']}." if r["doi"] else (f" PMID: {r['pmid']}." if r["pmid"] else ""))
            )
    path = _dir(sid) / "report.docx"
    doc.save(str(path))
    return str(path)


def build_view(state: dict) -> dict:
    """给前端的精简视图。"""
    return {
        "id": state["id"],
        "title": state["title"],
        "stage": state["stage"],
        "mode": state["mode"],
        "llm": state.get("llm", False),
        "stages": state["stages"],
        "profile": state["profile"],
        "materials": state["materials"],
        "template": {
            "slots": [
                {**sl, "value": (state["template"].get("values") or {}).get(sl["id"], "")}
                for sl in state["template"]["slots"]
            ],
            "pending": state["template"].get("pending", []),
            "missing": state["template"].get("pending", []),
            "leftover_highlights": state["template"].get("leftover_highlights", 0),
        } if state.get("template") else None,
        "sections": state["sections"],
        "order": state["order"],
        "verification": state.get("verification"),
        "evidence": [
            {
                "id": p.get("id"),
                "topic": p.get("topic"),
                "section": p.get("section"),
                "query": p.get("query"),
                "claim": p.get("claim"),
                "primary": p.get("primary"),
                "hits": p.get("hits", []),
                "abstract": (p.get("abstract") or "")[:600],
            }
            for p in (state.get("evidence") or [])
        ],
        "messages": state["messages"],
        "versions": [{"n": v["n"], "ts": v["ts"], "note": v["note"]} for v in state["versions"]],
    }

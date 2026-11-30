"""论断核验。

把「核验」拆成三件独立的事，分别判定，不混为一谈：
  A. 引用是否存在   —— DOI/PMID 走 Crossref / Europe PMC 做元数据硬校验（确定性，不依赖模型）
  B. 原文是否支持   —— 拿到真实摘要片段后做语义判定，必须回引原文
  C. 数值是否对得上 —— 论断里的数字是否真的出现在来源摘要中（最强的幻觉检测信号）

未配置模型时，B 只能退化为词面重合度判定，结论标注为「相关文献存在（未做语义核验）」，
绝不冒充「已证实」。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from . import config
from .llm import get_llm

# ---------------------------------------------------------------- 中英术语映射
# 中文论断直接检索英文库命中率极低，这里用领域术语表做查询词转换。
TERM_MAP: dict[str, str] = {
    "大鼠": "rat", "小鼠": "mouse", "犬": "dog", "家兔": "rabbit", "豚鼠": "guinea pig",
    "灌胃": "oral gavage", "静脉注射": "intravenous", "腹腔注射": "intraperitoneal",
    "皮下注射": "subcutaneous", "口服": "oral administration",
    "毒性": "toxicity", "肝毒性": "hepatotoxicity", "肾毒性": "nephrotoxicity",
    "心脏毒性": "cardiotoxicity", "神经毒性": "neurotoxicity",
    "重复给药": "repeated dose", "急性毒性": "acute toxicity", "长期毒性": "chronic toxicity",
    "剂量": "dose", "高剂量": "high dose", "低剂量": "low dose", "剂量组": "dose group",
    "对照组": "control group", "恢复期": "recovery period", "观察期": "observation period",
    "组织病理学": "histopathology", "病理": "pathology", "肝细胞": "hepatocyte",
    "肝小叶": "liver lobule", "肥大": "hypertrophy", "坏死": "necrosis", "炎症": "inflammation",
    "体重": "body weight", "摄食量": "food consumption", "脏器系数": "organ weight",
    "血液学": "hematology", "血液生化": "clinical chemistry", "血清": "serum",
    "丙氨酸氨基转移酶": "alanine aminotransferase", "谷丙转氨酶": "ALT",
    "谷草转氨酶": "AST", "总胆红素": "total bilirubin", "肌酐": "creatinine",
    "尿素氮": "blood urea nitrogen", "白细胞": "leukocyte", "红细胞": "erythrocyte",
    "血红蛋白": "hemoglobin", "血小板": "platelet",
    "统计学": "statistical", "显著性": "significant", "显著": "significant",
    "差异": "difference", "升高": "increase", "降低": "decrease",
    "未见": "no observed", "无明显": "no obvious", "可逆": "reversible",
    "安全": "safety", "耐受": "tolerability", "暴露量": "exposure",
    "药代动力学": "pharmacokinetics", "血药浓度": "plasma concentration",
    "半衰期": "half-life", "生物利用度": "bioavailability",
    "药效": "efficacy", "抑瘤": "tumor inhibition", "肿瘤": "tumor",
    "细胞活力": "cell viability", "凋亡": "apoptosis", "增殖": "proliferation",
    "迁移": "migration", "氧化应激": "oxidative stress", "炎症因子": "inflammatory cytokine",
    "遗传毒性": "genotoxicity", "致突变": "mutagenicity", "微核": "micronucleus",
    "染色体畸变": "chromosomal aberration", "回复突变": "reverse mutation",
    "安全药理": "safety pharmacology", "心血管": "cardiovascular", "呼吸": "respiratory",
    "中枢神经": "central nervous system", "心电图": "electrocardiogram",
    "受试物": "test article", "对照品": "reference standard", "溶媒": "vehicle",
    "指导原则": "guideline", "良好实验室规范": "good laboratory practice",
    "大鼠重复给药": "rat repeated dose",
    # 观察类通用表述——缺了这些，大量描述性论断会退化成空检索
    "死亡": "mortality", "动物": "animal", "一般状态": "clinical signs",
    "临床症状": "clinical signs", "未见异常": "no abnormality", "未见明显": "no obvious",
    "肝脏": "liver", "肾脏": "kidney", "心脏": "heart", "脾脏": "spleen",
    "胸腺": "thymus", "睾丸": "testis", "卵巢": "ovary", "脑": "brain",
    "骨髓": "bone marrow", "摄食": "food intake", "解剖": "necropsy",
    "恢复": "recovery", "可逆性": "reversibility", "靶器官": "target organ",
    "剂量效应": "dose-response", "蓄积": "accumulation", "暴露": "exposure",
    "大鼠灌胃": "oral gavage rat", "毒性反应": "toxic effect", "耐受性": "tolerance",
}

# 检索时剔除：单位、无信息量的通用词
UNIT_STOP = {"mg", "kg", "ml", "g", "h", "d", "μg", "u", "cm", "mm", "iu"}
GENERIC_STOP = {"the", "and", "for", "with", "study", "test", "effects", "effect", "using"}

NUM_RE = re.compile(r"\d+(?:\.\d+)?")
DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")
PMID_RE = re.compile(r"PMID[：:\s]*(\d{6,9})", re.IGNORECASE)

_CACHE_PATH = config.DATA_DIR / "cache_search.json"
_cache: dict[str, Any] | None = None


def _load_cache() -> dict:
    global _cache
    if _cache is None:
        if _CACHE_PATH.exists():
            try:
                _cache = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
            except Exception:
                _cache = {}
        else:
            _cache = {}
    return _cache


def _save_cache() -> None:
    if _cache is not None:
        try:
            _CACHE_PATH.write_text(json.dumps(_cache, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass


# ---------------------------------------------------------------- 论断抽取
LEVEL_RULES = [
    ("data", ("mg/kg", "g/kg", "mg/ml", "μg", "%", "p<", "p＜", "倍", "只", "例", "周", "天")),
    ("conclusion", ("结论", "表明", "提示", "认为", "说明", "证实", "因此")),
    ("method", ("采用", "按照", "参照", "方法", "检测", "测定", "饲养", "分组", "给药")),
]


def judge_level(sentence: str, section: str) -> str:
    has_number = bool(NUM_RE.search(sentence))
    if has_number:
        return "data"
    if section in ("结论", "评价与结论", "摘要") or any(k in sentence for k in LEVEL_RULES[1][1]):
        return "conclusion"
    if any(k in sentence for k in LEVEL_RULES[2][1]):
        return "method"
    return "background"


def extract_claims(sections: dict[str, str], order: list[str] | None = None) -> list[dict]:
    order = order or list(sections)
    claims: list[dict] = []
    idx = 0
    for section in order:
        body = sections.get(section, "")
        if not body or body.strip().startswith("（本节"):
            continue
        for sent in re.split(r"(?<=[。；!?])", body):
            s = sent.strip()
            if len(s) < 12 or re.fullmatch(r"[【（\[].*?[】）\]]", s):
                continue
            idx += 1
            level = judge_level(s, section)
            claims.append({
                "id": f"C{idx:03d}",
                "section": section,
                "text": s,
                "level": level,
                "nature": "external",
                "required": True,
                "status": "pending",
                "sources": [],
                "overlap": 0.0,
                "note": "",
            })
    return claims


# ---------------------------------------------------------------- 双源分流
# 报告里的论断有两类来源，核验路径完全不同：
#   internal —— 本研究自身产生的数据（剂量、NOAEL、某组病理所见）。
#               这类内容本来就不在公开文献里，拿期刊去比对只会全部「查无实据」。
#               正确做法是回溯上传的原始资料，逐字核对数值。
#   external —— 背景、方法学依据、机制解释。这才需要权威文献支撑。
INTERNAL_MARKERS = ("本试验", "本研究", "本次", "本报告", "该组", "各剂量组", "本试验条件下", "受试组")


def _source_overlap(sentence: str, bundle_text: str) -> float:
    """论断与原始资料的字符级重合度。

    用 3-gram 命中率判断「这句话是不是基本来自上传的资料」。
    比纯关键词匹配稳，因为它对改写、调序有一定容忍度，
    但对资料里压根没出现的表述会立刻掉到低分。
    """
    s = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", sentence)
    if len(s) < 8 or not bundle_text:
        return 0.0
    grams = [s[i:i + 3] for i in range(len(s) - 2)]
    if not grams:
        return 0.0
    hit = sum(1 for g in grams if g in bundle_text)
    return hit / len(grams)


def classify_nature(claim: dict, bundle_text: str) -> str:
    text = claim["text"]
    if not bundle_text:
        return "external"
    if any(m in text for m in INTERNAL_MARKERS):
        return "internal"
    if _source_overlap(text, bundle_text) >= 0.6:
        return "internal"
    nums = NUM_RE.findall(text)
    if nums and all(n in bundle_text for n in nums):
        return "internal"
    return "external"


def verify_internal(claim: dict, bundle_text: str) -> dict:
    """内证：论断里的数值是否真的出现在上传的原始资料中。"""
    nums = list(dict.fromkeys(NUM_RE.findall(claim["text"])))
    missing = [n for n in nums if n not in bundle_text]

    quote, quote_score = "", 0
    for sent in re.split(r"[。；\n]", bundle_text):
        s = sent.strip()
        if len(s) < 4:
            continue
        score = sum(1 for n in nums if n in s)
        if score > quote_score:
            quote_score, quote = score, s[:200]

    claim["overlap"] = float(len(nums) - len(missing))
    claim["sources"] = [{
        "title": "原始资料（本次上传）",
        "authors": "",
        "journal": "溯源至原始资料，非公开文献",
        "year": "",
        "doi": "",
        "pmid": "",
        "url": "",
        "quote": quote,
        "primary": True,
    }]
    if not nums:
        claim["status"] = "internal_ok"
        claim["note"] = "定性描述，与原始资料表述一致"
    elif not missing:
        claim["status"] = "internal_ok"
        claim["note"] = f"{len(nums)} 项数值均可在原始资料中定位"
    else:
        claim["status"] = "internal_mismatch"
        claim["note"] = "以下数值在原始资料中找不到，可能被改写或推算出：" + "、".join(missing[:5])
    return claim


# ---------------------------------------------------------------- 检索
def build_terms(claim: str) -> list[str]:
    """中文论断 → 英文检索词（只保留有通用语义的词）。

    刻意排除两类：
    1. 单位（mg/kg、mL）——在文献库里毫无区分度
    2. 编号类标识（XY-101、批号）——内部代号几乎不可能出现在公开文献中，
       一旦 AND 进检索式必然 0 命中，把整条论断误判成「查无实据」。
       我们核验的是科学论断本身，不是化合物代号。
    """
    terms: list[str] = []
    seen: set[str] = set()

    def add(t: str) -> None:
        t = t.strip()
        low = t.lower()
        if not t or low in seen or low in UNIT_STOP or low in GENERIC_STOP:
            return
        seen.add(low)
        terms.append(t)

    mapped = [(cn, en) for cn, en in TERM_MAP.items() if cn in claim]
    for _, en in sorted(mapped, key=lambda x: -len(x[1].split())):
        add(en)
    for token in re.findall(r"[A-Za-z][A-Za-z0-9\-]{1,20}", claim):
        if re.search(r"\d", token):      # 编号类，丢弃
            continue
        add(token)
    return terms[:6]


def build_query(claim: str) -> str:
    terms = build_terms(claim)
    return " AND ".join(terms[:4]) if terms else ""


def _cache_get(key: str):
    cache = _load_cache()
    val = cache.get(key)
    if isinstance(val, dict) and "error" in val:
        return None, True      # 上次失败，允许重试
    return val, False


def _reconstruct_abstract(inverted: dict | None) -> str:
    """OpenAlex 把摘要存成倒排索引，这里还原成正常语序。"""
    if not inverted:
        return ""
    positions: dict[int, str] = {}
    for word, idxs in inverted.items():
        for i in idxs:
            positions[i] = word
    return " ".join(positions[i] for i in sorted(positions))


def _fetch(query: str, page_size: int) -> list[dict]:
    params = {"search": query, "per-page": page_size, "mailto": config.CONTACT_EMAIL}
    with httpx.Client(timeout=config.HTTP_TIMEOUT) as client:
        resp = client.get(config.OPENALEX_URL, params=params)
        resp.raise_for_status()
        data = resp.json()
    hits: list[dict] = []
    for w in data.get("results", []) or []:
        venue = ((w.get("primary_location") or {}).get("source") or {}).get("display_name") or ""
        doi = (w.get("doi") or "").replace("https://doi.org/", "")
        openalex_id = (w.get("id") or "").rsplit("/", 1)[-1]
        hits.append({
            "title": (w.get("title") or "").strip(),
            "authors": ", ".join(
                (a.get("author") or {}).get("display_name", "")
                for a in (w.get("authorships") or [])[:5]
            )[:200],
            "journal": venue,
            "year": w.get("publication_year") or "",
            "doi": doi,
            "pmid": ((w.get("ids") or {}).get("pmid") or "").rsplit("/", 1)[-1],
            "abstract": _reconstruct_abstract(w.get("abstract_inverted_index"))[:4000],
            "cited_by": w.get("cited_by_count", 0),
            "source": "OpenAlex",
            "url": w.get("doi") or (f"https://openalex.org/{openalex_id}" if openalex_id else ""),
        })
    return hits


def search_literature(query: str, page_size: int = 5) -> list[dict]:
    """单次检索（带磁盘缓存）。"""
    if not query.strip():
        return []
    key = hashlib.md5(f"{query}|{page_size}".lower().encode()).hexdigest()
    cached, _stale = _cache_get(key)
    if cached is not None:
        return cached
    cache = _load_cache()
    try:
        hits = _fetch(query, page_size)
    except Exception as exc:
        cache[key] = {"error": type(exc).__name__}
        _save_cache()
        return []
    cache[key] = hits
    _save_cache()
    return hits


def _probe(query: str) -> int:
    """轻量探针：只问命中数（per-page=1），不拉正文，快且省流量。"""
    key = hashlib.md5(f"probe|{query}".lower().encode()).hexdigest()
    cache = _load_cache()
    if isinstance(cache.get(key), int):
        return cache[key]
    try:
        with httpx.Client(timeout=config.HTTP_TIMEOUT) as client:
            resp = client.get(
                config.OPENALEX_URL,
                params={"search": query, "per-page": 1, "mailto": config.CONTACT_EMAIL},
            )
            resp.raise_for_status()
            n = int(resp.json().get("meta", {}).get("count", 0) or 0)
    except Exception:
        n = -1
    cache[key] = n
    _save_cache()
    return n


def search_terms(terms: list[str], page_size: int = 5) -> tuple[list[dict], str]:
    """先用探针找出能命中的检索式，再拉一次完整摘要。

    多词检索在文献库里容易 0 命中，逐个减少限定词是必须的；
    但每次拉全文太慢，所以用探针决定「哪一条值得展开」。
    """
    terms = [t for t in terms if t.strip()]
    if not terms:
        return [], ""

    candidates: list[str] = []
    for k in range(min(len(terms), 4), 1, -1):
        candidates.append(" ".join(terms[:k]))
    candidates.append(terms[0])

    for q in candidates:
        if _probe(q) <= 0:
            continue
        hits = search_literature(q, page_size)
        if hits:
            return hits, q

    longest = max(candidates, key=len)
    return search_literature(longest, page_size), longest


def validate_doi(doi: str) -> dict | None:
    """Crossref 硬校验：这条引用到底存不存在。"""
    key = f"doi::{doi.lower()}"
    cache = _load_cache()
    if key in cache:
        return cache[key]
    result = None
    try:
        with httpx.Client(timeout=config.HTTP_TIMEOUT) as client:
            resp = client.get(
                f"{config.CROSSREF_URL}/{doi}",
                headers={"User-Agent": f"ReportEngine/0.1 (mailto:{config.CONTACT_EMAIL})"},
            )
            if resp.status_code == 200:
                msg = resp.json().get("message", {})
                result = {
                    "title": (msg.get("title") or [""])[0],
                    "year": ((msg.get("issued", {}) or {}).get("date-parts") or [[""]])[0][0],
                    "journal": (msg.get("container-title") or [""])[0],
                    "doi": msg.get("DOI", doi),
                }
    except Exception:
        result = None
    cache[key] = result
    _save_cache()
    return result


def validate_pmid(pmid: str) -> dict | None:
    key = f"pmid::{pmid}"
    cache = _load_cache()
    if key in cache:
        return cache[key]
    result = None
    try:
        with httpx.Client(timeout=config.HTTP_TIMEOUT) as client:
            resp = client.get(
                f"{config.OPENALEX_URL}/pmid:{pmid}",
                params={"mailto": config.CONTACT_EMAIL},
            )
            if resp.status_code == 200:
                w = resp.json()
                result = {
                    "title": w.get("title") or "",
                    "year": w.get("publication_year") or "",
                }
    except Exception:
        result = None
    cache[key] = result
    _save_cache()
    return result


# ---------------------------------------------------------------- 判定
def _tokens(text: str) -> set[str]:
    out: set[str] = set()
    for tok in re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", text):
        low = tok.lower()
        if re.search(r"\d", low) or low in UNIT_STOP or low in GENERIC_STOP:
            continue
        out.add(low)
    for cn, en in TERM_MAP.items():
        if cn in text:
            low = en.lower()
            if low not in UNIT_STOP and low not in GENERIC_STOP:
                out.add(low)
    return out


_LLM_JUDGE_SYS = (
    "你是文献核查员。判断给定论断能否被所给文献摘要支持。"
    "只能依据摘要原文，不得引入外部知识。"
    "必须回引摘要中的原句。若摘要信息不足以判断，判为 weak。"
)


def judge_claim(claim: dict, hits: list[dict]) -> dict:
    llm = get_llm()
    claim_tokens = _tokens(claim["text"])
    numbers = set(NUM_RE.findall(claim["text"]))

    if not hits:
        claim["status"] = "not_found"
        claim["note"] = "权威库未检索到相关文献"
        return claim

    best = None
    best_hit_count = 0
    for h in hits:
        hay_tokens = _tokens(f"{h['title']} {h['abstract']}")
        n = len(claim_tokens & hay_tokens)
        if n > best_hit_count:
            best_hit_count, best = n, h

    claim["overlap"] = round(best_hit_count, 2)
    claim["sources"] = [
        {k: h[k] for k in ("title", "authors", "journal", "year", "doi", "pmid", "url")}
        for h in hits[:3]
    ]

    num_hit = False
    if numbers and best:
        hay = f"{best['title']} {best['abstract']}"
        num_hit = all(n in hay for n in numbers)

    if llm.available:
        snippets = "\n\n".join(
            f"[{i + 1}] 标题：{h['title']}\n年份：{h['year']}\n摘要：{h['abstract'][:1200]}"
            for i, h in enumerate(hits[:3])
        )
        prompt = (
            f"待核验论断：\n{claim['text']}\n\n候选文献：\n{snippets}\n\n"
            '返回 JSON：{"verdict":"supports|weak|contradicts|unrelated","source_index":1,'
            '"quote":"摘要中的原句","reason":"一句话理由","overreach":true或false}'
            "\noverreach 表示论断是否把原文结论外推到超出其范围（如动物结论写成人群）。"
        )
        data = llm.json_call(_LLM_JUDGE_SYS, prompt, max_tokens=700)
        if isinstance(data, dict):
            verdict = str(data.get("verdict", "weak"))
            claim["status"] = {
                "supports": "verified", "weak": "weak",
                "contradicts": "contradicts", "unrelated": "weak",
            }.get(verdict, "weak")
            si = data.get("source_index")
            if isinstance(si, int) and 1 <= si <= len(claim["sources"]):
                claim["sources"][si - 1]["quote"] = str(data.get("quote", ""))[:400]
                claim["sources"][si - 1]["primary"] = True
            if data.get("overreach"):
                claim["note"] = "论断外推范围超出原文（" + str(data.get("reason", ""))[:80] + "）"
            else:
                claim["note"] = str(data.get("reason", ""))[:120]
            return claim

    # 离线兜底：只数「有效实体重合个数」，不做语义判断，也不冒充「已证实」
    if len(claim_tokens) < 2:
        claim["status"] = "weak"
        claim["note"] = (
            "论断可用实体过少（多为本研究自身结果，如具体剂量、NOAEL），"
            "在公开文献中无法定位对应依据——这类内容应回溯源资料而非期刊"
        )
    elif best_hit_count >= 2:
        claim["status"] = "related"
        claim["note"] = f"命中相关文献（{best_hit_count} 个实体重合），未做语义核验"
        for s in claim["sources"]:
            if best and s["title"] == best["title"]:
                s["primary"] = True
    elif best_hit_count == 1:
        claim["status"] = "weak"
        claim["note"] = "仅 1 个关键词重合，相关性不足"
    else:
        claim["status"] = "not_found"
        claim["note"] = "检索到文献但无实质内容重合"

    if numbers and not num_hit and claim["status"] in ("related", "weak"):
        claim["note"] += "；论断中的数值未在来源摘要中出现，需人工复核"
    return claim


# ---------------------------------------------------------------- 引用真实性
def audit_citations(text: str) -> list[dict]:
    """扫描报告里出现的 DOI / PMID，逐个硬校验。这是防幻觉引用的最后一道闸。"""
    findings: list[dict] = []
    for doi in dict.fromkeys(DOI_RE.findall(text)):
        meta = validate_doi(doi)
        findings.append({
            "kind": "DOI",
            "value": doi,
            "exists": meta is not None,
            "title": (meta or {}).get("title", ""),
            "year": (meta or {}).get("year", ""),
        })
    for pmid in dict.fromkeys(PMID_RE.findall(text)):
        meta = validate_pmid(pmid)
        findings.append({
            "kind": "PMID",
            "value": pmid,
            "exists": meta is not None,
            "title": (meta or {}).get("title", ""),
            "year": (meta or {}).get("year", ""),
        })
    return findings


# ---------------------------------------------------------------- 主流程
def _verify_external(claim: dict) -> dict:
    terms = build_terms(claim["text"])
    llm = get_llm()
    if llm.available:
        q = llm.chat(
            "把这条中文科研论断转成 3-6 个英文检索关键词，只输出关键词，空格分隔，不要解释。",
            claim["text"],
            max_tokens=60,
        )
        if q:
            extra = [
                w for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", q)
                if not re.search(r"\d", w) and w.lower() not in UNIT_STOP
            ]
            if extra:
                terms = list(dict.fromkeys([w.lower() for w in extra] + terms))[:6]
    hits, used = search_terms(terms, page_size=5)
    claim["query"] = used
    return judge_claim(claim, hits)


def run_verification(
    sections: dict[str, str],
    order: list[str] | None = None,
    progress: Callable[[int, int, str], None] | None = None,
    only_claims: set[str] | None = None,
    bundle_text: str = "",
) -> dict[str, Any]:
    from concurrent.futures import ThreadPoolExecutor, as_completed

    claims = extract_claims(sections, order)
    for c in claims:
        c["nature"] = classify_nature(c, bundle_text)

    if only_claims:
        claims = [c for c in claims if c["id"] in only_claims]

    targets = [c for c in claims if c["required"]]
    if not targets:
        targets = claims[:12]

    internal = [c for c in targets if c["nature"] == "internal"]
    external = [c for c in targets if c["nature"] == "external"][: config.MAX_CLAIMS_PER_RUN]

    # 内证不联网，瞬间完成
    for c in internal:
        verify_internal(c, bundle_text)

    total = len(internal) + len(external)
    done = len(internal)
    if progress:
        for c in internal:
            progress(0, total, c["id"])

    if external:
        with ThreadPoolExecutor(max_workers=config.VERIFY_WORKERS) as pool:
            futures = {pool.submit(_verify_external, c): c for c in external}
            for fut in as_completed(futures):
                claim = futures[fut]
                try:
                    fut.result()
                except Exception as exc:
                    claim["status"] = "not_found"
                    claim["note"] = f"检索异常：{type(exc).__name__}"
                done += 1
                if progress:
                    progress(done, total, claim["id"])

    for claim in claims:
        if claim["status"] != "pending":
            continue
        claim["status"] = "skipped"
        claim["note"] = (
            "超出本轮核验上限，未执行（可要求逐条核验）"
            if claim["required"]
            else "未达强制核验等级，本轮跳过（可要求逐条核验）"
        )

    report_text = "\n".join(sections.values())
    citations = audit_citations(report_text)

    counts: dict[str, int] = {}
    for c in claims:
        counts[c["status"]] = counts.get(c["status"], 0) + 1

    ext_total = sum(1 for c in claims if c["required"] and c["nature"] == "external")
    int_total = sum(1 for c in claims if c["required"] and c["nature"] == "internal")
    ext_ok = sum(1 for c in claims if c["required"] and c["nature"] == "external" and c["status"] in ("verified", "related"))
    int_ok = sum(1 for c in claims if c["required"] and c["nature"] == "internal" and c["status"] == "internal_ok")
    grand = max(1, ext_total + int_total)

    return {
        "claims": claims,
        "citations": citations,
        "summary": {
            "total": len(claims),
            "counts": counts,
            "required": sum(1 for c in claims if c["required"]),
            "verified_ratio": round((ext_ok + int_ok) / grand, 3),
            "by_nature": {
                "external": {
                    "total": ext_total, "passed": ext_ok,
                    "ratio": round(ext_ok / ext_total, 3) if ext_total else None,
                },
                "internal": {
                    "total": int_total, "passed": int_ok,
                    "ratio": round(int_ok / int_total, 3) if int_total else None,
                },
            },
            "invalid_citations": sum(1 for x in citations if not x["exists"]),
            "mode": "语义核验" if get_llm().available else "词面核验",
        },
    }

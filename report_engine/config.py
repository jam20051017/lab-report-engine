"""全局配置。所有敏感项走环境变量，不写死。"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
SESSION_DIR = DATA_DIR / "sessions"
TEMPLATE_DIR = DATA_DIR / "templates"
DEMO_DIR = BASE_DIR / "demo"
WEB_DIR = BASE_DIR / "web"

for _d in (DATA_DIR, UPLOAD_DIR, SESSION_DIR, TEMPLATE_DIR, DEMO_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ---- LLM（OpenAI 兼容协议，可指向 DeepSeek / 通义 / 本地 vLLM 等） ----
LLM_BASE_URL = os.getenv("REPORT_LLM_BASE_URL", "https://api.deepseek.com/v1")
LLM_API_KEY = os.getenv("REPORT_LLM_API_KEY", "")
LLM_MODEL = os.getenv("REPORT_LLM_MODEL", "deepseek-chat")
LLM_TIMEOUT = float(os.getenv("REPORT_LLM_TIMEOUT", "90"))

# ---- 文献检索 ----
OPENALEX_URL = "https://api.openalex.org/works"
CROSSREF_URL = "https://api.crossref.org/works"
EPMC_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
CONTACT_EMAIL = os.getenv("REPORT_CONTACT_EMAIL", "demo@example.org")
HTTP_TIMEOUT = float(os.getenv("REPORT_HTTP_TIMEOUT", "30"))

# 判定阈值
CLASSIFY_MIN_CONFIDENCE = 0.34   # 低于此值不硬生成，转人工澄清
CLAIM_MIN_OVERLAP = 0.22         # 离线模式下的实体重合要求
MAX_CLAIMS_PER_RUN = 24          # 单轮外证核验上限，控制成本与耗时
VERIFY_WORKERS = 4               # 并发检索数，兼顾速度与对公共接口的礼貌
VERIFY_BUDGET_SECONDS = 90       # 单轮核验时间预算


def llm_enabled() -> bool:
    return bool(LLM_API_KEY.strip())

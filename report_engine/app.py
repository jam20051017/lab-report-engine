"""FastAPI 服务入口。

接口刻意保持窄：建会话 → 传资料跑流水线 → 对话 → 下载。
前端不需要理解流程内部，只消费 state 视图。
"""
from __future__ import annotations

import shutil
import threading
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import config
from .session import build_view, handle_message, load, new_session, prepare_session, run_pipeline

app = FastAPI(title="实验报告自动生成与可信核验引擎", version="0.1.0")


@app.get("/api/health")
def health():
    from .llm import get_llm
    llm = get_llm()
    return {
        "ok": True,
        "llm": llm.available,
        "model": config.LLM_MODEL if llm.available else None,
        "llm_error": llm.last_error,
    }


@app.post("/api/sessions")
def create_session():
    state = new_session()
    return build_view(state)


@app.get("/api/sessions/{sid}")
def read_session(sid: str):
    try:
        return build_view(load(sid))
    except KeyError:
        raise HTTPException(404, "会话不存在")


@app.post("/api/sessions/{sid}/materials")
async def upload_materials(
    sid: str,
    files: list[UploadFile] = File(default=[]),
    template: UploadFile | None = File(default=None),
):
    try:
        state = load(sid)
    except KeyError:
        raise HTTPException(404, "会话不存在")

    workdir = config.UPLOAD_DIR / sid
    workdir.mkdir(parents=True, exist_ok=True)
    saved: list[str] = []
    template_path: str | None = None

    for f in files:
        if not f.filename:
            continue
        suffix = Path(f.filename).suffix.lower()
        if suffix not in {".docx", ".pdf", ".txt", ".md", ".csv", ".tsv", ".json"}:
            raise HTTPException(400, f"不支持的文件类型: {suffix}")
        dest = workdir / f"{uuid.uuid4().hex[:8]}_{Path(f.filename).name}"
        with dest.open("wb") as fh:
            shutil.copyfileobj(f.file, fh)
        saved.append(str(dest))

    if template is not None and template.filename:
        if Path(template.filename).suffix.lower() != ".docx":
            raise HTTPException(400, "模板必须是 .docx")
        dest = workdir / f"TEMPLATE_{Path(template.filename).name}"
        with dest.open("wb") as fh:
            shutil.copyfileobj(template.file, fh)
        template_path = str(dest)

    if not saved:
        raise HTTPException(400, "至少上传一份资料")

    try:
        # 解析、判定、槽位化是本地计算，同步完成；
        # 证据检索 + 审计要访问外部文献库（数十秒），丢后台线程，前端轮询进度。
        state = run_pipeline(sid, saved, template_path, verify=False)
        if state.get("stage") == "gathering":
            threading.Thread(target=prepare_session, args=(sid,), daemon=True).start()
    except Exception as exc:
        raise HTTPException(500, f"生成失败：{type(exc).__name__}: {exc}")
    return build_view(state)


@app.post("/api/sessions/{sid}/message")
async def post_message(sid: str, payload: dict):
    text = (payload or {}).get("text", "").strip()
    if not text:
        raise HTTPException(400, "消息为空")
    try:
        state = handle_message(sid, text)
    except KeyError:
        raise HTTPException(404, "会话不存在")
    except Exception as exc:
        raise HTTPException(500, f"处理失败：{type(exc).__name__}: {exc}")
    return build_view(state)


@app.get("/api/sessions/{sid}/download")
def download(sid: str):
    try:
        state = load(sid)
    except KeyError:
        raise HTTPException(404, "会话不存在")
    from .session import _build_docx

    path = Path(_build_docx(state))
    if not path.exists():
        raise HTTPException(404, "文件尚未生成")
    return FileResponse(path, filename=path.name, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")


@app.exception_handler(Exception)
async def unhandled(request, exc):  # pragma: no cover
    return JSONResponse(status_code=500, content={"detail": f"{type(exc).__name__}: {exc}"})


config.WEB_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/", StaticFiles(directory=str(config.WEB_DIR), html=True), name="web")

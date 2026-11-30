"""本地启动入口：python run.py"""
import uvicorn

if __name__ == "__main__":
    uvicorn.run("report_engine.app:app", host="127.0.0.1", port=8765, reload=False)

@echo off
chcp 65001 > nul
set PYTHONUTF8=1
echo ==============================================
echo   Starting Auto-JobHunter
echo ==============================================
echo.

echo [1/2] Starting Backend (FastAPI)...
rem Windows 热重载使用的 SelectorEventLoop 不支持 Playwright 启动 PDF 浏览器子进程
start "Backend" cmd /k "cd backend && call .venv\Scripts\activate && uvicorn app.main:app --host 127.0.0.1 --port 8000"

echo [2/2] Starting Frontend (Next.js)...
start "Frontend" cmd /k "cd frontend && npm install && npm run dev"

echo.
echo Both services are starting in new terminal windows.
echo Frontend will be available at: http://localhost:3000
echo Backend will be available at:  http://localhost:8000
echo ==============================================
pause

@echo off
title AutoBiz AI Server Launcher
color 0B
echo ================================================================
echo               AUTOBIZ.AI 1-CLICK SYSTEM LAUNCHER
echo ================================================================
echo.
echo [1/2] Starting AutoBiz AI Server on port 8000...

cd /d "C:\Users\krishnabh talukdar\Documents\Resume Projects\Real world project\AI related\AI-Gym\backend"

start /b "" "..\venv\Scripts\python.exe" -m uvicorn main:app --host 127.0.0.1 --port 8000

echo [2/2] Opening Super Admin Dashboard in Browser...
timeout /t 3 /nobreak >nul

start http://127.0.0.1:8000/superadmin.html

echo.
echo ================================================================
echo   AutoBiz Server is RUNNING at: http://127.0.0.1:8000
echo   Minimize this window (Do NOT close it while using the app).
echo ================================================================
pause

@echo off
echo ===========================================
echo Gemini Says - Multimodal Live Game Launcher
echo ===========================================

REM Check if requirements are installed
pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo Failed to install requirements. Please check your python installation.
    pause
    exit /b %errorlevel%
)

set /p API_KEY="Enter your GEMINI_API_KEY (Leave blank if set in .env): "
if not "%API_KEY%"=="" set GEMINI_API_KEY=%API_KEY%

echo Starting Game...
python agent_bridge.py
pause

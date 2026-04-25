@echo off
cd /d %~dp0

if not exist venv (
    echo Creating virtual environment...
    python -m venv venv
)

call venv\Scripts\activate.bat

echo Installing dependencies...
pip install -r requirements.txt --quiet

echo.
echo Starting CS2 Trader Bot...
echo.

python main.py

echo.
echo Bot stopped. Press any key to close.
pause

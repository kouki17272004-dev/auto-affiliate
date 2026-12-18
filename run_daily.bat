@echo off
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
if %errorlevel%==0 (
  python auto_affiliate.py --sync-rakuten --publish >> run_console.log 2>&1
) else (
  py -3 auto_affiliate.py --sync-rakuten --publish >> run_console.log 2>&1
)
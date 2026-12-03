@echo off
cd /d "%~dp0"
if exist "%USERPROFILE%\alcove-env\Scripts\activate.bat" call "%USERPROFILE%\alcove-env\Scripts\activate.bat"
set PYTHONUTF8=1
python -u modules\shutdown.py
pause

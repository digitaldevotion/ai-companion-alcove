@echo off
cd /d "%~dp0"
if exist "%USERPROFILE%\alcove-env\Scripts\activate.bat" call "%USERPROFILE%\alcove-env\Scripts\activate.bat"
set PYTHONUTF8=1

REM -- Stop any previous Alcove instance FIRST --------------------------
REM Runs BEFORE the version-check prompt so nothing from a previous run
REM (bot, boot vector init, input watchdogs, etc.) keeps working in the
REM background while the user sits at the y/n prompt. shutdown.py finds
REM the previous instance via alcove.pid (validated) or by command-line
REM match and kills the whole process tree.
python -u modules\shutdown.py --quiet

REM -- Phase 1: version check in the FOREGROUND -------------------------
REM Runs interactively with the REAL console as stdout. Do NOT pipe this
REM through PowerShell/Tee-Object: a piped stdout makes the upgrade y/n
REM prompt invisible until after the user presses enter (the pipe holds
REM the prompt's partial line back until a newline) and it makes isatty()
REM False, so alcove.py's cls calls are skipped. The check-phase output
REM is not logged; the bot phase below still writes logs\alcove_*.log.
REM Exit codes:
REM   0  = no update (or declined) - continue to launch below
REM   42 = upgrade assistant ran - do NOT relaunch from this old dir
REM   1  = aborted - do not launch
REM NOTE: keep this file ASCII-only with CRLF line endings. cmd.exe
REM misparses UTF-8 multibyte characters and LF-only files (goto labels).
python -u modules\alcove.py --check-updates
if %ERRORLEVEL%==42 goto upgraded
if not %ERRORLEVEL%==0 goto fail

REM -- Phase 2: launch in the BACKGROUND --------------------------------
REM No stdin needed in this phase - the version check already ran above.
REM The log lives in the project's logs\ directory (created just before
REM the launch) so the daily purge task (modules/purge.py,
REM LOG_RETENTION_DAYS) can sweep it by age like every other log.
REM The launcher's PID is written to alcove.pid so STOP.BAT (and the
REM pre-kill above) can stop exactly this install later.
if not exist logs mkdir logs
powershell -NoProfile -Command "$OutputEncoding = [Console]::OutputEncoding = [Console]::InputEncoding = [System.Text.Encoding]::UTF8; $_root = '%~dp0'; $_logfile = Join-Path 'logs' ('alcove_' + (Get-Date -Format 'yyyyMMdd_HHmmss') + '.log'); $_proc = Start-Process -WindowStyle Hidden python -ArgumentList '-u','modules\alcove.py','--launch','--log-file',$_logfile -WorkingDirectory $_root -PassThru; $_logfile = Join-Path $_root $_logfile; Set-Content -Path '%~dp0alcove.pid' -Value $_proc.Id; Write-Host ''; Write-Host ('Alcove started (PID ' + $_proc.Id + ', log: ' + $_logfile + ')')"
goto done

:upgraded
echo.
echo Upgrade complete. Restart Alcove from the new directory when ready.
echo (This old directory was NOT relaunched.)
goto done

:fail
echo.
echo Alcove did not start (exit code %ERRORLEVEL%).

:done
pause

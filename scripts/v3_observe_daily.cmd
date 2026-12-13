@echo off
rem Daily observation - READ ONLY. Does not touch Alpha's state.
rem Produces D:\dsh\alpha\observe\YYYYMMDD.md (behaviour summary)
rem and D:\dsh\alpha\observe\checks\YYYYMMDD.txt (chain + hygiene checks).
cd /d D:\dsh\alpha\work
setlocal
set DSH_HOME=D:\dsh\alpha\home
set DSH_V3_ROOT=D:\dsh\ci
set CI_ACTIVITY_DIR=D:\dsh\alpha\work
set CI_MAILBOX_DB=D:\dsh\alpha\data\mailbox.db
set CI_GOALS_DB=D:\dsh\alpha\data\goals.db
set DSH_LEARNING_DB=D:\dsh\alpha\cognition\learning.db
set PATH=D:\dsh\node;C:\Users\dorgu\AppData\Local\Python\pythoncore-3.14-64;C:\Windows\System32;C:\Windows

set PY=C:\Users\dorgu\AppData\Local\Python\pythoncore-3.14-64\python.exe
set REPO=D:\dsh\ci\cognitive-investor
rem ⚠️ The date comes from a **separate .cmd** — a `for /f` with nested
rem quotes inside another cmd script silently yields an EMPTY DAY
rem (the summary then matched nothing and the activity section came out blank).
for /f "usebackq delims=" %%d in (`%REPO%\scripts\v3_today.cmd`) do set DAY=%%d
if "%DAY%"=="" (
    echo FATAL: could not resolve today's date >> %OUT%\last.log
    exit /b 1
)
set OUT=D:\dsh\alpha\observe

if not exist "%OUT%\checks" mkdir "%OUT%\checks"

rem ? behaviour summary (the observation deliverable)
%PY% %REPO%\scripts\v3_daily_summary.py --day %DAY% --work-dir D:\dsh\alpha\work --dsh-home D:\dsh\alpha\home --out %OUT%\%DAY%.md > %OUT%\last.log 2>&1

rem ? chain check (is the message path healthy?)
%PY% %REPO%\scripts\v3_check_bridge.py > %OUT%\checks\%DAY%.txt 2>&1

rem ? latency breakdown (is it slow because of the link, or because it's working?)
%PY% %REPO%\scripts\v3_time_breakdown.py >> %OUT%\checks\%DAY%.txt 2>&1

rem ? workspace hygiene (tool reuse - research focus 3.3)
%PY% %REPO%\scripts\v3_workspace_hygiene.py >> %OUT%\checks\%DAY%.txt 2>&1

echo EXIT=%ERRORLEVEL% >> %OUT%\last.log

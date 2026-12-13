@echo off
rem Print today's date as YYYY-MM-DD (locale independent).
rem Kept in a separate file: a `for /f` with nested quotes inside another
rem cmd script is fragile (it silently produced an empty DAY).
C:\Users\dorgu\AppData\Local\Python\pythoncore-3.14-64\python.exe -c "import datetime;print(datetime.date.today().isoformat())"

@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
title Kinopoisk - IMDb
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "P="
for %%V in (15 14 13 12 11 10) do (
    if not defined P if exist "%USERPROFILE%\AppData\Local\Python\pythoncore-3.%%V-64\python.exe" set "P=%USERPROFILE%\AppData\Local\Python\pythoncore-3.%%V-64\python.exe"
    if not defined P if exist "%LOCALAPPDATA%\Programs\Python\Python3%%V\python.exe" set "P=%LOCALAPPDATA%\Programs\Python\Python3%%V\python.exe"
)
if defined P goto direct
py -3 -c "import sys; sys.exit(sys.version_info[:2] < (3,10))" >nul 2>nul
if not errorlevel 1 goto launcher
python -c "import sys; sys.exit(sys.version_info[:2] < (3,10))" >nul 2>nul
if errorlevel 1 goto missing
set "P=python"
:direct
"%P%" -B -X utf8 "%~dp0kinopoisk_imdb.py" %*
goto end
:launcher
py -3 -B -X utf8 "%~dp0kinopoisk_imdb.py" %*
goto end
:missing
echo Python 3.10+ not found. https://www.python.org/downloads/windows/
exit /b 1
:end
set "RESULT=%errorlevel%"
echo.
if not "%RESULT%"=="0" pause
exit /b %RESULT%

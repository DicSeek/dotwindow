@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0" || exit /b 2
set "runtime=py -3.13"
if exist ".venv\Scripts\python.exe" set "runtime=.venv\Scripts\python.exe"
if /i "%~1"=="--setup" goto setup
if /i "%~1"=="--version" goto version
%runtime% -c "import PySide6.QtWidgets,PySide6.QtSvg,sqlite3" >nul 2>nul
if errorlevel 1 (
  echo Install Python 3.13 and run the installation steps in README.md.
  if /i not "%~1"=="--self-test" pause
  exit /b 1
)
if /i "%~1"=="--self-test" goto selftest
if /i "%~1"=="--api" goto api
if not "%~1"=="" goto usage
%runtime% -X utf8 -B -m windowbridge.workspace
if not errorlevel 1 exit /b 0
pause
exit /b 1

:api
if not "%~3"=="" goto usage
if "%~2"=="" goto manual
if /i not "%~2"=="--api-auto-approve" goto usage
%runtime% -X utf8 -B -m windowbridge.workspace --api --api-auto-approve
exit /b %errorlevel%

:manual
%runtime% -X utf8 -B -m windowbridge.workspace --api
exit /b %errorlevel%

:selftest
%runtime% -X utf8 -B -m windowbridge.workspace --self-test
exit /b %errorlevel%

:setup
%runtime% -X utf8 -B -m windowbridge.config
exit /b %errorlevel%

:version
%runtime% -X utf8 -B -c "from windowbridge import __version__; print(__version__)"
exit /b %errorlevel%

:usage
echo DotWindow.cmd [--setup ^| --version ^| --self-test ^| --api [--api-auto-approve]]
exit /b 2

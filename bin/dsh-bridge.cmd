@echo off
setlocal
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set "BRIDGE_PY=%~dp0dsh-bridge.py"
if not exist "%BRIDGE_PY%" (
  echo [dsh-bridge] Missing sibling script: "%BRIDGE_PY%" 1>&2
  exit /b 1
)
rem Probe order: DSH_BRIDGE_PYTHON, then python, then py -3.
rem Each candidate must actually run import sys, so WindowsApps stubs are skipped.
if not defined DSH_BRIDGE_PYTHON goto :try_python
if not exist "%DSH_BRIDGE_PYTHON%" goto :try_python
"%DSH_BRIDGE_PYTHON%" -c "import sys" >nul 2>nul
if %errorlevel%==0 goto :env_py
:try_python
python -c "import sys" >nul 2>nul
if %errorlevel%==0 goto :use_python
py -3 -c "import sys" >nul 2>nul
if %errorlevel%==0 goto :use_py
echo [dsh-bridge] Python 3 not found. Set DSH_BRIDGE_PYTHON or install Python 3. 1>&2
exit /b 1
:env_py
"%DSH_BRIDGE_PYTHON%" "%BRIDGE_PY%" %*
set "EC=%ERRORLEVEL%"
endlocal & exit /b %EC%
:use_python
python "%BRIDGE_PY%" %*
set "EC=%ERRORLEVEL%"
endlocal & exit /b %EC%
:use_py
py -3 "%BRIDGE_PY%" %*
set "EC=%ERRORLEVEL%"
endlocal & exit /b %EC%

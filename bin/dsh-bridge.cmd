@echo off
setlocal
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set "BRIDGE_PY=%~dp0dsh-bridge.py"
if not exist "%BRIDGE_PY%" (
  echo [dsh-bridge] Missing sibling script: "%BRIDGE_PY%" 1>&2
  exit /b 1
)
if defined DSH_BRIDGE_PYTHON (
  if exist "%DSH_BRIDGE_PYTHON%" goto :env_py
)
where py >nul 2>nul
if %errorlevel%==0 goto :use_py
where python >nul 2>nul
if %errorlevel%==0 goto :use_python
echo [dsh-bridge] Python 3 not found. Set DSH_BRIDGE_PYTHON or install Python 3. 1>&2
exit /b 1
:env_py
"%DSH_BRIDGE_PYTHON%" "%BRIDGE_PY%" %*
exit /b %errorlevel%
:use_py
py -3 "%BRIDGE_PY%" %*
exit /b %errorlevel%
:use_python
python "%BRIDGE_PY%" %*
exit /b %errorlevel%

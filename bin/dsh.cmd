@echo off
setlocal

rem Portable launcher for the DeepSeek Harness CLI.
rem Resolution order: explicit env var, then standard install dirs.
rem No machine specific paths are hardcoded here.

rem 1. Explicit override
if defined DSH_BIN (
  if exist "%DSH_BIN%" (
    call "%DSH_BIN%" %*
    exit /b %errorlevel%
  )
)

rem 2. Standard Windows install locations: per-user first, then machine wide
for %%P in (
  "%LOCALAPPDATA%\Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"
  "%ProgramFiles%\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"
  "C:\Program Files\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"
) do (
  if exist "%%~P" (
    call "%%~P" %*
    exit /b %errorlevel%
  )
)

echo [dsh.cmd] Error: DeepSeek Harness CLI dsh.cmd was not found. 1>&2
echo [dsh.cmd] Set DSH_BIN to your dsh.cmd path, or pass -DshBin to install.ps1. 1>&2
exit /b 1

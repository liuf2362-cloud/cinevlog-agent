@echo off
setlocal
rem Locate a Python interpreter that has pyJianYingDraft installed.
rem Order:
rem   1) %JIANYING_PY%             (explicit override)
rem   2) Doubao sandbox runtime    (author's machine, hash-pinned base)
rem   3) any Doubao sandbox base
rem   4) project .venv
rem   5) python on PATH
set "PY=%JIANYING_PY%"
if not defined PY if exist "%LOCALAPPDATA%\Doubao\User Data\sandbox_runtime\bases\443d029cf52a32ab98529bf54f395ce1\python\python.exe" set "PY=%LOCALAPPDATA%\Doubao\User Data\sandbox_runtime\bases\443d029cf52a32ab98529bf54f395ce1\python\python.exe"
if not defined PY (
  for /d %%D in ("%LOCALAPPDATA%\Doubao\User Data\sandbox_runtime\bases\*") do (
    if not defined PY if exist "%%~fD\python\python.exe" set "PY=%%~fD\python\python.exe"
  )
)
if not defined PY if exist "%~dp0..\.venv\Scripts\python.exe" set "PY=%~dp0..\.venv\Scripts\python.exe"
if not defined PY set "PY=python"

"%PY%" "%~dp0jianying_export.py" %*

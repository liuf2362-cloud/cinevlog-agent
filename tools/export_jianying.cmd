@echo off
set "PY=C:\Users\Administrator\AppData\Local\Doubao\User Data\sandbox_runtime\bases\443d029cf52a32ab98529bf54f395ce1\python\python.exe"
if not exist "%PY%" (
  echo [ERROR] python with pyJianYingDraft not found: %PY%
  exit /b 1
)
"%PY%" "%~dp0jianying_export.py" %*
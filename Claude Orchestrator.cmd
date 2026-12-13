@echo off
title Claude Orchestrator dashboard
cd /d "%~dp0"
python cco.py ui
if errorlevel 1 pause

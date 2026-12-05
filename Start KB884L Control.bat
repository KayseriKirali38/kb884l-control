@echo off
rem Opens the KB884L Control window (no console). Needs Python 3 installed.
cd /d "%~dp0"
start "" pythonw kb884l_control.py

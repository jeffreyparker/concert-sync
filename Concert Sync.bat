@echo off
rem Drag the phone video and the H1 WAV file(s) onto this file together.
rem Keep concert_sync.py in the same folder as this .bat.
uv run "%~dp0concert_sync.py" %*
echo.
pause

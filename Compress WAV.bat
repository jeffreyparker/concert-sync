@echo off
setlocal EnableExtensions
rem Drag one or more recorder WAV files onto this file.
rem Each becomes a lossless WavPack (.wv) next to the original, then is verified.
rem The original WAV is never changed or deleted.

where wavpack >nul 2>nul || (echo WavPack not found. Install the command-line tools from https://www.wavpack.com and add them to PATH. & goto :end)
if "%~1"=="" (echo Drag one or more WAV files onto this file. & goto :end)

set FAIL=0
for %%F in (%*) do call :one "%%~F"
echo.
if %FAIL%==0 (echo All done. Originals are untouched - delete them once you are happy.) else (echo %FAIL% file^(s^) had problems - see above. Originals kept.)
:end
echo.
pause
exit /b

:one
set "SRC=%~1"
set "DST=%~dpn1.wv"
echo.
echo === %~nx1
if /i not "%~x1"==".wav" (echo Skipped: not a .wav file. & set /a FAIL+=1 & exit /b)
if exist "%DST%" (echo Skipped: %~n1.wv already exists. & exit /b)
wavpack -hhx3 -m "%SRC%" "%DST%"
if errorlevel 1 (echo Compression FAILED. & set /a FAIL+=1 & exit /b)
echo Verifying...
wvunpack -vm "%DST%"
if errorlevel 1 (echo Verification FAILED - keep the original. & set /a FAIL+=1 & exit /b)
echo OK: %~n1.wv verified lossless.
exit /b

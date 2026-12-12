@echo off
setlocal
REM Reproducible release build: clean environment, tests, PyInstaller, Inno Setup, smoke tests.
REM The installer is the supported distribution artifact; the raw EXE is an internal build output.
cd /d "%~dp0"

if exist .build-venv rmdir /s /q .build-venv
if exist dist rmdir /s /q dist
if exist build rmdir /s /q build
if exist release rmdir /s /q release
python -m venv .build-venv || goto :fail
call .build-venv\Scripts\activate.bat || goto :fail
python -m pip install --upgrade pip || goto :fail
python -m pip install -r requirements-dev.txt || goto :fail

where ISCC.exe >nul 2>&1 || (
    echo Inno Setup compiler (ISCC.exe) was not found on PATH.
    echo Install Inno Setup 6 and add its app folder to PATH.
    goto :fail
)

echo.
echo === Running tests ===
python -m pytest || goto :fail

echo.
echo === Building executable ===
python -m PyInstaller --clean --noconfirm labmanager.spec || goto :fail
python -m PyInstaller --clean --noconfirm lb.spec || goto :fail

echo.
echo === Smoke-testing the frozen executable ===
dist\LabManager.exe --version || goto :fail
dist\LabManager.exe listener --status || goto :fail
dist\lb.exe version || goto :fail
dist\lb.exe help || goto :fail

if not exist release mkdir release

echo.
echo === Building Inno Setup installer ===
ISCC.exe installer\LabManager.iss || goto :fail

if not exist "release\LabManager-3.2.1-Setup.exe" goto :fail
certutil -hashfile "release\LabManager-3.2.1-Setup.exe" SHA256 > "release\LabManager-3.2.1-Setup.sha256.txt" || goto :fail

echo.
echo NOTE: Sign release\LabManager-3.2.1-Setup.exe with Authenticode before publishing.

echo.
echo Build OK: release\LabManager-3.2.1-Setup.exe (LabManager.exe + lb.exe)
exit /b 0

:fail
echo.
echo BUILD FAILED
exit /b 1

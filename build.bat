@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Venv belum ada. Jalankan dulu:
    echo   python -m venv .venv
    echo   .venv\Scripts\python.exe -m pip install -r requirements.txt pyinstaller
    exit /b 1
)

echo [1/2] Membuat ikon exe (assets\rawm.ico)...
".venv\Scripts\python.exe" -c "import os, tray_app; os.makedirs('assets', exist_ok=True); tray_app.make_icon(100, False).save('assets/rawm.ico', sizes=[(16,16),(24,24),(32,32),(48,48),(64,64)])"
if errorlevel 1 exit /b 1

echo [2/2] Build exe standalone dengan PyInstaller...
".venv\Scripts\pyinstaller.exe" --noconfirm --clean --onefile --windowed ^
  --name "RAWm.Mouse.Battery" ^
  --icon "assets\rawm.ico" ^
  --hidden-import pystray._win32 ^
  --hidden-import pystray._util.win32 ^
  tray_app.py
if errorlevel 1 exit /b 1

echo.
echo Selesai: dist\RAWm.Mouse.Battery.exe
endlocal

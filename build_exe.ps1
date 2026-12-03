# Сборка одного файла dist\CiscoBox.exe (PyInstaller, --onefile).
# Файл сохранён в UTF-8 с BOM, иначе Windows PowerShell 5.1 искажает кириллицу.
# Запуск из корня проекта:  powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$py = ".\.venv\Scripts\python.exe"

& $py -m pip install --quiet pyinstaller
if ($LASTEXITCODE -ne 0) { throw "Не удалось установить PyInstaller" }

& $py tools\make_icon.py build\ciscobox.ico
if ($LASTEXITCODE -ne 0) { throw "Не удалось нарисовать иконку" }

& $py -m PyInstaller --noconfirm --clean --onefile --windowed `
    --name CiscoBox `
    --icon "$PSScriptRoot\build\ciscobox.ico" `
    --specpath build `
    --exclude-module pytest --exclude-module tkinter `
    --exclude-module PySide6.QtWebEngineCore --exclude-module PySide6.QtWebEngineWidgets `
    --exclude-module PySide6.QtPdf --exclude-module PySide6.QtQml --exclude-module PySide6.QtQuick `
    --exclude-module PySide6.QtMultimedia --exclude-module PySide6.Qt3DCore `
    ciscobox.py
if ($LASTEXITCODE -ne 0) { throw "Сборка не удалась" }

Get-Item dist\CiscoBox.exe | Select-Object FullName, @{n = "МБ"; e = { [math]::Round($_.Length / 1MB, 1) } }

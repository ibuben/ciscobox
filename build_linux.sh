#!/usr/bin/env bash
# Сборка одного файла dist/CiscoBox для Linux (PyInstaller, --onefile) и ярлыка для меню.
# Запуск из корня проекта:  ./build_linux.sh
# Собирать нужно на самой старой из целевых систем: бинарник не запустится там,
# где glibc старее, чем на машине сборки.
set -euo pipefail
cd "$(dirname "$0")"
py=.venv/bin/python

if [ ! -x "$py" ]; then
    python3 -m venv .venv
    "$py" -m pip install --quiet -r requirements.txt
fi
"$py" -m pip install --quiet pyinstaller

"$py" tools/make_icon.py build/ciscobox.png

"$py" -m PyInstaller --noconfirm --clean --onefile --windowed \
    --name CiscoBox \
    --specpath build \
    --exclude-module pytest --exclude-module tkinter \
    --exclude-module PySide6.QtWebEngineCore --exclude-module PySide6.QtWebEngineWidgets \
    --exclude-module PySide6.QtPdf --exclude-module PySide6.QtQml --exclude-module PySide6.QtQuick \
    --exclude-module PySide6.QtMultimedia --exclude-module PySide6.Qt3DCore \
    ciscobox.py

cp build/ciscobox.png dist/ciscobox.png
cat > dist/ciscobox.desktop <<'EOF'
[Desktop Entry]
Type=Application
Name=CiscoBox
Comment=Управление коммутаторами Cisco Nexus 3000
Exec=CiscoBox
Icon=ciscobox
Terminal=false
Categories=Network;System;
StartupWMClass=CiscoBox
EOF

ls -lh dist/CiscoBox
echo "Установка для текущего пользователя:"
echo "  install -Dm755 dist/CiscoBox ~/.local/bin/CiscoBox"
echo "  install -Dm644 dist/ciscobox.png ~/.local/share/icons/hicolor/256x256/apps/ciscobox.png"
echo "  install -Dm644 dist/ciscobox.desktop ~/.local/share/applications/ciscobox.desktop"

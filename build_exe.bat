@echo off
rem Build Deflator.exe (single file).  Requires: pip install -r requirements-dev.txt
python make_icon.py
python -m PyInstaller --noconfirm --clean --onefile --windowed --name Deflator --icon deflator.ico ^
  --collect-all rasterio --hidden-import rasterio.sample --hidden-import rasterio._shim ^
  --exclude-module matplotlib --exclude-module scipy --exclude-module pandas --exclude-module IPython ^
  deflator.py
echo.
echo Done: dist\Deflator.exe

@echo off
setlocal
title InstaTracker
echo.
echo  ====================================
echo    InstaTracker - Baslatiliyor...
echo  ====================================
echo.

:: uv, Python 3.14'u ve requirements.txt'teki sabit surumleri kendisi kurar;
:: bilgisayarda Python kurulu olmasi gerekmez. Yoksa bir kez kurulur.
where uv >nul 2>&1
if errorlevel 1 (
    echo [*] uv bulunamadi, kuruluyor ^(tek seferlik^)...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    set "PATH=%USERPROFILE%\.local\bin;%PATH%"
)
where uv >nul 2>&1
if errorlevel 1 (
    echo [HATA] uv kurulamadi. Elle kurun: winget install astral-sh.uv
    pause
    exit /b 1
)

:: Norton HTTPS trafigini kendi koku ile yeniden imzaliyor ve bu kok yalnizca
:: Windows sertifika deposunda. uv'ye o depoya guvenmesini soyluyoruz; boylece
:: sertifika dogrulamasi acik kaliyor (eski --trusted-host dogrulamayi kapatiyordu).
set UV_SYSTEM_CERTS=1

echo [*] Ortam hazirlaniyor (ilk calistirmada bir-iki dakika surebilir)...
echo [*] Hazir olunca tarayicida acilir: http://localhost:8000
echo [*] Durdurmak icin: Ctrl+C
echo.

:: Sayfayi sunucu kendisi acar (backend\main.py): ne zaman hazir oldugunu yalnizca o bilir
set OPEN_PAGE=http://localhost:8000

cd /d "%~dp0backend"
uv run --no-project --python 3.14 --with-requirements requirements.txt -- python -m uvicorn main:app --host 127.0.0.1 --port 8000
if errorlevel 1 (
    echo.
    echo [HATA] Sunucu baslatilamadi veya hatayla kapandi. Yukaridaki mesaja bakin.
)

pause

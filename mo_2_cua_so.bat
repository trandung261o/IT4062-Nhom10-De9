@echo off
rem Mo 2 cua so giao dien de test: AN (chu phong) va BINH (sinh vien).
rem Dat file nay CUNG THU MUC voi exam_gui.py roi bam dup.
rem Doi IP o dong "set SERVER=" neu may ao cua ban khac,
rem hoac chay: mo_2_cua_so.bat 127.0.0.1
cd /d "%~dp0"
set PY=python
where python >nul 2>nul || set PY=py
if "%~1"==":chay" goto chay

set SERVER=192.168.253.128
set PORT=5600
if not "%~1"=="" set SERVER=%~1

rem Moi nguoi mot thu muc rieng de ghi "phong dang thi"
rem (nut "Lam tiep bai thi" khong bi nham ten giua an va binh)
mkdir "%~dp0nguoi_dung\an" 2>nul
mkdir "%~dp0nguoi_dung\binh" 2>nul

start "AN - chu phong" cmd /c ""%~f0" :chay an %SERVER% %PORT%"
start "BINH - sinh vien" cmd /c ""%~f0" :chay binh %SERVER% %PORT%"
goto :eof

:chay
rem %2 = ten, %3 = IP server, %4 = cong
set "USERPROFILE=%~dp0nguoi_dung\%~2"
:lap
echo Dang mo giao dien cua %~2 (server %~3:%~4)...
%PY% exam_gui.py %~3 %~4
echo.
echo Giao dien cua %~2 da dong.
echo Bam phim bat ky de MO LAI giao dien cua %~2, hoac dong cua so nay de thoat.
pause >nul
goto lap

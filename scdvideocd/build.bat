@echo off
rem Builds bin\scdcpk.exe (Cinepak encoder) and bin\asmx.exe (68000 assembler) with MSVC.
setlocal
cd /d "%~dp0"
where cl >nul 2>nul
if errorlevel 1 (
    for /f "usebackq delims=" %%i in (`"%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do (
        call "%%i\VC\Auxiliary\Build\vcvars64.bat" >nul
    )
)
where cl >nul 2>nul
if errorlevel 1 (
    echo MSVC was not found. Install Visual Studio with the C++ workload.
    exit /b 1
)
if not exist bin mkdir bin
if not exist build\scdcpk mkdir build\scdcpk
if not exist build\asmx mkdir build\asmx

set CPK=third_party\scdcpk
set INC=/I%CPK%\src /I%CPK%\third_party\tilepalquant
cl /nologo /O2 /W3 /D_CRT_SECURE_NO_WARNINGS %INC% /Fobuild\scdcpk\ /c %CPK%\src\main.c %CPK%\src\cin.c %CPK%\src\audio.c %CPK%\src\input.c %CPK%\src\vq.c %CPK%\src\par.c || exit /b 1
cl /nologo /O2 /W3 /EHsc /std:c++14 /D_CRT_SECURE_NO_WARNINGS %INC% /Fobuild\scdcpk\ /c %CPK%\src\tpq.cpp %CPK%\third_party\tilepalquant\quant.cpp || exit /b 1
link /nologo /OUT:bin\scdcpk.exe build\scdcpk\*.obj || exit /b 1

cl /nologo /O2 /W1 /D_CRT_SECURE_NO_WARNINGS /D_CRT_NONSTDC_NO_WARNINGS /Ithird_party\asmx\compat /Fobuild\asmx\ third_party\asmx\src\*.c /Febin\asmx.exe || exit /b 1
echo Built bin\scdcpk.exe and bin\asmx.exe

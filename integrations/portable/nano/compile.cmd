@echo off
setlocal EnableExtensions DisableDelayedExpansion
if not defined STRATA_NANO_ARCH exit /b 1
if defined STRATA_VSDEV call "%STRATA_VSDEV%" -arch=x64 -host_arch=x64
if errorlevel 1 exit /b 1
set "PATH=%CUDA_PATH%\bin;%PATH%"
cmake -S src\engine\src\nemochonk -B out -G Ninja -DCMAKE_BUILD_TYPE=Release -DNEMOCHONK_VERSION=0.1.83 "-DCMAKE_CUDA_ARCHITECTURES=%STRATA_NANO_ARCH%" -DNEMOCHONK_PTXAS_VERBOSE=ON "-DCMAKE_CXX_FLAGS=/utf-8 /EHsc /DWIN32 /D_WINDOWS" "-DCMAKE_CUDA_FLAGS=-Xcompiler=/utf-8"
if errorlevel 1 exit /b 1
cmake --build out --target strata-nemochonk nc_unit_test --parallel 3
if errorlevel 1 exit /b 1
mt.exe -nologo -manifest src\utf8.manifest -outputresource:out\strata-nemochonk.exe;#1
if errorlevel 1 exit /b 1
cl /nologo /LD /utf-8 /O2 /EHsc /std:c++20 /Isrc\engine\src\nemochonk src\tekken_bridge.cpp /Fe:out\tekken_bridge.dll
exit /b %errorlevel%

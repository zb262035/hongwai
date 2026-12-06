# Compile and run a minimal Win32 program to validate compiler, headers and linker.
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/enter_p0_msvc.ps1"
$p0ProbeRoot = 'C:/hongwai-next-tools/compiler-probe'
New-Item -ItemType Directory -Path $p0ProbeRoot -Force | Out-Null
$p0Source = "$p0ProbeRoot/probe.c"
'#include <windows.h>
#include <stdio.h>
int main(void) { SYSTEM_INFO info; GetNativeSystemInfo(&info); puts("MSVC and Windows SDK link/run OK"); return info.wProcessorArchitecture == PROCESSOR_ARCHITECTURE_AMD64 ? 0 : 1; }' | Set-Content -LiteralPath $p0Source -Encoding ascii
$p0Cl = (Get-Command cl.exe -ErrorAction Stop).Source
& $p0Cl /nologo /W4 /WX $p0Source "/Fo$p0ProbeRoot/probe.obj" "/Fe$p0ProbeRoot/probe.exe" /link /MACHINE:X64
if ($LASTEXITCODE -ne 0) { throw "MSVC compile/link failed: $LASTEXITCODE" }
& "$p0ProbeRoot/probe.exe"
if ($LASTEXITCODE -ne 0) { throw "Compiler probe failed: $LASTEXITCODE" }
[ordered]@{ passed=$true; compiler=$p0Cl; sdk=$env:WindowsSDKVersion; architecture='x64'; source_sha256=(Get-FileHash -LiteralPath $p0Source -Algorithm SHA256).Hash.ToLower(); executable_sha256=(Get-FileHash -LiteralPath "$p0ProbeRoot/probe.exe" -Algorithm SHA256).Hash.ToLower(); checked_utc=[DateTime]::UtcNow.ToString('o') } | ConvertTo-Json | Set-Content -LiteralPath "$p0ProbeRoot/receipt.json" -Encoding utf8

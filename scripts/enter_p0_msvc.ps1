# Dot-source after installing Build Tools. Only modifies the current process.
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/enter_p0.ps1"
$p0VsDev = 'C:/hongwai-next-tools/vs2022/Common7/Tools/VsDevCmd.bat'
if (-not (Test-Path -LiteralPath $p0VsDev)) { throw 'VS 2022 Build Tools is not installed yet' }
$p0CmdLine = '"' + $p0VsDev + '" -no_logo -arch=x64 -host_arch=x64 >nul && set'
$p0Variables = & "$env:SystemRoot/System32/cmd.exe" /d /s /c $p0CmdLine
if ($LASTEXITCODE -ne 0) { throw "VsDevCmd failed: $LASTEXITCODE" }
foreach ($p0Variable in $p0Variables) {
    $p0Split = $p0Variable.IndexOf('=')
    if ($p0Split -gt 0) {
        [Environment]::SetEnvironmentVariable($p0Variable.Substring(0,$p0Split),$p0Variable.Substring($p0Split+1),'Process')
    }
}
# VsDevCmd may point VCPKG_ROOT at the VS-bundled copy; keep the pinned clone.
$env:VCPKG_ROOT = "$P0Tools/vcpkg"
$env:VCPKG_DEFAULT_TRIPLET = 'x64-windows-static'
$env:VCPKG_DEFAULT_HOST_TRIPLET = 'x64-windows-static'
$env:VCPKG_VISUAL_STUDIO_PATH = 'C:/hongwai-next-tools/vs2022'
if (-not $env:VCPKG_MAX_CONCURRENCY) { $env:VCPKG_MAX_CONCURRENCY = '4' }
if (-not $env:CARGO_BUILD_JOBS) { $env:CARGO_BUILD_JOBS = '4' }
Write-Host 'MSVC x64 and Windows SDK environment loaded for this process.'

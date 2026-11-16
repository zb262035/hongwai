# Process-local build environment. Dot-source this file in a development terminal.
$P0Tools = 'C:/hongwai-next-tools'
$env:CARGO_HOME = "$P0Tools/cargo"
$env:RUSTUP_HOME = "$P0Tools/rustup"
$env:PUB_CACHE = "$P0Tools/pub-cache"
$env:VCPKG_ROOT = "$P0Tools/vcpkg"
$env:LIBCLANG_PATH = "$P0Tools/llvm/bin"
$env:FLUTTER_SUPPRESS_ANALYTICS = 'true'
$env:PATH = "$P0Tools/cargo/bin;$P0Tools/flutter/bin;$P0Tools/llvm/bin;$env:PATH"
Write-Host 'P0 environment set for this process only. Legacy Python environment is unchanged.'

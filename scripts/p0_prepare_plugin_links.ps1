# Prepare only project-local directory junctions. No system settings or privileges needed.
$ErrorActionPreference = 'Stop'
$p0Project = 'C:/hongwai-next-rustdesk/flutter'
$p0Cache = [IO.Path]::GetFullPath('C:/hongwai-next-tools/pub-cache').TrimEnd('\') + '\'
$p0Plugins = Get-Content -Raw -LiteralPath "$p0Project/.flutter-plugins-dependencies" | ConvertFrom-Json
$p0Links = @()
foreach ($p0Platform in @('windows','linux')) {
    if (-not (Test-Path -LiteralPath "$p0Project/$p0Platform")) { continue }
    $p0LinkRoot = [IO.Path]::GetFullPath("$p0Project/$p0Platform/flutter/ephemeral/.plugin_symlinks")
    New-Item -ItemType Directory -Path $p0LinkRoot -Force | Out-Null
    foreach ($p0Plugin in $p0Plugins.plugins.$p0Platform) {
        if ($p0Plugin.name -notmatch '^[A-Za-z0-9_-]+$') { throw 'Unexpected plugin name' }
        $p0Target = [IO.Path]::GetFullPath([string]$p0Plugin.path).TrimEnd('\')
        if (-not $p0Target.StartsWith($p0Cache,[StringComparison]::OrdinalIgnoreCase) -or -not [IO.Directory]::Exists($p0Target)) { throw "Unexpected plugin target: $p0Target" }
        $p0Link = Join-Path $p0LinkRoot $p0Plugin.name
        if (-not (Test-Path -LiteralPath $p0Link)) { New-Item -ItemType Junction -Path $p0Link -Target $p0Target | Out-Null }
        $p0Item = Get-Item -LiteralPath $p0Link -Force
        if ($p0Item.LinkType -notin @('Junction','SymbolicLink')) { throw "Plugin path is not a link: $p0Link" }
        $p0Links += [ordered]@{ platform=$p0Platform; name=$p0Plugin.name; link=$p0Link; target=$p0Target; kind=$p0Item.LinkType }
    }
}
[IO.File]::WriteAllText('C:/hongwai-next-tools/downloads/plugin-links-receipt.json', ($p0Links | ConvertTo-Json -Depth 5), [Text.UTF8Encoding]::new($false))
Write-Output "Prepared $($p0Links.Count) project-local plugin links"

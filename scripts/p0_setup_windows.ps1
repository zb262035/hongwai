$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSEdition -eq 'Desktop') { $env:PSModulePath = "$PSHOME/Modules;${env:ProgramFiles}/WindowsPowerShell/Modules" }
$p0Root = 'C:/hongwai-next-tools'
$p0Report = [ordered]@{ started_utc=[DateTime]::UtcNow.ToString('o'); stage='starting'; install_directory="$p0Root/vs2022"; legacy_directory_touched=$false }
$p0StatusPath = "$p0Root/downloads/windows-setup-status.json"
function Save-P0Status { [IO.File]::WriteAllText($p0StatusPath, ($p0Report | ConvertTo-Json -Depth 8), [Text.UTF8Encoding]::new($false)) }
try {
    $p0Installer = "$p0Root/downloads/vs_Setup-latest.exe"
    $p0Signature = Get-AuthenticodeSignature -LiteralPath $p0Installer
    if ($p0Signature.Status -ne 'Valid' -or $p0Signature.SignerCertificate.Subject -notmatch 'CN=Microsoft Corporation') { throw 'Microsoft installer signature validation failed' }
    $p0Report.stage = 'installing-build-tools'; Save-P0Status
    $p0Process = Start-Process -FilePath $p0Installer -ArgumentList @('--quiet','--wait','--norestart','--installPath',"$p0Root/vs2022",'--channelUri','https://aka.ms/vs/17/release/channel','--productId','Microsoft.VisualStudio.Product.BuildTools','--add','Microsoft.VisualStudio.Workload.VCTools','--includeRecommended','--nocache') -WindowStyle Hidden -PassThru -Wait
    $p0Report.installer_exit = $p0Process.ExitCode
    if ($p0Process.ExitCode -notin @(0,3010)) { throw "Build Tools installer failed: $($p0Process.ExitCode)" }
    $p0Report.system_settings_changed = $false
    $p0Report.stage = 'completed'
} catch {
    $p0Report.stage = 'failed'
    $p0Report.error = $_.Exception.Message
} finally {
    $p0Report.updated_utc = [DateTime]::UtcNow.ToString('o')
    Save-P0Status
}

# A recorded failure must also fail the calling shell.
if ($p0Report.stage -ne 'completed') { exit 1 }
exit 0

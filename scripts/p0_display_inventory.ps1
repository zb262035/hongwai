# Read-only current-session inventory; display bounds may be DPI-virtualized.
param([string]$OutputPath)
Add-Type -AssemblyName System.Windows.Forms
$p0Screens = @([System.Windows.Forms.Screen]::AllScreens | ForEach-Object {
    [ordered]@{ name=$_.DeviceName; primary=$_.Primary; x=$_.Bounds.X; y=$_.Bounds.Y; width=$_.Bounds.Width; height=$_.Bounds.Height }
})
$p0MonitorError = $null
try {
    $p0Connections = @(Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorConnectionParams -ErrorAction Stop | Select-Object Active,VideoOutputTechnology)
} catch {
    $p0Connections = @()
    $p0MonitorError = $_.Exception.Message
}
$p0Report = [ordered]@{
    captured_utc=[DateTime]::UtcNow.ToString('o')
    session_screen_count=$p0Screens.Count
    screens=$p0Screens
    monitor_connections=$p0Connections
    monitor_query_error=$p0MonitorError
    note='Current-session observation only. Bounds may be DPI-virtualized; names are not stable connector identities. This does not prove physical resolution, panel count or multi-output acceptance.'
}
$p0Json = $p0Report | ConvertTo-Json -Depth 6
if ($OutputPath) { [IO.File]::WriteAllText([IO.Path]::GetFullPath($OutputPath), $p0Json, [Text.UTF8Encoding]::new($false)) }
$p0Json

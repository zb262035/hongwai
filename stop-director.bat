@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
cd /d "%~dp0"

echo 正在停止 C:\hongwai-next 隔离导播服务（不影响旧版 C:\hongwai）...
powershell.exe -NoLogo -NoProfile -Command "$ErrorActionPreference='SilentlyContinue'; $root=[IO.Path]::GetFullPath('C:\hongwai-next').ToLowerInvariant(); function Get-DirectorProcs { Get-CimInstance Win32_Process | Where-Object { if ($_.ProcessId -eq $PID) { return $false }; $exe=($_.ExecutablePath + '').ToLowerInvariant(); $cmd=($_.CommandLine + '').ToLowerInvariant(); ($_.Name -ieq 'hongwai-director.exe' -and $exe.StartsWith($root + '\')) -or ($_.Name -ieq 'python.exe' -and $cmd.Contains('hongwai-next') -and ($cmd.Contains('run_director_stack.py') -or $cmd.Contains('start_dev.py') -or $cmd.Contains('ppt_com_worker.py'))) } }; $targets=@(Get-DirectorProcs); if ($targets.Count -eq 0) { Write-Host '[提示] 当前没有运行中的 C:\hongwai-next 导播服务。'; exit 0 }; $sup=$targets | Where-Object { ($_.CommandLine + '').ToLowerInvariant().Contains('run_director_stack.py') }; foreach ($p in $sup) { Stop-Process -Id $p.ProcessId -Force; Write-Host ('已停止监管进程 PID=' + $p.ProcessId) }; Start-Sleep -Milliseconds 1200; $remain=@(Get-DirectorProcs); foreach ($p in $remain) { Stop-Process -Id $p.ProcessId -Force; Write-Host ('已清理子进程 ' + $p.Name + ' PID=' + $p.ProcessId) }; Write-Host '[完成] 导播服务已全部停止。'"
pause
exit /b 0

# stop_zombie_guard.ps1 -- stop the background guard started by start_zombie_guard.ps1 (stop file first,
# then the pid from logs\zombie_guard.pid if it is still alive).
$root = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root 'logs'
$pidPath = Join-Path $logDir 'zombie_guard.pid'
$stopPath = Join-Path $logDir 'zombie_guard.stop'
Set-Content -LiteralPath $stopPath -Value 'stop' -Encoding ASCII
$pid_ = 0
if(Test-Path -LiteralPath $pidPath){ $pid_ = [int](Get-Content -LiteralPath $pidPath -ErrorAction SilentlyContinue | Select-Object -First 1) }
for($i = 0; $i -lt 12; $i++){
    if(-not $pid_ -or -not (Get-Process -Id $pid_ -ErrorAction SilentlyContinue)){ break }
    Start-Sleep -Seconds 1
}
if($pid_ -and (Get-Process -Id $pid_ -ErrorAction SilentlyContinue)){
    $p = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $pid_)
    if($p.CommandLine -match 'explorer_zombie_guard'){ Stop-Process -Id $pid_ -Confirm:$false; Write-Output ("killed pid={0}" -f $pid_) }
    else { Write-Output ("pid={0} is not the guard, left alone" -f $pid_) }
}
Remove-Item -LiteralPath $stopPath, $pidPath -ErrorAction SilentlyContinue
Write-Output 'guard stopped'
Get-Content -LiteralPath (Join-Path $logDir 'zombie_guard.log') -Tail 2 -ErrorAction SilentlyContinue

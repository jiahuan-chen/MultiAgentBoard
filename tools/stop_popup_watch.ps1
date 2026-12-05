# 停止 tools\catch_noassoc_popup.ps1 启动的监听器（只杀自己记录的 pid）
$root = Split-Path -Parent $PSScriptRoot
$pidFile = Join-Path $root 'logs\noassoc_popup_watch.pid'
if (-not (Test-Path $pidFile)) { Write-Host 'no watcher pid file'; exit 0 }
$watchPid = [int](Get-Content $pidFile -Raw).Trim()
$p = Get-Process -Id $watchPid -ErrorAction SilentlyContinue
if ($p -and $p.ProcessName -like 'powershell*') {
  Stop-Process -Id $watchPid -Force
  Remove-Item $pidFile -Force
  Write-Host ("stopped watcher pid={0}" -f $watchPid)
} else {
  Write-Host ("pid {0} is not a live powershell process; nothing to stop" -f $watchPid)
  Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
}

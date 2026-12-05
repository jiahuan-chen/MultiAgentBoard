# start_zombie_guard.ps1 -- start tools\explorer_zombie_guard.ps1 in the background (hidden), pass extra
# parameters through. Example:  .\start_zombie_guard.ps1 -IntervalSec 10 -NoClose
param([int]$IntervalSec = 5, [switch]$NoClose, [switch]$NoDialogClose)
$root = Split-Path -Parent $PSScriptRoot
$pidPath = Join-Path $root 'logs\zombie_guard.pid'
if(Test-Path -LiteralPath $pidPath){
    $old = [int](Get-Content -LiteralPath $pidPath -ErrorAction SilentlyContinue | Select-Object -First 1)
    if($old -and (Get-Process -Id $old -ErrorAction SilentlyContinue)){ Write-Output ("already running pid={0}" -f $old); return }
}
$guard = Join-Path $PSScriptRoot 'explorer_zombie_guard.ps1'
$exe = (Get-Process -Id $PID).Path
$args = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', ('"' + $guard + '"'), '-IntervalSec', "$IntervalSec")
if($NoClose){ $args += '-NoClose' }
if($NoDialogClose){ $args += '-NoDialogClose' }
$p = Start-Process -FilePath $exe -ArgumentList $args -WindowStyle Hidden -PassThru
Start-Sleep -Seconds 3
Write-Output ("started pid={0} exe={1}" -f $p.Id, $exe)
Get-Content -LiteralPath (Join-Path $root 'logs\zombie_guard.log') -Tail 2 -ErrorAction SilentlyContinue

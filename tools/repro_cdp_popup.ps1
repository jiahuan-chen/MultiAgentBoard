# repro_cdp_popup.ps1 -- reproduce the "Explorer.EXE no association" popup burst in a controlled way.
#
# What it does: ask the board (same code path as the "start browser" button of the CDP panel) to
# launch a CDP browser on a throw-away port with a throw-away profile, then measure, for WaitSec:
#   - how many "Explorer.EXE" dialogs appeared           (the symptom)
#   - what the Unknown catch-all logger recorded         (target + caller, only when the handler is installed in Log mode)
#   - how many AppResolver scans Explorer logged         (= ShellExecute attempts inside explorer.exe)
# Afterwards the browser is stopped and the throw-away profile is deleted.
#
# Needs:  tools\unknown_catchall.ps1 -Action Install -Mode Log   (so attempts are logged instead of popping up)
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param(
    [int]$Port = 9797,
    [int]$WaitSec = 45,
    [string]$Board = 'http://127.0.0.1:8765'
)

Add-Type -Namespace R -Name W -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
'@

function Get-DialogCount {
    $script:n = 0
    $cb = [R.W+EnumWindowsProc]{ param($h,$l)
        $c = New-Object System.Text.StringBuilder 256; [void][R.W]::GetClassName($h,$c,256)
        if($c.ToString() -eq '#32770'){
            $t = New-Object System.Text.StringBuilder 256; [void][R.W]::GetWindowText($h,$t,256)
            if($t.ToString() -eq 'Explorer.EXE'){ $script:n++ }
        }
        return $true }
    [void][R.W]::EnumWindows($cb,[IntPtr]::Zero)
    return $script:n
}

$root = Split-Path -Parent $PSScriptRoot
$ulog = Join-Path $root 'logs\unknown_open.log'
$profile = Join-Path $root ('.cdp-profiles\p' + $Port)

function Get-LogLines { if(Test-Path -LiteralPath $ulog){ @(Get-Content -LiteralPath $ulog) } else { @() } }

$t0 = Get-Date
$dialogs0 = Get-DialogCount
$lines0 = @(Get-LogLines).Count
Write-Output ("t0={0:HH:mm:ss}  dialogs_before={1}  log_lines_before={2}" -f $t0, $dialogs0, $lines0)

try {
    $resp = Invoke-RestMethod -Method Post -Uri ($Board + '/cdp/browser/start') -ContentType 'application/json' -Body (@{port=$Port} | ConvertTo-Json) -TimeoutSec 30
    Write-Output ("start response: " + ($resp | ConvertTo-Json -Compress))
} catch {
    Write-Output ("start FAILED: " + $_.Exception.Message)
    exit 1
}

Start-Sleep -Seconds $WaitSec

$dialogs1 = Get-DialogCount
$lines = Get-LogLines
$newLines = @($lines | Select-Object -Skip $lines0)
try {
    $scans = @(Get-WinEvent -FilterHashtable @{LogName='Microsoft-Windows-Shell-Core/Operational'; Id=28017; StartTime=$t0} -ErrorAction Stop).Count
} catch { $scans = 0 }

Write-Output ("t1={0:HH:mm:ss}  dialogs_after={1}  appresolver_scans={2}  new_log_lines={3}" -f (Get-Date), $dialogs1, $scans, $newLines.Count)
foreach($l in $newLines){ Write-Output ("   LOG " + $l) }

# ---- cleanup: stop the throw-away browser and delete its profile ----
try { $null = Invoke-RestMethod -Method Post -Uri ($Board + '/cdp/browser/stop') -ContentType 'application/json' -Body (@{port=$Port} | ConvertTo-Json) -TimeoutSec 15 } catch { Write-Output ("stop endpoint: " + $_.Exception.Message) }
Start-Sleep -Seconds 3
$left = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'msedge.exe' -and $_.CommandLine -like ('*' + $profile + '*') })
if($left.Count){
    $left | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Write-Output ("killed leftover edge processes: " + ($left.ProcessId -join ','))
    Start-Sleep -Seconds 2
}
if(Test-Path -LiteralPath $profile){
    Remove-Item -LiteralPath $profile -Recurse -Force -ErrorAction SilentlyContinue
    Write-Output ("profile removed: " + $profile + "  still_exists=" + (Test-Path -LiteralPath $profile))
}
if($newLines.Count -gt 0){ exit 10 }   # 10 = culprit recorded in the log
if(($dialogs1 - $dialogs0) -gt 0){ exit 11 }   # 11 = dialogs appeared but the catch-all did not see them (not a file-type target)
exit 0

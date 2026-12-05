# commit_probe.ps1 -- run a real "git add + commit" under a high-frequency observer.
#
# Known fact: on this machine every git commit in the repo is followed within ~1 s by an
# "Explorer.EXE: no association" popup coming from explorer.exe itself. This script records
# everything that starts between the commit and the reaction:
#   - new processes (pid, parent, full command line), sampled every ~120 ms
#   - "Explorer.EXE" dialogs appearing
#   - lines written by the Unknown catch-all logger (target + caller of the open attempt)
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param(
    [string]$Repo = 'C:\Users\Windows\Desktop\MultiAgentBoard',
    [string[]]$Paths = @(),
    [string]$Message = 'probe',
    [int]$PreSec = 4,
    [int]$PostSec = 15
)

$logs = Join-Path $Repo 'logs'
$ulog = Join-Path $logs 'unknown_open.log'
$out = Join-Path $logs 'commit_probe.log'

$observer = {
    param($outFile, $ulogFile, $stopFile)
    Add-Type -Namespace P -Name W -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
'@
    $script:dl = 0
    $cb = [P.W+EnumWindowsProc]{ param($h,$l)
        $c = New-Object System.Text.StringBuilder 256; [void][P.W]::GetClassName($h,$c,256)
        if($c.ToString() -eq '#32770'){
            $t = New-Object System.Text.StringBuilder 256; [void][P.W]::GetWindowText($h,$t,256)
            if($t.ToString() -eq 'Explorer.EXE'){ $script:dl++ }
        }
        return $true }
    $seen = @{}
    foreach($p in Get-Process){ $seen[[int]$p.Id] = $true }
    $lastDl = -1
    $lastLines = -1
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while(-not (Test-Path -LiteralPath $stopFile)){
        $stamp = (Get-Date).ToString('HH:mm:ss.fff')
        # dialogs
        $script:dl = 0
        [void][P.W]::EnumWindows($cb,[IntPtr]::Zero)
        if($script:dl -ne $lastDl){
            Add-Content -LiteralPath $outFile -Value ("{0}  DIALOGS  count={1}" -f $stamp, $script:dl)
            $lastDl = $script:dl
        }
        # logger lines
        $n = 0
        if(Test-Path -LiteralPath $ulogFile){ $n = @(Get-Content -LiteralPath $ulogFile).Count }
        if($n -ne $lastLines){
            if($lastLines -ge 0){ Add-Content -LiteralPath $outFile -Value ("{0}  LOGGER   new lines {1} -> {2}" -f $stamp, $lastLines, $n) }
            $lastLines = $n
        }
        # new processes
        foreach($p in Get-Process){
            $id = [int]$p.Id
            if(-not $seen.ContainsKey($id)){
                $seen[$id] = $true
                $t0 = (Get-Date).ToString('HH:mm:ss.fff')
                $cmd = ''
                $par = ''
                try {
                    $w = Get-CimInstance Win32_Process -Filter "ProcessId=$id" -ErrorAction Stop
                    if($w){ $cmd = [string]$w.CommandLine; $par = [string]$w.ParentProcessId; $st = $w.CreationDate.ToString('HH:mm:ss.fff') } else { $st = '<gone>' }
                } catch { $st = '?' }
                if($cmd.Length -gt 420){ $cmd = $cmd.Substring(0,420) + '...' }
                Add-Content -LiteralPath $outFile -Value ("{0}  PROC  started={1} pid={2} parent={3} {4} :: {5}" -f $stamp, $st, $id, $par, $p.ProcessName, $cmd)
            }
        }
        Start-Sleep -Milliseconds 60
    }
    Add-Content -LiteralPath $outFile -Value ("{0}  OBSERVER stopped" -f (Get-Date).ToString('HH:mm:ss.fff'))
}

if(Test-Path -LiteralPath $out){ Remove-Item -LiteralPath $out -Force }
$stopFile = Join-Path $logs 'commit_probe.stop'
if(Test-Path -LiteralPath $stopFile){ Remove-Item -LiteralPath $stopFile -Force }
$job = Start-ThreadJob -ScriptBlock $observer -ArgumentList $out, $ulog, $stopFile
Start-Sleep -Seconds $PreSec

$t = Get-Date
Add-Content -LiteralPath $out -Value ("{0}  === git add ===" -f $t.ToString('HH:mm:ss.fff'))
$addOut = & git -C $Repo add @Paths 2>&1
Add-Content -LiteralPath $out -Value ("{0}  === git commit ===" -f (Get-Date).ToString('HH:mm:ss.fff'))
$comOut = & git -C $Repo commit -q -m $Message 2>&1
$hash = (& git -C $Repo log --format='%h %ad' --date=format:'%H:%M:%S' -1) 2>&1
Add-Content -LiteralPath $out -Value ("{0}  === commit done: {1} ===" -f (Get-Date).ToString('HH:mm:ss.fff'), ($hash -join ' '))

Start-Sleep -Seconds $PostSec
Set-Content -LiteralPath $stopFile -Value 'stop'
Wait-Job $job -Timeout 10 | Out-Null
Receive-Job $job -ErrorAction SilentlyContinue | Out-Null
Remove-Job $job -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath $stopFile -Force -ErrorAction SilentlyContinue

Write-Output ("git add output   : " + (($addOut | Out-String).Trim() -replace '\s+',' '))
Write-Output ("git commit output: " + (($comOut | Out-String).Trim() -replace '\s+',' '))
Write-Output ("HEAD             : " + ($hash -join ' '))
Write-Output "--- probe timeline (logs\commit_probe.log) ---"
Get-Content -LiteralPath $out | ForEach-Object { "  " + $_ }

# burst_probe.ps1 -- WHERE does a burst of file changes trigger the "Explorer.EXE no association" popup?
# Steps (each followed by a settle time, then the probe files are deleted):
#   S1 single file directly on the Desktop
#   S2 burst (300 files) inside the Desktop tree (repo logs dir)
#   S3 burst on D: outside the Desktop tree
#   S4 new folder directly on the Desktop
#   S5 burst under the knowledge inbox (Documents on D:)
#   S6 burst under D:\Downloads (an Explorer window is open on it)
# A background observer records every new "Explorer.EXE" dialog (thread start time) and new processes.
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([int]$N = 300, [int]$SettleSec = 8, [int]$AfterCleanupSec = 6, [switch]$SkipInbox, [switch]$SkipDownloads)

$root = Split-Path -Parent $PSScriptRoot
$logs = Join-Path $root 'logs'
$out = Join-Path $logs 'burst_probe.log'
$stopFile = Join-Path $logs 'burst_probe.stop'
if(Test-Path -LiteralPath $out){ Remove-Item -LiteralPath $out -Force }
if(Test-Path -LiteralPath $stopFile){ Remove-Item -LiteralPath $stopFile -Force }

$observer = {
    param($outFile, $stopFile)
    Add-Type -Namespace B -Name W -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
[DllImport("kernel32.dll")] public static extern IntPtr OpenThread(uint access, bool inherit, uint tid);
[DllImport("kernel32.dll")] public static extern bool GetThreadTimes(IntPtr h, out long c, out long e, out long k, out long u);
[DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
'@
    $script:found = @{}
    $cb = [B.W+EnumWindowsProc]{ param($h,$l)
        $c = New-Object System.Text.StringBuilder 256; [void][B.W]::GetClassName($h,$c,256)
        if($c.ToString() -eq '#32770'){
            $t = New-Object System.Text.StringBuilder 256; [void][B.W]::GetWindowText($h,$t,256)
            if($t.ToString() -eq 'Explorer.EXE'){ $script:found[[int64]$h] = $true }
        }
        return $true }
    $seenDlg = @{}
    $seenProc = @{}
    foreach($p in Get-Process){ $seenProc[[int]$p.Id] = $true }
    while(-not (Test-Path -LiteralPath $stopFile)){
        $stamp = (Get-Date).ToString('HH:mm:ss.fff')
        $script:found = @{}
        [void][B.W]::EnumWindows($cb,[IntPtr]::Zero)
        foreach($h in $script:found.Keys){
            if(-not $seenDlg.ContainsKey($h)){
                $seenDlg[$h] = $true
                $p = 0; $tid = [B.W]::GetWindowThreadProcessId([IntPtr]$h,[ref]$p)
                $created = '?'
                $th = [B.W]::OpenThread(0x0800, $false, $tid)
                if($th -ne [IntPtr]::Zero){ $a=0L;$b=0L;$x=0L;$y=0L; if([B.W]::GetThreadTimes($th,[ref]$a,[ref]$b,[ref]$x,[ref]$y)){ $created = ([datetime]::FromFileTime($a)).ToString('HH:mm:ss.fff') }; [void][B.W]::CloseHandle($th) }
                Add-Content -LiteralPath $outFile -Value ("{0}  NEW-DIALOG  created={1} pid={2} tid={3}" -f $stamp, $created, $p, $tid)
            }
        }
        foreach($p in Get-Process){
            $id = [int]$p.Id
            if(-not $seenProc.ContainsKey($id)){
                $seenProc[$id] = $true
                $n = $p.ProcessName
                if($n -match '^(dllhost|explorer|cmd|conhost|rundll32|OpenWith|OneDrive|powershell|pwsh|SearchProtocolHost|SearchFilterHost|WerFault|svchost|python|git)$'){
                    $cmd = ''
                    $par = ''
                    try { $w = Get-CimInstance Win32_Process -Filter "ProcessId=$id" -ErrorAction Stop; if($w){ $cmd = [string]$w.CommandLine; $par = [string]$w.ParentProcessId } } catch {}
                    if($cmd.Length -gt 200){ $cmd = $cmd.Substring(0,200) + '...' }
                    Add-Content -LiteralPath $outFile -Value ("{0}  PROC  pid={1} parent={2} {3} :: {4}" -f $stamp, $id, $par, $n, $cmd)
                }
            }
        }
        Start-Sleep -Milliseconds 60
    }
}
$job = Start-ThreadJob -ScriptBlock $observer -ArgumentList $out, $stopFile
Start-Sleep -Seconds 3

function Mark([string]$s){ Add-Content -LiteralPath $out -Value ("{0}  === {1} ===" -f (Get-Date).ToString('HH:mm:ss.fff'), $s) }
function Burst([string]$dir, [int]$count){
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    for($i = 0; $i -lt $count; $i++){ [System.IO.File]::WriteAllText((Join-Path $dir ('f{0:d4}.pb' -f $i)), 'x') }
}
$mark0 = (Get-Date).ToString('HH:mm:ss.fff')
Mark "S1 single file on Desktop"
$f1 = 'C:\Users\Windows\Desktop\zz_probe_doubao.txt'
[System.IO.File]::WriteAllText($f1, 'probe')
Start-Sleep -Seconds $SettleSec
Remove-Item -LiteralPath $f1 -Force -ErrorAction SilentlyContinue
Mark "S1 cleanup"
Start-Sleep -Seconds $AfterCleanupSec

Mark "S2 burst inside Desktop tree"
$d2 = Join-Path $logs 'probe_burst'
Burst $d2 $N
Start-Sleep -Seconds $SettleSec
Remove-Item -LiteralPath $d2 -Recurse -Force -ErrorAction SilentlyContinue
Mark "S2 cleanup"
Start-Sleep -Seconds $AfterCleanupSec

Mark "S3 burst on D: outside Desktop tree"
$d3 = 'D:\Agents\Workspace\Doubao\probe_burst'
Burst $d3 $N
Start-Sleep -Seconds $SettleSec
Remove-Item -LiteralPath $d3 -Recurse -Force -ErrorAction SilentlyContinue
Mark "S3 cleanup"
Start-Sleep -Seconds $AfterCleanupSec

Mark "S4 new folder directly on Desktop"
$d4 = 'C:\Users\Windows\Desktop\zz_probe_dir'
New-Item -ItemType Directory -Path $d4 -Force | Out-Null
Start-Sleep -Seconds $SettleSec
Remove-Item -LiteralPath $d4 -Recurse -Force -ErrorAction SilentlyContinue
Mark "S4 cleanup"
Start-Sleep -Seconds $AfterCleanupSec

if(-not $SkipInbox -and (Test-Path -LiteralPath 'D:\Documents\knowledge\inbox')){
    Mark "S5 burst under knowledge inbox"
    $d5 = 'D:\Documents\knowledge\inbox\probe_burst'
    Burst $d5 $N
    Start-Sleep -Seconds $SettleSec
    Remove-Item -LiteralPath $d5 -Recurse -Force -ErrorAction SilentlyContinue
    Mark "S5 cleanup"
    Start-Sleep -Seconds $AfterCleanupSec
}
if(-not $SkipDownloads -and (Test-Path -LiteralPath 'D:\Downloads')){
    Mark "S6 burst under D:\Downloads"
    $d6 = 'D:\Downloads\probe_burst'
    Burst $d6 $N
    Start-Sleep -Seconds $SettleSec
    Remove-Item -LiteralPath $d6 -Recurse -Force -ErrorAction SilentlyContinue
    Mark "S6 cleanup"
    Start-Sleep -Seconds $AfterCleanupSec
}

Set-Content -LiteralPath $stopFile -Value 'stop'
Wait-Job $job -Timeout 10 | Out-Null
Receive-Job $job -ErrorAction SilentlyContinue | Out-Null
Remove-Job $job -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath $stopFile -Force -ErrorAction SilentlyContinue
Write-Output ("probe started {0}" -f $mark0)
Get-Content -LiteralPath $out | ForEach-Object { "  " + $_ }

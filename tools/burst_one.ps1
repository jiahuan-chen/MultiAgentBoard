# burst_one.ps1 -- create a burst of same-type files in ONE directory, wait, delete, and report what happened.
# Reports: new "Explorer.EXE" dialogs (thread start time) and new logger lines (target + caller).
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param(
    [Parameter(Mandatory=$true)][string]$Dir,
    [int]$N = 300,
    [string]$Ext = '.pb',
    [string]$Prefix = 'f',
    [int]$WaitSec = 14,
    [switch]$Keep
)
Add-Type -Namespace BO -Name W -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
[DllImport("kernel32.dll")] public static extern IntPtr OpenThread(uint access, bool inherit, uint tid);
[DllImport("kernel32.dll")] public static extern bool GetThreadTimes(IntPtr h, out long c, out long e, out long k, out long u);
[DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
'@
function Get-Dlgs {
    $script:dl = @{}
    $cb = [BO.W+EnumWindowsProc]{ param($h,$l)
        $c = New-Object System.Text.StringBuilder 256; [void][BO.W]::GetClassName($h,$c,256)
        if($c.ToString() -eq '#32770'){
            $t = New-Object System.Text.StringBuilder 256; [void][BO.W]::GetWindowText($h,$t,256)
            if($t.ToString() -eq 'Explorer.EXE'){ $script:dl[[int64]$h] = $true }
        }
        return $true }
    [void][BO.W]::EnumWindows($cb,[IntPtr]::Zero)
    return $script:dl
}
function Get-DlgTime([int64]$h){
    $p = 0; $tid = [BO.W]::GetWindowThreadProcessId([IntPtr]$h,[ref]$p)
    $th = [BO.W]::OpenThread(0x0800, $false, $tid)
    $s = '?'
    if($th -ne [IntPtr]::Zero){ $a=0L;$b=0L;$x=0L;$y=0L; if([BO.W]::GetThreadTimes($th,[ref]$a,[ref]$b,[ref]$x,[ref]$y)){ $s = ([datetime]::FromFileTime($a)).ToString('HH:mm:ss.fff') }; [void][BO.W]::CloseHandle($th) }
    return $s
}
$ulog = Join-Path (Split-Path -Parent $PSScriptRoot) 'logs\unknown_open.log'
$before = Get-Dlgs
$lines0 = 0
if(Test-Path -LiteralPath $ulog){ $lines0 = @(Get-Content -LiteralPath $ulog).Count }
New-Item -ItemType Directory -Path $Dir -Force | Out-Null
$t0 = Get-Date
$sw = [System.Diagnostics.Stopwatch]::StartNew()
for($i = 0; $i -lt $N; $i++){ [System.IO.File]::WriteAllText((Join-Path $Dir ('{0}{1:d4}{2}' -f $Prefix, $i, $Ext)), 'x') }
Write-Output ("burst: {0} files x {1} in {2}  written in {3} ms at {4:HH:mm:ss.fff}" -f $N, $Ext, $Dir, $sw.ElapsedMilliseconds, $t0)
Start-Sleep -Seconds $WaitSec
$after = Get-Dlgs
$new = @($after.Keys | Where-Object { -not $before.ContainsKey($_) })
foreach($h in $new){ Write-Output ("  NEW-DIALOG created={0}" -f (Get-DlgTime $h)) }
if(-not $Keep){ Remove-Item -LiteralPath $Dir -Recurse -Force -ErrorAction SilentlyContinue; Write-Output ("cleanup at {0:HH:mm:ss.fff}: dir exists={1}" -f (Get-Date), (Test-Path -LiteralPath $Dir)) }
Start-Sleep -Seconds 8
$after2 = Get-Dlgs
foreach($h in @($after2.Keys | Where-Object { -not $before.ContainsKey($_) -and $new -notcontains $_ })){ Write-Output ("  NEW-DIALOG after cleanup created={0}" -f (Get-DlgTime $h)) }
Write-Output "logger lines (new):"
if(Test-Path -LiteralPath $ulog){ Get-Content -LiteralPath $ulog | Select-Object -Skip $lines0 | ForEach-Object { "   " + $_ } }

# explorer_zombie_guard.ps1 -- watch File Explorer windows, log what happens right before a window
# turns "zombie" (the shell can no longer tell which folder it is in), and close such windows before
# they raise the "no association" dialog. Also clears leftover Explorer.EXE dialogs.
#
# Root cause family (see HANDOFF.md): a window inside the WPS cloud-drive namespace (Cloud Files sync
# root + desktop namespace entry rewritten by WPS on every full restart) loses its location; every bulk
# file change under the Desktop tree then triggers explorerframe!CheckAndReNavigateToParentTask ->
# CShellExecute fails -> dialog.
#
#   default              : watch + close zombie windows + close Explorer.EXE dialogs
#   -NoClose             : do not close zombie windows (observe only)
#   -NoDialogClose       : do not close Explorer.EXE dialogs
#   -IntervalSec N        : polling interval (default 5)
#   -MaxMinutes N        : exit after N minutes (default 0 = until stop file / stop script)
# Stop: tools\stop_zombie_guard.ps1   (or create logs\zombie_guard.stop)
# Log:  logs\zombie_guard.log          Pid: logs\zombie_guard.pid
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param(
    [int]$IntervalSec = 5,
    [switch]$NoClose,
    [switch]$NoDialogClose,
    [int]$MaxMinutes = 0
)
$root  = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root 'logs'
if(-not (Test-Path -LiteralPath $logDir)){ New-Item -ItemType Directory -Path $logDir | Out-Null }
$logPath  = Join-Path $logDir 'zombie_guard.log'
$pidPath  = Join-Path $logDir 'zombie_guard.pid'
$stopPath = Join-Path $logDir 'zombie_guard.stop'

Add-Type -Namespace ZG -Name W -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint msg, IntPtr w, IntPtr l);
[DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
[DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
[DllImport("advapi32.dll", CharSet=CharSet.Unicode)] public static extern int RegOpenKeyEx(UIntPtr hKey, string sub, int opt, int sam, out IntPtr res);
[DllImport("advapi32.dll")] public static extern int RegQueryInfoKey(IntPtr h, IntPtr cls, IntPtr clsLen, IntPtr r, IntPtr subKeys, IntPtr maxSub, IntPtr maxCls, IntPtr vals, IntPtr maxValName, IntPtr maxValLen, IntPtr sd, out long lastWrite);
[DllImport("advapi32.dll")] public static extern int RegCloseKey(IntPtr h);
'@

function Write-Log([string]$msg){
    $line = ("{0:MM-dd HH:mm:ss}  {1}" -f (Get-Date), $msg)
    Add-Content -LiteralPath $logPath -Value $line -Encoding UTF8
}
function Get-Title([int64]$h){
    $sb = New-Object System.Text.StringBuilder 512
    [void][ZG.W]::GetWindowText([IntPtr]$h, $sb, 512)
    return $sb.ToString()
}
function Get-KeyTime([string]$hive, [string]$sub){
    $h = [UIntPtr]::Zero
    if($hive -eq 'HKCU'){ $h = [UIntPtr]::new([uint32]2147483649) } else { $h = [UIntPtr]::new([uint32]2147483650) }
    $res = [IntPtr]::Zero
    if([ZG.W]::RegOpenKeyEx($h, $sub, 0, 0x20019, [ref]$res) -ne 0){ return '<missing>' }
    $lw = 0L
    [void][ZG.W]::RegQueryInfoKey($res, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [ref]$lw)
    [void][ZG.W]::RegCloseKey($res)
    return ([datetime]::FromFileTime($lw)).ToString('MM-dd HH:mm:ss')
}
# WPS cloud-drive namespace registration + sync root: rewritten by WPS on a full restart (qingrestart).
$watchKeys = [ordered]@{
    'clsid22_hkcu' = @('HKCU', 'Software\Classes\CLSID\{EEEEFCF7-867B-4FA2-9ABD-884CF531B622}')
    'clsid22_hklm' = @('HKLM', 'Software\Classes\CLSID\{EEEEFCF7-867B-4FA2-9ABD-884CF531B622}')
    'clsid20_hklm' = @('HKLM', 'Software\Classes\CLSID\{EEEEFCF7-867B-4FA2-9ABD-884CF531B620}')
    'nav22_hkcu'   = @('HKCU', 'Software\Microsoft\Windows\CurrentVersion\Explorer\Desktop\NameSpace\{EEEEFCF7-867B-4FA2-9ABD-884CF531B622}')
    'syncroot'     = @('HKLM', 'SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\SyncRootManager\WPSCloudProvider!S-1-5-21-4212524278-2249440719-460862091-1001!603915818!WPS云盘')
}
function Get-KeyState {
    $s = @{}
    foreach($n in $watchKeys.Keys){ $s[$n] = Get-KeyTime $watchKeys[$n][0] $watchKeys[$n][1] }
    return $s
}
$cloudPrefix = 'D:\Cache\WPS Cloud\'

Set-Content -LiteralPath $pidPath -Value $PID -Encoding ASCII
Remove-Item -LiteralPath $stopPath -ErrorAction SilentlyContinue
Write-Log ("GUARD start pid={0} interval={1}s noClose={2} noDialogClose={3}" -f $PID, $IntervalSec, [bool]$NoClose, [bool]$NoDialogClose)

$knownProcs = @{}
foreach($p in (Get-Process -Name wps, wpscloudsvr, explorer -ErrorAction SilentlyContinue)){ $knownProcs[[int]$p.Id] = $true }
$lastKeyState = Get-KeyState
$cloudWins = @{}      # hwnd -> title, windows currently inside the WPS cloud tree
$lastAlive = Get-Date
$startAt = Get-Date
$lastTick = Get-Date

while($true){
    if(Test-Path -LiteralPath $stopPath){ Write-Log 'GUARD stop file found -> exit'; break }
    if($MaxMinutes -gt 0 -and ((Get-Date) - $startAt).TotalMinutes -ge $MaxMinutes){ Write-Log 'GUARD max minutes reached -> exit'; break }
    Start-Sleep -Seconds $IntervalSec
    $tickStart = Get-Date

    # 1) new WPS / explorer processes since the previous tick (who restarted what)
    $cur = @{}
    foreach($p in (Get-Process -Name wps, wpscloudsvr, explorer -ErrorAction SilentlyContinue)){
        $cur[[int]$p.Id] = $true
        if(-not $knownProcs.ContainsKey([int]$p.Id)){
            $cl = ''
            try { $cl = [string](Get-CimInstance Win32_Process -Filter ("ProcessId=" + $p.Id) -ErrorAction Stop).CommandLine } catch {}
            if($cl.Length -gt 220){ $cl = $cl.Substring(0, 220) + '...' }
            Write-Log ("PROC new {0} pid={1} cmd={2}" -f $p.ProcessName, $p.Id, $cl)
        }
    }
    foreach($id in @($knownProcs.Keys)){ if(-not $cur.ContainsKey($id)){ Write-Log ("PROC gone pid={0}" -f $id) } }
    $knownProcs = $cur

    # 2) WPS namespace registration rewritten?
    $ks = Get-KeyState
    foreach($n in $watchKeys.Keys){
        if($ks[$n] -ne $lastKeyState[$n]){ Write-Log ("REG rewritten {0} -> {1}" -f $n, $ks[$n]) }
    }
    $lastKeyState = $ks

    # 3) explorer windows
    $seen = @{}
    try {
        $sh = New-Object -ComObject Shell.Application
        foreach($w in @($sh.Windows())){
            $h = [int64]$w.HWND
            $seen[$h] = $true
            $path = ''; $name = ''
            try { $path = [string]$w.Document.Folder.Self.Path } catch {}
            try { $name = [string]$w.LocationName } catch {}
            $title = (Get-Title $h) -replace ' - 文件资源管理器$', ''
            $zombie = ([string]::IsNullOrEmpty($path) -and -not [string]::IsNullOrEmpty($title))
            if($path.StartsWith($cloudPrefix, [StringComparison]::OrdinalIgnoreCase)){
                if(-not $cloudWins.ContainsKey($h)){ $cloudWins[$h] = $title; Write-Log ("CLOUDWIN open hwnd={0} title=[{1}] path=[{2}]" -f $h, $title, $path) }
            } elseif($cloudWins.ContainsKey($h)){ $cloudWins.Remove($h) | Out-Null; Write-Log ("CLOUDWIN left hwnd={0} title=[{1}]" -f $h, $title) }
            if($zombie){
                Write-Log ("ZOMBIE hwnd={0} title=[{1}] locationName=[{2}] path=[{3}] cloudBefore={4}" -f $h, $title, $name, $path, $cloudWins.ContainsKey($h))
                if($cloudWins.ContainsKey($h)){ $cloudWins.Remove($h) | Out-Null }
                if(-not $NoClose){
                    [void][ZG.W]::PostMessage([IntPtr]$h, 0x0010, [IntPtr]::Zero, [IntPtr]::Zero)
                    Write-Log ("ZOMBIE closed hwnd={0}" -f $h)
                }
            }
        }
    } catch { Write-Log ("WINDOW enumerate error: " + $_.Exception.Message) }
    foreach($h in @($cloudWins.Keys)){ if(-not $seen.ContainsKey($h)){ $cloudWins.Remove($h) | Out-Null; Write-Log ("CLOUDWIN gone hwnd={0}" -f $h) } }

    # 4) leftover Explorer.EXE "no association" dialogs
    $script:dialogs = New-Object System.Collections.ArrayList
    $cb = [ZG.W+EnumWindowsProc]{ param($hw, $l)
        $c = New-Object System.Text.StringBuilder 256; [void][ZG.W]::GetClassName($hw, $c, 256)
        if($c.ToString() -eq '#32770' -and [ZG.W]::IsWindowVisible($hw)){
            $t = New-Object System.Text.StringBuilder 256; [void][ZG.W]::GetWindowText($hw, $t, 256)
            if($t.ToString() -eq 'Explorer.EXE'){ [void]$script:dialogs.Add([int64]$hw) }
        }
        return $true }
    try { [void][ZG.W]::EnumWindows($cb, [IntPtr]::Zero) } catch {}
    foreach($d in $script:dialogs){
        if($NoDialogClose){ Write-Log ("DIALOG present hwnd={0} (not closed)" -f $d) }
        else {
            [void][ZG.W]::PostMessage([IntPtr]$d, 0x0010, [IntPtr]::Zero, [IntPtr]::Zero)
            Write-Log ("DIALOG closed hwnd={0}" -f $d)
        }
    }

    if(((Get-Date) - $lastAlive).TotalMinutes -ge 30){
        Write-Log ("ALIVE explorerWindows={0} cloudWindows={1}" -f $seen.Count, $cloudWins.Count)
        $lastAlive = Get-Date
    }
    $lastTick = $tickStart
}
Remove-Item -LiteralPath $pidPath -ErrorAction SilentlyContinue
Write-Log 'GUARD exit'

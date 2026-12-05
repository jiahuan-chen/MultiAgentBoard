# explorer_window_check.ps1 -- list File Explorer windows and flag "zombie" ones (the shell cannot tell
# which folder they are in). A zombie window makes Explorer's CheckAndReNavigateToParentTask run on every
# mass file change under the Desktop tree and raise the "no association" dialog (root cause found 2026-12-06).
#   default          : list only
#   -CloseZombies    : send WM_CLOSE to flagged windows
#   -CloseDialogs    : send WM_CLOSE to leftover "Explorer.EXE" dialogs in the main explorer process
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([switch]$CloseZombies, [switch]$CloseDialogs)
Add-Type -Namespace EW -Name N -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint msg, IntPtr w, IntPtr l);
[DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
'@
$sh = New-Object -ComObject Shell.Application
$rows = New-Object System.Collections.ArrayList
foreach($w in @($sh.Windows())){
    $path = ''; $name = ''
    try { $path = [string]$w.Document.Folder.Self.Path } catch {}
    try { $name = [string]$w.Document.Folder.Self.Name } catch {}
    $loc = ''; try { $loc = [string]$w.LocationName } catch {}
    $title = New-Object System.Text.StringBuilder 512; [void][EW.N]::GetWindowText([IntPtr][int64]$w.HWND, $title, 512)
    $t = $title.ToString() -replace ' - 文件资源管理器$', ''
    $zombie = ([string]::IsNullOrEmpty($path) -and -not [string]::IsNullOrEmpty($t))
    $exists = ''
    if($path){ $exists = Test-Path -LiteralPath $path }
    [void]$rows.Add([pscustomobject]@{ Hwnd = [int64]$w.HWND; Title = $t; Name = $name; Path = $path; Exists = $exists; Zombie = $zombie })
}
$closed = 0
foreach($r in $rows){
    $flag = if($r.Zombie){ '  <== ZOMBIE (location unknown to the shell)' } else { '' }
    Write-Output ("hwnd={0,-9} title=[{1}] path=[{2}] exists=[{3}]{4}" -f $r.Hwnd, $r.Title, $r.Path, $r.Exists, $flag)
    if($r.Zombie -and $CloseZombies){ if([EW.N]::PostMessage([IntPtr]$r.Hwnd, 0x0010, [IntPtr]::Zero, [IntPtr]::Zero)){ $closed++; Write-Output ("   -> WM_CLOSE sent") } }
}
$z = @($rows | Where-Object { $_.Zombie }).Count
Write-Output ("explorer windows: {0}, zombie: {1}" -f $rows.Count, $z)
if($CloseDialogs){
    $script:dc = 0
    $cb = [EW.N+EnumWindowsProc]{ param($h,$l)
        $c = New-Object System.Text.StringBuilder 256; [void][EW.N]::GetClassName($h,$c,256)
        if($c.ToString() -eq '#32770'){
            $t = New-Object System.Text.StringBuilder 256; [void][EW.N]::GetWindowText($h,$t,256)
            $p = 0; [void][EW.N]::GetWindowThreadProcessId($h,[ref]$p)
            $proc = Get-Process -Id $p -ErrorAction SilentlyContinue
            if($t.ToString() -eq 'Explorer.EXE' -and $proc -and $proc.ProcessName -eq 'explorer'){
                if([EW.N]::PostMessage($h, 0x0010, [IntPtr]::Zero, [IntPtr]::Zero)){ $script:dc++ }
            }
        }
        return $true }
    [void][EW.N]::EnumWindows($cb,[IntPtr]::Zero)
    Write-Output ("leftover Explorer.EXE dialogs closed: {0}" -f $script:dc)
}

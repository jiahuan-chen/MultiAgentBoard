# shnotify_probe.ps1 -- fire shell change notifications by API (NO file is created/changed) and report
# whether Explorer raises the "no association" dialog. Separates "Desktop full refresh" from "file content".
#   T1 SHCNE_UPDATEDIR  on Desktop root        (what an event overflow degrades to)
#   T2 SHCNE_UPDATEDIR  on Desktop\MultiAgentBoard (single-item refresh, like S4)
#   T3 SHCNE_UPDATEITEM on one Desktop .lnk    (single item)
#   T4 SHCNE_ASSOCCHANGED                      (what the association fix scripts already fire)
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([string[]]$Only = @('T1','T2','T3','T4'), [int]$WaitSec = 12)
Add-Type -Namespace SP -Name W -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
[DllImport("kernel32.dll")] public static extern IntPtr OpenThread(uint access, bool inherit, uint tid);
[DllImport("kernel32.dll")] public static extern bool GetThreadTimes(IntPtr h, out long c, out long e, out long k, out long u);
[DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
[DllImport("shell32.dll", CharSet=CharSet.Unicode)] public static extern void SHChangeNotify(uint id, uint flags, string a, string b);
'@
function Get-Dlgs {
    $script:dl = @{}
    $cb = [SP.W+EnumWindowsProc]{ param($h,$l)
        $c = New-Object System.Text.StringBuilder 256; [void][SP.W]::GetClassName($h,$c,256)
        if($c.ToString() -eq '#32770'){
            $t = New-Object System.Text.StringBuilder 256; [void][SP.W]::GetWindowText($h,$t,256)
            if($t.ToString() -eq 'Explorer.EXE'){ $script:dl[[int64]$h] = $true }
        }
        return $true }
    [void][SP.W]::EnumWindows($cb,[IntPtr]::Zero)
    return $script:dl
}
function Get-DlgTime([int64]$h){
    $p = 0; $tid = [SP.W]::GetWindowThreadProcessId([IntPtr]$h,[ref]$p)
    $th = [SP.W]::OpenThread(0x0800, $false, $tid)
    $s = '?'
    if($th -ne [IntPtr]::Zero){ $a=0L;$b=0L;$x=0L;$y=0L; if([SP.W]::GetThreadTimes($th,[ref]$a,[ref]$b,[ref]$x,[ref]$y)){ $s = ([datetime]::FromFileTime($a)).ToString('HH:mm:ss.fff') }; [void][SP.W]::CloseHandle($th) }
    return $s
}
$desk = 'C:\Users\Windows\Desktop'
$steps = [ordered]@{
    T1 = @{ id = 0x1000; flags = 0x0005; a = $desk; b = $null; note = 'UPDATEDIR Desktop root' }
    T2 = @{ id = 0x1000; flags = 0x0005; a = (Join-Path $desk 'MultiAgentBoard'); b = $null; note = 'UPDATEDIR Desktop\MultiAgentBoard' }
    T3 = @{ id = 0x2000; flags = 0x0005; a = (Join-Path $desk 'Visual Studio Code.lnk'); b = $null; note = 'UPDATEITEM one Desktop .lnk' }
    T4 = @{ id = 0x08000000; flags = 0x0000; a = $null; b = $null; note = 'ASSOCCHANGED' }
}
foreach($k in $Only){
    if(-not $steps.Contains($k)){ Write-Output "unknown step $k"; continue }
    $s = $steps[$k]
    $before = Get-Dlgs
    [void][SP.W]::SHChangeNotify([uint32]$s.id, [uint32]$s.flags, [string]$s.a, [string]$s.b)
    $t = Get-Date
    Start-Sleep -Seconds $WaitSec
    $after = Get-Dlgs
    $new = @($after.Keys | Where-Object { -not $before.ContainsKey($_) })
    Write-Output ("{0} {1,-40} fired {2:HH:mm:ss.fff} -> new dialogs: {3}" -f $k, $s.note, $t, $new.Count)
    foreach($h in $new){ Write-Output ("     created={0}" -f (Get-DlgTime $h)) }
}

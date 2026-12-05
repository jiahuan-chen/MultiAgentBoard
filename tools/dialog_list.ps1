# dialog_list.ps1 -- list every "Explorer.EXE" no-association dialog with visibility, position,
# owning process, thread id and thread creation time (= when the open attempt happened).
# Read-only. ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([int]$Tail = 40)
Add-Type -Namespace D -Name W -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
[DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
[DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
[DllImport("user32.dll")] public static extern IntPtr GetWindow(IntPtr h, uint cmd);
[StructLayout(LayoutKind.Sequential)] public struct RECT { public int L,T,R,B; }
[DllImport("kernel32.dll")] public static extern IntPtr OpenThread(uint access, bool inherit, uint tid);
[DllImport("kernel32.dll")] public static extern bool GetThreadTimes(IntPtr h, out long c, out long e, out long k, out long u);
[DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
'@
$rows = New-Object System.Collections.ArrayList
$cb = [D.W+EnumWindowsProc]{ param($h,$l)
    $c = New-Object System.Text.StringBuilder 256; [void][D.W]::GetClassName($h,$c,256)
    if($c.ToString() -eq '#32770'){
        $t = New-Object System.Text.StringBuilder 256; [void][D.W]::GetWindowText($h,$t,256)
        $p = 0; $tid = [D.W]::GetWindowThreadProcessId($h,[ref]$p)
        $r = New-Object D.W+RECT; [void][D.W]::GetWindowRect($h,[ref]$r)
        $created = $null
        $th = [D.W]::OpenThread(0x0800, $false, $tid)
        if($th -ne [IntPtr]::Zero){
            $a=0L;$b=0L;$x=0L;$y=0L
            if([D.W]::GetThreadTimes($th,[ref]$a,[ref]$b,[ref]$x,[ref]$y)){ $created = [datetime]::FromFileTime($a) }
            [void][D.W]::CloseHandle($th)
        }
        [void]$rows.Add([pscustomobject]@{ Created=$created; Hwnd=$h; Tid=$tid; Pid=$p; Vis=[D.W]::IsWindowVisible($h); X=$r.L; Y=$r.T; Title=$t.ToString(); Owner=[D.W]::GetWindow($h,4) })
    }
    return $true }
[void][D.W]::EnumWindows($cb,[IntPtr]::Zero)
$all = @($rows | Sort-Object Created)
Write-Output ("total Explorer.EXE dialogs: {0}  visible: {1}  hidden: {2}" -f $all.Count, @($all | Where-Object { $_.Vis }).Count, @($all | Where-Object { -not $_.Vis }).Count)
$all | Select-Object -Last $Tail | ForEach-Object {
    $cs = if($_.Created){ $_.Created.ToString('HH:mm:ss.fff') } else { '------------' }
    $pn = (Get-Process -Id $_.Pid -ErrorAction SilentlyContinue).ProcessName
    Write-Output ("  {0}  pid={1}({2}) tid={3,-6} vis={4,-5} @({5},{6}) owner={7}" -f $cs, $_.Pid, $pn, $_.Tid, $_.Vis, $_.X, $_.Y, $_.Owner)
}

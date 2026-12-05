# test_unknown_catchall.ps1 -- live test of the Unknown catch-all (no dialog left behind).
# Opens a throw-away unknown-extension file with verb "open" from THIS process.
#   catch-all works  -> log_unknown_open.ps1 records the target, nothing pops up
#   catch-all fails  -> a "no association" dialog owned by this very process pops up;
#                       the script closes it again (WM_CLOSE) and reports failure
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([int]$WaitSec = 3, [switch]$NoExt)

Add-Type -Namespace T -Name W -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
[DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
[DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint msg, IntPtr w, IntPtr l);
[DllImport("shell32.dll")] public static extern void SHChangeNotify(uint id, uint flags, IntPtr a, IntPtr b);
'@

function Get-NoAssocDialogs {
    $list = New-Object System.Collections.ArrayList
    $cb = [T.W+EnumWindowsProc]{ param($h,$l)
        $c = New-Object System.Text.StringBuilder 256; [void][T.W]::GetClassName($h,$c,256)
        if($c.ToString() -eq '#32770'){
            $t = New-Object System.Text.StringBuilder 256; [void][T.W]::GetWindowText($h,$t,256)
            $p = 0; [void][T.W]::GetWindowThreadProcessId($h,[ref]$p)
            [void]$list.Add([pscustomobject]@{ H=$p; Hwnd=$h; Title=$t.ToString(); Vis=[T.W]::IsWindowVisible($h) })
        }
        return $true }
    [void][T.W]::EnumWindows($cb,[IntPtr]::Zero)
    return $list
}

$logs = Join-Path (Split-Path -Parent $PSScriptRoot) 'logs'
if(-not (Test-Path -LiteralPath $logs)){ New-Item -ItemType Directory -Path $logs -Force | Out-Null }
$target = Join-Path $logs 'diag.zqx7diag'
if($NoExt){ $target = Join-Path $logs 'diag_noext_zqx' }
Set-Content -LiteralPath $target -Value 'diagnostic throw-away file' -Encoding ASCII
$ulog = Join-Path $logs 'unknown_open.log'

[void][T.W]::SHChangeNotify(0x08000000, 0, [IntPtr]::Zero, [IntPtr]::Zero)   # flush association caches
$before = @(Get-NoAssocDialogs)
$beforeSet = @($before | ForEach-Object { $_.Hwnd })

Start-Process -FilePath $target -Verb open
Start-Sleep -Seconds $WaitSec

$after = @(Get-NoAssocDialogs)
$new = @($after | Where-Object { $beforeSet -notcontains $_.Hwnd })
Write-Output ("target      : {0}" -f $target)
Write-Output ("my pid      : {0}" -f $PID)
Write-Output ("new dialogs : {0}" -f $new.Count)
foreach($d in $new){
    Write-Output ("   pid={0} hwnd={1} vis={2} title=[{3}]" -f $d.H,$d.Hwnd,$d.Vis,$d.Title)
    if($d.H -eq $PID){
        [void][T.W]::PostMessage($d.Hwnd, 0x0010, [IntPtr]::Zero, [IntPtr]::Zero)
        Write-Output "   -> owned by this test process, WM_CLOSE sent"
    } else {
        Write-Output "   -> owned by another process, left untouched"
    }
}
Write-Output ("log exists  : {0}" -f (Test-Path -LiteralPath $ulog))
if(Test-Path -LiteralPath $ulog){ Get-Content -LiteralPath $ulog -Tail 5 | ForEach-Object { "   " + $_ } }
Remove-Item -LiteralPath $target -Force -ErrorAction SilentlyContinue
if($new.Count -eq 0){ Write-Output 'RESULT: catch-all ACTIVE (no dialog)'; exit 0 } else { Write-Output 'RESULT: catch-full NOT effective (dialog appeared)'; exit 2 }

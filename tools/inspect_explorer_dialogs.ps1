# 只读检查：当前所有 Explorer.EXE 错误对话框（class #32770），读正文、宿主进程、线程启动时间、位置
$ErrorActionPreference = 'Continue'
Add-Type -AssemblyName UIAutomationClient -ErrorAction SilentlyContinue
Add-Type -AssemblyName UIAutomationTypes -ErrorAction SilentlyContinue
Add-Type @"
using System; using System.Text; using System.Collections.Generic; using System.Runtime.InteropServices;
public static class DlgInspect {
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc p, IntPtr l);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int L, T, R, B; }
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
  public static List<IntPtr> Dialogs() {
    var r = new List<IntPtr>();
    EnumWindows(delegate(IntPtr h, IntPtr l) {
      if (!IsWindowVisible(h)) return true;
      StringBuilder sb = new StringBuilder(64); GetClassName(h, sb, 64);
      if (sb.ToString() != "#32770") return true;
      StringBuilder tb = new StringBuilder(256); GetWindowText(h, tb, 256);
      if (tb.ToString() == "Explorer.EXE") r.Add(h);
      return true;
    }, IntPtr.Zero);
    return r;
  }
}
"@
$dlgs = [DlgInspect]::Dialogs()
Write-Host ("explorer dialogs visible now: {0}" -f $dlgs.Count)
foreach ($h in $dlgs) {
  $ownerPid = 0
  $tid = [DlgInspect]::GetWindowThreadProcessId($h, [ref]$ownerPid)
  $proc = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
  $rect = New-Object DlgInspect+RECT
  [void][DlgInspect]::GetWindowRect($h, [ref]$rect)
  $th = $null
  if ($proc) { $th = $proc.Threads | Where-Object { $_.Id -eq $tid } | Select-Object -First 1 }
  $thStart = if ($th) { $th.StartTime.ToString('MM-dd HH:mm:ss') } else { '?' }
  Write-Host ("--- hwnd={0} owner pid={1} ({2}) tid={3} threadStarted={4} rect=({5},{6})-({7},{8})" -f $h, $ownerPid, $(if($proc){$proc.ProcessName}else{'?'}), $tid, $thStart, $rect.L, $rect.T, $rect.R, $rect.B)
  try {
    $el = [System.Windows.Automation.AutomationElement]::FromHandle($h)
    $all = $el.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
    $texts = @()
    foreach ($e in $all) { $n = $e.Current.Name; if ($n -and $n.Trim().Length -gt 0) { $texts += ($e.Current.ControlType.ProgrammaticName + ':' + $n) } }
    Write-Host ("    UIA: " + ($texts -join ' || '))
  } catch { Write-Host ("    UIA failed: " + $_.Exception.Message) }
}
if ($dlgs.Count -eq 0) { Write-Host 'none' }

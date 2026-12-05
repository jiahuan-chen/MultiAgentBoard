# 现场抓「Explorer.EXE 该文件没有与之关联的应用」弹窗的肇事者（只读监听，不改系统）
#
# 原理：该弹窗是 class=#32770、标题 Explorer.EXE 的对话框。每 250ms 枚举一次顶层窗口，
# 发现新弹窗就记录：正文(UIA) + 弹窗线程创建时间 + 弹窗前 N 秒内新启动的进程（完整命令行与父进程）。
# shell 打开文件/深链都会拉起一个短命进程（cmd /c start、explorer.exe、powershell…），
# 所以"弹窗那一刻新出现的进程"基本就是肇事命令。
#
# 已知事实（2026-12-06）：本机 .out/.err/.tmp/.bak/.jsonl/.pid/.toml/.yaml/.ini/.sqlite/.gitignore 均无有效关联，
# DSH 的 CDP 调试目录 D:\Agents\Workspace\DSH\work\board\.cdpdebug\chrome.out|chrome.err 是高危文件。
#
# 用法：powershell -NoProfile -ExecutionPolicy Bypass -File tools\catch_noassoc_popup.ps1
# 结果：logs\noassoc_popup.log   停止：tools\stop_popup_watch.ps1
# 脚本保持 ASCII（兼容 PS5.1 无 BOM 读 UTF-8 的问题），关键字用字符码拼出来。

param([int]$PollMs = 250, [int]$RecentSec = 8)

$ErrorActionPreference = 'Continue'
$root    = Split-Path -Parent $PSScriptRoot
$logDir  = Join-Path $root 'logs'
$log     = Join-Path $logDir 'noassoc_popup.log'
$pidFile = Join-Path $logDir 'noassoc_popup_watch.pid'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
Set-Content -Path $pidFile -Value $PID -Encoding ASCII

$kwAssoc = [string][char]0x5173 + [char]0x8054   # the two CJK chars meaning "association"
try { Add-Type -AssemblyName UIAutomationClient -ErrorAction Stop; Add-Type -AssemblyName UIAutomationTypes -ErrorAction Stop; $uiaOk = $true } catch { $uiaOk = $false }

Add-Type @"
using System; using System.Text; using System.Collections.Generic; using System.Runtime.InteropServices;
public static class WinEnum {
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc p, IntPtr l);
  [DllImport("user32.dll")] public static extern bool EnumChildWindows(IntPtr h, EnumProc p, IntPtr l);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  public static List<IntPtr> ExplorerDialogs() {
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

function W([string]$s) {
  Add-Content -Path $log -Value ("{0}  {1}" -f (Get-Date -Format 'MM-dd HH:mm:ss.fff'), $s) -Encoding UTF8
}

function Get-DialogText([IntPtr]$h) {
  if ($uiaOk) {
    try {
      $el = [System.Windows.Automation.AutomationElement]::FromHandle($h)
      $all = $el.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
      $texts = @()
      foreach ($e in $all) { $n = $e.Current.Name; if ($n -and $n.Trim().Length -gt 0) { $texts += $n } }
      return ($texts -join ' | ')
    } catch { return ('uia-failed: ' + $_.Exception.Message) }
  }
  return 'uia-unavailable'
}

W ("watcher started pid={0} poll={1}ms recent={2}s uia={3}" -f $PID, $PollMs, $RecentSec, $uiaOk)
$seen = @{}

while ($true) {
  try {
    $dialogs = [WinEnum]::ExplorerDialogs()
    foreach ($h in $dialogs) {
      if ($seen.ContainsKey($h)) { continue }
      $seen[$h] = $true
      $txt = Get-DialogText $h
      $kind = if ($txt.Contains($kwAssoc)) { 'NOASSOC' } else { 'OTHER_EXPLORER_ERR' }
      $ownerPid = 0
      $tid = [WinEnum]::GetWindowThreadProcessId($h, [ref]$ownerPid)
      $op = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
      $th = if ($op) { $op.Threads | Where-Object { $_.Id -eq $tid } | Select-Object -First 1 } else { $null }
      $thStart = if ($th) { $th.StartTime.ToString('HH:mm:ss.fff') } else { '?' }
      W ("POPUP kind={0} hwnd={1} host={2}({3}) dialogThreadStarted={4} text={5}" -f $kind, $h, $(if($op){$op.ProcessName}else{'?'}), $ownerPid, $thStart, $txt)
      $cut = (Get-Date).AddSeconds(-$RecentSec)
      $procs = Get-CimInstance Win32_Process | Where-Object { $_.CreationDate -ge $cut -and $_.ProcessId -ne $PID } | Sort-Object CreationDate
      foreach ($p in $procs) {
        $par = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $p.ParentProcessId) -ErrorAction SilentlyContinue
        $parName = if ($par) { $par.Name } else { '?' }
        $cl = $p.CommandLine
        if ($cl -and $cl.Length -gt 600) { $cl = $cl.Substring(0, 600) + '...' }
        W ("  newproc {0:HH:mm:ss.fff} pid={1} parent={2}({3}) {4} :: {5}" -f $p.CreationDate, $p.ProcessId, $p.ParentProcessId, $parName, $p.Name, $cl)
      }
      if (-not $procs) { W "  (no new process in window: caller did an in-process ShellExecute, e.g. os.startfile / [Diagnostics.Process]::Start)" }
    }
    foreach ($k in @($seen.Keys)) {
      if (-not [WinEnum]::IsWindowVisible($k)) { $seen.Remove($k) }
    }
  } catch { W ("error: " + $_) }
  Start-Sleep -Milliseconds $PollMs
}

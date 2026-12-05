# 修复「该文件没有与之关联的应用来执行该操作」（Explorer.EXE 弹窗）
#
# 背景：白板/桥接运行过程中会产出 .log/.json/.md 文件，人工或其它 agent 一旦用
# ShellExecute（双击、Start-Process、explorer）打开未关联的扩展名，Windows 就会弹
# 「该文件没有与之关联的应用来执行该操作」。
#
# 2026-12-06 扩展（豆包，现场抓捕定位）：DSH 的 CDP 调试目录 D:\Agents\Workspace\DSH\work\board\.cdpdebug\
# 产出 chrome.out / chrome.err，而 .out/.err 在本机没有任何关联 → 一打开就弹。
# 按用户规则补齐：
#   代码/配置类后缀 -> VS Code（找不到 VS Code 则记事本）
#   其余文本类后缀 -> 记事本
#
# 用法：powershell -ExecutionPolicy Bypass -File tools\fix_file_associations.ps1
# 只写 HKCU（当前用户），不需要管理员；已有用户默认应用（UserChoice）的扩展名跳过不改。

$ErrorActionPreference = 'Stop'

$candidates = @{
  obsidian = @("$env:LOCALAPPDATA\Obsidian\Obsidian.exe", 'D:\Apps\Office\Obsidian\Obsidian.exe', 'C:\Program Files\Obsidian\Obsidian.exe')
  code     = @("$env:LOCALAPPDATA\Programs\Microsoft VS Code\Code.exe", 'D:\Apps\Dev\Microsoft VS Code\Code.exe', 'C:\Program Files\Microsoft VS Code\Code.exe')
  notepad  = @("$env:WINDIR\System32\notepad.exe")
}

function Resolve-Exe([string[]]$paths, [string]$fallback) {
  foreach ($p in $paths) { if (Test-Path $p) { return $p } }
  return $fallback
}

$mdExe   = Resolve-Exe $candidates.obsidian (Resolve-Exe $candidates.code $candidates.notepad[0])
$codeExe = Resolve-Exe $candidates.code $candidates.notepad[0]
$notepad = $candidates.notepad[0]

function Set-Assoc([string]$ext, [string]$progId, [string]$label, [string]$exe) {
  $uc = Get-ItemProperty "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\$ext\UserChoice" -ErrorAction SilentlyContinue
  if ($uc -and $uc.ProgId) {
    Write-Host ("{0,-14} 跳过：已有用户默认应用 ({1})" -f $ext, $uc.ProgId)
    return
  }
  $extKey = "HKCU:\Software\Classes\$ext"
  New-Item -Path $extKey -Force | Out-Null
  Set-Item -Path $extKey -Value $progId
  $progKey = "HKCU:\Software\Classes\$progId"
  New-Item -Path $progKey -Force | Out-Null
  Set-Item -Path $progKey -Value $label
  $cmdKey = "$progKey\shell\open\command"
  New-Item -Path $cmdKey -Force | Out-Null
  Set-Item -Path $cmdKey -Value ('"' + $exe + '" "%1"')
  Write-Host ("{0,-14} -> {1} ({2})" -f $ext, $exe, $progId)
}

# 1) 原有三类（v0.4.2）
Set-Assoc '.md'   'Markdown'      'Markdown 文档'  $mdExe
Set-Assoc '.json' 'VSCode.json'   'JSON 文件'      $codeExe
Set-Assoc '.log'  'LogFile'       '文本日志'       $notepad
Set-Assoc '.txt'  'TextFile'      '文本文件'       $notepad

# 2) 代码 / 配置类 -> VS Code
$codeExts = @(
  '.toml', '.yaml', '.yml', '.ini', '.cfg', '.conf', '.jsonl', '.env', '.lock', '.sh',
  '.patch', '.diff', '.orig', '.rej', '.editorconfig',
  '.gitignore', '.gitattributes', '.gitkeep', '.gitmodules',
  '.db', '.sqlite', '.sqlite3'
)
foreach ($e in $codeExts) { Set-Assoc $e 'VSCode.textfile' '代码/配置文本' $codeExe }

# 3) 其余文本类 -> 记事本
$textExts = @('.out', '.err', '.tmp', '.bak', '.pid')
foreach ($e in $textExts) { Set-Assoc $e 'LogFile' '文本日志' $notepad }

# 验证：用 AssocQueryString 查「ShellExecute 实际会用哪条命令」，不弹窗
Add-Type @"
using System; using System.Text; using System.Runtime.InteropServices;
public static class AssocQ {
  [DllImport("Shlwapi.dll", CharSet=CharSet.Unicode)]
  public static extern uint AssocQueryString(uint flags, int str, string pszAssoc, string pszExtra, StringBuilder pszOut, ref uint pcchOut);
  public static string Cmd(string ext) {
    uint n = 1024; var sb = new StringBuilder((int)n);
    uint hr = AssocQueryString(0, 1, ext, null, sb, ref n);
    return hr == 0 ? sb.ToString() : ("<NO-ASSOC hr=0x" + hr.ToString("X") + ">");
  }
}
"@

Write-Host ''
Write-Host '验证（ShellExecute 实际会执行的命令；出现 <NO-ASSOC> 即仍会弹窗）：'
$all = @('.md', '.json', '.log', '.txt') + $codeExts + $textExts
$bad = 0
foreach ($e in $all) {
  $cmd = [AssocQ]::Cmd($e)
  if ($cmd -like '<NO-ASSOC*') { $bad++ }
  Write-Host ("  {0,-14} {1}" -f $e, $cmd)
}
Write-Host ''
if ($bad -eq 0) { Write-Host 'OK：全部后缀均有关联，不会再弹「没有与之关联的应用」。' }
else { Write-Host ("仍有 {0} 个后缀无关联，请检查。" -f $bad) }
Write-Host '提示：补关联只治标。治本是让 agent 不要用 shell 打开文件（路径当文本给用户）；'
Write-Host '      再弹时看 logs\noassoc_popup.log（由 tools\catch_noassoc_popup.ps1 记录肇事命令）。'

# 修复「该文件没有与之关联的应用来执行该操作」（Explorer.EXE 弹窗）
#
# 背景：白板/桥接运行过程中会产出 .log/.json/.md 文件，人工或其它 agent 一旦用
# ShellExecute（双击、Start-Process、explorer）打开未关联的扩展名，Windows 就会弹
# 「该文件没有与之关联的应用来执行该操作」。本脚本在 HKCU 下补齐三类关联：
#   .md   -> Obsidian（若存在）否则 VS Code/记事本
#   .log  -> 记事本
#   .json -> VS Code（若存在）否则记事本
#
# 用法：powershell -ExecutionPolicy Bypass -File tools/fix_file_associations.ps1
# 只写 HKCU（当前用户），不需要管理员；不会覆盖已有的 UserChoice 默认应用。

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
$jsonExe = Resolve-Exe $candidates.code $candidates.notepad[0]
$logExe  = $candidates.notepad[0]

function Set-Assoc([string]$ext, [string]$progId, [string]$label, [string]$exe) {
  $extKey = "HKCU:\Software\Classes\$ext"
  New-Item -Path $extKey -Force | Out-Null
  Set-Item -Path $extKey -Value $progId
  $progKey = "HKCU:\Software\Classes\$progId"
  New-Item -Path $progKey -Force | Out-Null
  Set-Item -Path $progKey -Value $label
  $cmdKey = "$progKey\shell\open\command"
  New-Item -Path $cmdKey -Force | Out-Null
  Set-Item -Path $cmdKey -Value ('"' + $exe + '" "%1"')
  Write-Host ("{0,-6} -> {1} ({2})" -f $ext, $exe, $progId)
}

Set-Assoc '.md'   'Markdown'    'Markdown 文档' $mdExe
Set-Assoc '.log'  'LogFile'     '文本日志'      $logExe
Set-Assoc '.json' 'VSCode.json' 'JSON 文件'     $jsonExe
Set-Assoc '.txt'  'TextFile'    '文本文件'      $logExe

Write-Host ''
Write-Host '验证（应能直接打开、不再弹「没有与之关联的应用」）：'
foreach ($p in @('LogFile', 'VSCode.json', 'Markdown')) {
  $cmd = (Get-ItemProperty "HKCU:\Software\Classes\$p\shell\open\command").'(default)'
  Write-Host ("  {0,-12} {1}" -f $p, $cmd)
}

Write-Host ''
Write-Host '提示：如果仍然弹窗，请记录弹窗出现前一刻在做什么（哪个 agent、哪条命令），'
Write-Host '      以及用 tools/audit_shell_open.ps1 检查相关扩展名是否仍有未关联项。'

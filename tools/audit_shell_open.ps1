# 体检：哪些扩展名/协议没有关联应用（可能触发 Explorer 的「没有与之关联的应用」弹窗）
#
# 用法：powershell -ExecutionPolicy Bypass -File tools/audit_shell_open.ps1

$ErrorActionPreference = 'Continue'

$exts = @('.md', '.log', '.json', '.txt', '.csv', '.html', '.url',
          '.toml', '.yaml', '.yml', '.ini', '.cfg', '.conf', '.jsonl', '.env', '.lock', '.sh',
          '.patch', '.diff', '.orig', '.rej', '.editorconfig', '.gitignore', '.gitattributes', '.gitkeep', '.gitmodules',
          '.db', '.sqlite', '.sqlite3', '.out', '.err', '.tmp', '.bak', '.pid')
$progIds = @('Markdown', 'LogFile', 'VSCode.json', 'VSCode.textfile', 'ChromeHTML', 'MSEdgeHTML')

Write-Host '== 扩展名关联（HKCU + HKLM 合并后的命令）=='
foreach ($e in $exts) {
  $user = Get-ItemProperty "HKCU:\Software\Classes\$e" -ErrorAction SilentlyContinue
  $prog = if ($user) { $user.'(default)' } else { $null }
  if (-not $prog) {
    $hkcr = Get-ItemProperty "Registry::HKEY_CLASSES_ROOT\$e" -ErrorAction SilentlyContinue
    $prog = if ($hkcr) { $hkcr.'(default)' } else { $null }
  }
  if (-not $prog) { Write-Host ("  {0,-6} <无关联>  ← 打开会弹「没有与之关联的应用」" -f $e); continue }
  $cmd = $null
  foreach ($root in @('HKCU:\Software\Classes', 'Registry::HKEY_CLASSES_ROOT')) {
    $k = "$root\$prog\shell\open\command"
    $v = Get-ItemProperty $k -ErrorAction SilentlyContinue
    if ($v) { $cmd = $v.'(default)'; break }
  }
  if (-not $cmd) { $cmd = '<progid 无 open 命令，同样会弹窗>' }
  Write-Host ("  {0,-6} {1,-14} {2}" -f $e, $prog, $cmd)
}

Write-Host ''
Write-Host '== 项目里是否还有「用 shell 打开文件/URL」的调用（应该为 0）=='
$root = Split-Path -Parent $PSScriptRoot
$hits = Get-ChildItem $root -Recurse -File -Include *.py, *.ps1, *.bat, *.cmd -ErrorAction SilentlyContinue |
  Where-Object { $_.FullName -notmatch 'node_modules|__pycache__|\.test_tmp|\btools\b' } |
  Select-String -Pattern 'os\.startfile|webbrowser\.open|explorer\.exe|Start-Process\s+.*(https?|file):' -ErrorAction SilentlyContinue
if (-not $hits) { Write-Host '  OK：未发现 shell 打开调用' }
else { $hits | ForEach-Object { Write-Host ("  {0}:{1}: {2}" -f $_.Path, $_.LineNumber, $_.Line.Trim()) } }

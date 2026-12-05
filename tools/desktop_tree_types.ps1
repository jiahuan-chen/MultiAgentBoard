# desktop_tree_types.ps1 -- inventory of file extensions under the Desktop tree with their open-verb status.
# Purpose: find the pre-existing "no association" items that Explorer might try to open on refresh.
# Read-only. ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([string]$Root = 'C:\Users\Windows\Desktop', [int]$TopUnknown = 40)
$files = Get-ChildItem -LiteralPath $Root -Recurse -File -Force -ErrorAction SilentlyContinue | Where-Object { $_.FullName -notmatch '\\\.cdp-profiles\\' }
Write-Output ("files under {0} (excluding .cdp-profiles): {1}" -f $Root, $files.Count)
$groups = $files | Group-Object { if($_.Extension){ $_.Extension.ToLower() } else { '<noext>' } }
$status = @{}
foreach($g in $groups){
    $e = $g.Name
    if($e -eq '<noext>'){ $status[$e] = 'NOEXT'; continue }
    $uc = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\$e\UserChoice"
    $prog = $null
    if(Test-Path $uc){ $prog = (Get-ItemProperty $uc -ErrorAction SilentlyContinue).ProgId }
    if(-not $prog){ $k = "Registry::HKEY_CLASSES_ROOT\$e"; if(Test-Path $k){ $prog = (Get-Item $k).GetValue('') } }
    if(-not $prog){ $status[$e] = 'UNKNOWN(ext key missing)'; continue }
    $hasCmd = Test-Path "Registry::HKEY_CLASSES_ROOT\$prog\shell\open\command"
    $hasDeleg = $false
    if($hasCmd){ $hasDeleg = ((Get-Item "Registry::HKEY_CLASSES_ROOT\$prog\shell\open\command").GetValueNames() -contains 'DelegateExecute') }
    $isExe = Test-Path "Registry::HKEY_CLASSES_ROOT\$prog\shell\open\command"
    if($hasCmd -and -not $hasDeleg){ $status[$e] = "ok($prog)" }
    elseif($hasCmd -and $hasDeleg){ $status[$e] = "ok-delegate($prog)" }
    else { $status[$e] = "PROGID-NO-OPEN($prog)" }
}
Write-Output "=== extensions with doubtful open verb ==="
$groups | Sort-Object Count -Descending | ForEach-Object {
    $s = $status[$_.Name]
    if($s -notmatch '^ok'){ Write-Output ("  {0,6} x {1,-14} {2}" -f $_.Count, $_.Name, $s) }
}
Write-Output "=== sample of no-extension / doubtful files (first $TopUnknown) ==="
$files | Where-Object { $k = if($_.Extension){ $_.Extension.ToLower() } else { '<noext>' }; $status[$k] -notmatch '^ok' } | Sort-Object LastWriteTime -Descending | Select-Object -First $TopUnknown | ForEach-Object {
    Write-Output ("  {0:MM-dd HH:mm:ss} {1,9}  {2}" -f $_.LastWriteTime, $_.Length, $_.FullName)
}

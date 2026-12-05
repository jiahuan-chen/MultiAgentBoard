# assoc_health.ps1 -- is file-association resolution healthy? raw registry + AssocQueryString + cmd assoc/ftype.
# Read-only. ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([switch]$SkipCmdAssoc)
Add-Type -Namespace AH -Name Q -MemberDefinition '[DllImport("Shlwapi.dll", CharSet=CharSet.Unicode)] public static extern uint AssocQueryString(uint flags, uint str, string pszAssoc, string pszExtra, System.Text.StringBuilder pszOut, ref uint pcchOut);'
function Q([string]$assoc, [uint32]$flags, [uint32]$str){
    $sb = New-Object System.Text.StringBuilder 2048; $len = 2048
    $hr = [AH.Q]::AssocQueryString($flags, $str, $assoc, $null, $sb, [ref]$len)
    return ('0x{0:X8} [{1}]' -f $hr, $sb.ToString())
}
Write-Output "=== raw registry (HKCR merged) ==="
foreach($k in '.txt','txtfile','txtfile\shell\open\command','.lnk','lnkfile','lnkfile\shell\open\command','.html','htmlfile\shell\open\command','.md','.url','InternetShortcut\shell\open\command'){
    $p = 'Registry::HKEY_CLASSES_ROOT\' + $k
    if(Test-Path $p){ $i = Get-Item $p; $vals = ($i.GetValueNames() | ForEach-Object { $_ + '=' + $i.GetValue($_) }) -join ' ; '; Write-Output ("  {0,-36} -> {1}" -f $k, $vals) } else { Write-Output ("  {0,-36} -> <missing>" -f $k) }
}
Write-Output "=== UserChoice for .txt / .html ==="
foreach($e in '.txt','.html','.md','.lnk'){
    $u = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\$e\UserChoice"
    if(Test-Path $u){ Write-Output ("  {0} UserChoice ProgId={1}" -f $e, (Get-ItemProperty $u).ProgId) } else { Write-Output ("  {0} no UserChoice" -f $e) }
}
Write-Output "=== AssocQueryString (flags=0) ==="
Write-Output ("  .txt  COMMAND      : " + (Q '.txt' 0 1))
Write-Output ("  .txt  EXECUTABLE   : " + (Q '.txt' 0 2))
Write-Output ("  .txt  FRIENDLY     : " + (Q '.txt' 0 4))
Write-Output ("  txtfile COMMAND   : " + (Q 'txtfile' 0 1))
Write-Output "=== AssocQueryString (ASSOCF_VERIFY=0x40 / ASSOCF_INIT_IGNOREUNKNOWN=0x100) ==="
Write-Output ("  .txt  COMMAND 0x40 : " + (Q '.txt' 0x40 1))
Write-Output ("  .txt  COMMAND 0x100: " + (Q '.txt' 0x100 1))
Write-Output ("  .lnk  COMMAND 0x100: " + (Q '.lnk' 0x100 1))
Write-Output ("  .html COMMAND 0x100: " + (Q '.html' 0x100 1))
if(-not $SkipCmdAssoc){
    Write-Output "=== cmd assoc / ftype ==="
    cmd /c "assoc .txt & ftype txtfile & assoc .html & ftype htmlfile & assoc .lnk & ftype lnkfile" 2>&1 | ForEach-Object { "  " + $_ }
}
Write-Output "=== HKCU Unknown key (my override) ==="
Write-Output ("  exists: {0}" -f (Test-Path 'HKCU:\Software\Classes\Unknown'))

# desktop_items_assoc.ps1 -- list Desktop items (user + public, incl. hidden) and whether "open" resolves.
# Read-only. ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
Add-Type -Namespace DA -Name Q -MemberDefinition '[DllImport("Shlwapi.dll", CharSet=CharSet.Unicode)] public static extern uint AssocQueryString(uint flags, uint str, string pszAssoc, string pszExtra, System.Text.StringBuilder pszOut, ref uint pcchOut);'
function Get-Cmd([string]$assoc){
    $sb = New-Object System.Text.StringBuilder 1024; $len = 1024
    $hr = [DA.Q]::AssocQueryString(0, 1, $assoc, $null, $sb, [ref]$len)
    [pscustomobject]@{ Hr=('0x{0:X8}' -f $hr); Cmd=$sb.ToString() }
}
foreach($d in 'C:\Users\Windows\Desktop','C:\Users\Public\Desktop'){
    Write-Output ("=== {0} ===" -f $d)
    Get-ChildItem -LiteralPath $d -Force -ErrorAction SilentlyContinue | ForEach-Object {
        $r = Get-Cmd ('.' + $_.Extension.TrimStart('.'))
        $flag = ''
        if(-not $_.PSIsContainer -and $r.Hr -ne '0x00000000'){ $flag = '   <<< NO-ASSOC' }
        Write-Output ("  {0,-4} {1,-6} ext=[{2,-8}] {3,-14} hr={4} {5}{6}" -f $(if($_.PSIsContainer){'DIR'}else{'FILE'}), $(if($_.Attributes -band 2){'HIDDEN'}else{''}), $_.Extension, $_.Name.Substring(0,[Math]::Min(14,$_.Name.Length)), $r.Hr, $r.Cmd, $flag)
    }
}
Write-Output "=== registry classes whose open verb fails for common desktop types ==="
foreach($a in '.url','.lnk','.txt','.md','.ini','.json','.log','.py','.ps1','.bat','.cmd','.html','.png','.jpg','.pdf','.docx','.xlsx','Unknown','.gitignore','.tmp','.bak','.out','.err','.db','.sqlite','.zqx7diag','.'){
    $r = Get-Cmd $a
    Write-Output ("  {0,-12} hr={1} cmd=[{2}]" -f $a, $r.Hr, $r.Cmd)
}

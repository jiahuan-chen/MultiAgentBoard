# reg_recent_keys.ps1 -- list registry keys whose last-write time is newer than -Since (read-only).
# Purpose: find what an application changed in the registry during a given time window.
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param(
    [string[]]$Roots = @('Software\Classes'),
    [datetime]$Since = (Get-Date).AddMinutes(-10),
    [int]$MaxDepth = 4,
    [string[]]$SkipSubtrees = @('Software\Classes\Local Settings','Software\Classes\Applications','Software\Classes\Installer')
)
Add-Type -Namespace RK -Name Q -MemberDefinition @'
[DllImport("advapi32.dll", CharSet=CharSet.Unicode)] public static extern int RegQueryInfoKey(Microsoft.Win32.SafeHandles.SafeRegistryHandle h, IntPtr cls, IntPtr clsLen, IntPtr r, IntPtr subKeys, IntPtr maxSub, IntPtr maxCls, IntPtr vals, IntPtr maxValName, IntPtr maxValLen, IntPtr sd, out long lastWrite);
'@
$hits = New-Object System.Collections.ArrayList
$script:visited = 0
function Walk($parent, [string]$path, [int]$depth){
    $script:visited++
    $lw = 0L
    $rc = [RK.Q]::RegQueryInfoKey($parent.Handle, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[ref]$lw)
    if($rc -eq 0 -and $lw -gt 0){
        $t = [datetime]::FromFileTime($lw)
        if($t -ge $Since){ [void]$hits.Add([pscustomobject]@{ T=$t; Path=('HKCU\' + $path); Vals=$parent.ValueCount }) }
    }
    if($depth -ge $MaxDepth){ return }
    foreach($sk in $parent.GetSubKeyNames()){
        $child = "$path\$sk"
        $skip = $false
        foreach($s in $SkipSubtrees){ if($child -like ($s + '\*')){ $skip = $true; break } }
        if($skip){ continue }
        $k = $parent.OpenSubKey($sk, $false)
        if($k){ Walk $k $child ($depth + 1); $k.Close() }
    }
}
foreach($r in $Roots){
    $k = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey($r, $false)
    if($k){ Walk $k $r 0; $k.Close() } else { Write-Output ("root missing: HKCU\{0}" -f $r) }
}
Write-Output ("keys visited: {0}   modified since {1:HH:mm:ss}: {2}" -f $script:visited, $Since, $hits.Count)
$hits | Sort-Object T | ForEach-Object { Write-Output ("  {0:HH:mm:ss}  vals={1,-3} {2}" -f $_.T, $_.Vals, $_.Path) }

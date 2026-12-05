# reg_key_time.ps1 -- print last-write time of registry keys (RegQueryInfoKey), read-only.
param([string[]]$Paths)
Add-Type -Namespace R -Name K -MemberDefinition @'
[DllImport("advapi32.dll", CharSet=CharSet.Unicode)] public static extern int RegOpenKeyEx(UIntPtr hKey, string sub, int opt, int sam, out IntPtr res);
[DllImport("advapi32.dll")] public static extern int RegQueryInfoKey(IntPtr h, IntPtr cls, IntPtr clsLen, IntPtr r, IntPtr subKeys, IntPtr maxSub, IntPtr maxCls, IntPtr vals, IntPtr maxValName, IntPtr maxValLen, IntPtr sd, out long lastWrite);
[DllImport("advapi32.dll")] public static extern int RegCloseKey(IntPtr h);
'@
function Get-KeyTime([string]$full){
    # full like HKCU:\Software\Classes\Unknown\shell\open  or HKEY_CLASSES_ROOT\Unknown
    $hive=$full.Split('\')[0]; $sub=$full.Substring($hive.Length+1)
    $h=[UIntPtr]::Zero
    switch($hive){
        'HKCU' { $h=[UIntPtr]::new([uint32]2147483649) }
        'HKLM' { $h=[UIntPtr]::new([uint32]2147483650) }
        'HKCR' { $h=[UIntPtr]::new([uint32]2147483648) }
        'HKEY_CURRENT_USER' { $h=[UIntPtr]::new([uint32]2147483649) }
        'HKEY_LOCAL_MACHINE' { $h=[UIntPtr]::new([uint32]2147483650) }
        'HKEY_CLASSES_ROOT' { $h=[UIntPtr]::new([uint32]2147483648) }
    }
    $res=[IntPtr]::Zero
    $rc=[R.K]::RegOpenKeyEx($h,$sub,0,0x20019,[ref]$res)
    if($rc -ne 0){ return "  $full  <open failed $rc>" }
    $lw=0L
    $rc2=[R.K]::RegQueryInfoKey($res,[IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[IntPtr]::Zero,[ref]$lw)
    [void][R.K]::RegCloseKey($res)
    if($rc2 -ne 0){ return "  $full  <query failed $rc2>" }
    $t=[datetime]::FromFileTime($lw)
    return ("  {0:MM-dd HH:mm:ss}  {1}" -f $t,$full)
}
foreach($p in $Paths){ Get-KeyTime $p }

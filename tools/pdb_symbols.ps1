# pdb_symbols.ps1 -- download the public PDB for a system DLL (exact match by GUID+age) from the
# Microsoft symbol server, keep it flat in D:\downloads (no sub-folder), and resolve module offsets
# seen inside a live process to real function names with the system dbghelp.
#   -Action Id|Download|Resolve|All   -Modules windows.storage.dll,shcore.dll   -Items 'windows.storage.dll+0x304240'
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param(
    [ValidateSet('Id','Download','Resolve','All')][string]$Action = 'Id',
    [string[]]$Modules = @('windows.storage.dll'),
    [string[]]$Items = @(),
    [int]$TargetPid = 7744,
    [string]$Store = 'D:\downloads'
)
function Get-RvaOff([byte[]]$b, [int]$secOff, [int]$numSec, [uint32]$rva){
    for($i = 0; $i -lt $numSec; $i++){
        $s = $secOff + $i * 40
        $vsize = [BitConverter]::ToUInt32($b, $s + 8); $va = [BitConverter]::ToUInt32($b, $s + 12)
        $rsize = [BitConverter]::ToUInt32($b, $s + 16); $roff = [BitConverter]::ToUInt32($b, $s + 20)
        if($rva -ge $va -and $rva -lt ($va + [Math]::Max($vsize, $rsize))){ return [int]($rva - $va + $roff) }
    }
    return -1
}
function Get-PdbId([string]$path){
    $b = [IO.File]::ReadAllBytes($path)
    $lfanew = [BitConverter]::ToInt32($b, 0x3C)
    $numSec = [BitConverter]::ToUInt16($b, $lfanew + 6)
    $optSize = [BitConverter]::ToUInt16($b, $lfanew + 20); $optOff = $lfanew + 24
    $magic = [BitConverter]::ToUInt16($b, $optOff)
    $ddOff = if($magic -eq 0x20b){ $optOff + 112 } else { $optOff + 96 }
    $dbgRva = [BitConverter]::ToUInt32($b, $ddOff + 48); $dbgSize = [BitConverter]::ToUInt32($b, $ddOff + 52)
    $e = Get-RvaOff $b ($optOff + $optSize) $numSec $dbgRva
    if($e -lt 0){ return $null }
    $n = [int]($dbgSize / 28)
    for($i = 0; $i -lt $n; $i++){
        $d = $e + $i * 28
        if([BitConverter]::ToUInt32($b, $d + 12) -ne 2){ continue }
        $raw = [BitConverter]::ToUInt32($b, $d + 24)
        if($raw + 24 -gt $b.Length){ continue }
        if([Text.Encoding]::ASCII.GetString($b, $raw, 4) -ne 'RSDS'){ continue }
        $g = New-Object byte[] 16; [Array]::Copy($b, $raw + 4, $g, 0, 16)
        $age = [BitConverter]::ToUInt32($b, $raw + 20)
        $gd = [Guid]::new($g)
        $end = $raw + 24; while($end -lt $b.Length -and $b[$end] -ne 0){ $end++ }
        return [pscustomobject]@{ Key = $gd.ToString('N').ToUpper() + $age.ToString('X'); Guid = $gd.ToString(); Age = $age; PdbName = [IO.Path]::GetFileName([Text.Encoding]::UTF8.GetString($b, $raw + 24, $end - $raw - 24)); Ver = [Diagnostics.FileVersionInfo]::GetVersionInfo($path).FileVersion }
    }
    return $null
}
$target = if($TargetPid -gt 0){ Get-Process -Id $TargetPid -ErrorAction SilentlyContinue } else { $null }
$script:modPaths = @{}
foreach($m in $Modules){
    $path = $null
    if($target){ $path = ($target.Modules | Where-Object { $_.ModuleName -ieq $m } | Select-Object -First 1).FileName }
    if(-not $path){ $path = Join-Path 'C:\Windows\System32' $m }
    $script:modPaths[$m] = $path
}
if($Action -eq 'Id' -or $Action -eq 'All'){
    foreach($m in $Modules){
        $id = Get-PdbId $script:modPaths[$m]
        if($id){ Write-Output ("{0,-22} ver={1,-28} {2}  key={3}  pdb={4}" -f $m, $id.Ver, $id.Guid, $id.Key, $id.PdbName) } else { Write-Output ("{0,-22} no RSDS debug entry" -f $m) }
    }
}
if($Action -eq 'Download' -or $Action -eq 'All'){
    if(-not (Test-Path -LiteralPath $Store)){ Write-Output "store missing: $Store"; return }
    foreach($m in $Modules){
        $id = Get-PdbId $script:modPaths[$m]
        if(-not $id){ continue }
        $out = Join-Path $Store $id.PdbName
        if(Test-Path -LiteralPath $out){ Write-Output ("{0} already present ({1} bytes)" -f $out, (Get-Item -LiteralPath $out).Length); continue }
        $url = 'https://msdl.microsoft.com/download/symbols/{0}/{1}/{0}' -f $id.PdbName, $id.Key
        $t0 = Get-Date
        $res = & curl.exe -s -L --connect-timeout 20 --max-time 280 -o $out -w '%{http_code} %{size_download} %{time_total}' $url
        $code = ($res -split ' ')[0]
        if($code -ne '200'){ if(Test-Path -LiteralPath $out){ Remove-Item -LiteralPath $out -Force }; Write-Output ("{0} download failed: http {1} ({2})" -f $id.PdbName, $code, $res) } else { Write-Output ("{0} downloaded: {1} bytes in {2}s -> {3}" -f $id.PdbName, ($res -split ' ')[1], ($res -split ' ')[2], $out) }
    }
}
if($Action -eq 'Resolve' -or $Action -eq 'All'){
    Add-Type -Namespace PS -Name N -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr GetCurrentProcess();
[DllImport("dbghelp.dll", SetLastError=true)] public static extern uint SymSetOptions(uint o);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymInitializeW(IntPtr h, string path, bool invade);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern ulong SymLoadModuleExW(IntPtr h, IntPtr hFile, string image, string module, ulong baseOfImage, uint size, IntPtr data, uint flags);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymFromAddrW(IntPtr h, ulong addr, out ulong disp, ref SYMBOL_INFO info);
[DllImport("dbghelp.dll", SetLastError=true)] public static extern bool SymCleanup(IntPtr h);
[StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] public struct SYMBOL_INFO { public uint SizeOfStruct; public uint TypeIndex; public ulong Reserved1; public ulong Reserved2; public uint Index; public uint Size; public ulong ModBase; public uint Flags; public ulong Value; public ulong Address; public uint Register; public uint Scope; public uint Tag; public uint NameLen; public uint MaxNameLen; [MarshalAs(UnmanagedType.ByValTStr, SizeConst=1024)] public string Name; }
'@
    $h = [PS.N]::GetCurrentProcess()
    [void][PS.N]::SymSetOptions(0x2 -bor 0x4 -bor 0x200 -bor 0x400000)
    $ok = [PS.N]::SymInitializeW($h, $Store, $false)
    Write-Output ("SymInitialize: {0} err={1}" -f $ok, [Runtime.InteropServices.Marshal]::GetLastWin32Error())
    $script:bases = @{}
    $script:log = New-Object System.Collections.ArrayList
    foreach($m in $Modules){
        $base = [uint64]0; $size = [uint32]0
        if($target){ $mi = $target.Modules | Where-Object { $_.ModuleName -ieq $m } | Select-Object -First 1; if($mi){ $base = [uint64]$mi.BaseAddress.ToInt64(); $size = [uint32]$mi.ModuleMemorySize } }
        if($base -eq 0){ $base = [uint64]0x180000000; $size = [uint32]([IO.File]::ReadAllBytes($script:modPaths[$m]).Length) }
        $r = [PS.N]::SymLoadModuleExW($h, [IntPtr]::Zero, $script:modPaths[$m], $null, $base, $size, [IntPtr]::Zero, 0)
        $script:bases[$m] = [int64]$base
        [void]$script:log.Add(("  load {0} base=0x{1:X} -> {2} err={3}" -f $m, $base, $r, [Runtime.InteropServices.Marshal]::GetLastWin32Error()))
    }
    foreach($it in $Items){
        if($it -match '^(.+)\+0x([0-9A-Fa-f]+)$'){
            $name = $Matches[1]; $rva = [Convert]::ToInt64($Matches[2], 16)
            if(-not $script:bases.ContainsKey($name)){ Write-Output ("{0,-40} -> module not loaded" -f $it); continue }
            $si = New-Object 'PS.N+SYMBOL_INFO'; $si.SizeOfStruct = 88; $si.MaxNameLen = 1024; $disp = [uint64]0
            if([PS.N]::SymFromAddrW($h, [uint64]($script:bases[$name] + $rva), [ref]$disp, [ref]$si)){ Write-Output ("{0,-40} -> {1}!{2}+0x{3:X}" -f $it, $name, $si.Name, $disp) } else { Write-Output ("{0,-40} -> (no symbol) err={1}" -f $it, [Runtime.InteropServices.Marshal]::GetLastWin32Error()) }
        }
    }
    foreach($l in $script:log){ Write-Output $l }
    [void][PS.N]::SymCleanup($h)
}

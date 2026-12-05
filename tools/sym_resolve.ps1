# sym_resolve.ps1 -- resolve "module.dll+0xOFFSET" tokens (addresses seen inside a live process)
# to the nearest exported symbol, using the system dbghelp (exports only, no PDB, no network).
#   -Items 'windows.storage.dll+0x304240','shcore.dll+0x43A8C'   -TargetPid 7744
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([string[]]$Items, [int]$TargetPid = 7744, [switch]$SelfTest)
Add-Type -Namespace SR -Name N -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr GetCurrentProcess();
[DllImport("kernel32.dll", CharSet=CharSet.Ansi)] public static extern IntPtr GetModuleHandleA(string n);
[DllImport("kernel32.dll", CharSet=CharSet.Ansi)] public static extern IntPtr GetProcAddress(IntPtr h, string p);
[DllImport("dbghelp.dll", SetLastError=true)] public static extern uint SymSetOptions(uint o);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymInitializeW(IntPtr h, string path, bool invade);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern ulong SymLoadModuleExW(IntPtr h, IntPtr hFile, string image, string module, ulong baseOfImage, uint size, IntPtr data, uint flags);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymFromAddrW(IntPtr h, ulong addr, out ulong disp, ref SYMBOL_INFO info);
[DllImport("dbghelp.dll", SetLastError=true)] public static extern bool SymCleanup(IntPtr h);
[StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] public struct SYMBOL_INFO { public uint SizeOfStruct; public uint TypeIndex; public ulong Reserved1; public ulong Reserved2; public uint Index; public uint Size; public ulong ModBase; public uint Flags; public ulong Value; public ulong Address; public uint Register; public uint Scope; public uint Tag; public uint NameLen; public uint MaxNameLen; [MarshalAs(UnmanagedType.ByValTStr, SizeConst=1024)] public string Name; }
'@
$proc = Get-Process -Id $TargetPid
$script:mods = @($proc.Modules | ForEach-Object { [pscustomobject]@{ Base = [int64]$_.BaseAddress; Size = [int64]$_.ModuleMemorySize; Name = $_.ModuleName; File = $_.FileName } })
$symH = [SR.N]::GetCurrentProcess()
[void][SR.N]::SymSetOptions(0x2 -bor 0x4 -bor 0x200)
$ok = [SR.N]::SymInitializeW($symH, $null, $false)
Write-Output ("SymInitialize: {0} err={1}" -f $ok, [Runtime.InteropServices.Marshal]::GetLastWin32Error())
$loaded = @{}
$script:loadLog = New-Object System.Collections.ArrayList
function Load-Mod([string]$name){
    if($loaded.ContainsKey($name)){ return $loaded[$name] }
    $m = $script:mods | Where-Object { $_.Name -ieq $name } | Select-Object -First 1
    if(-not $m){ $loaded[$name] = $null; [void]$script:loadLog.Add(("  module not found in target: {0}" -f $name)); return $null }
    $r = [SR.N]::SymLoadModuleExW($symH, [IntPtr]::Zero, $m.File, $null, [uint64]$m.Base, [uint32]$m.Size, [IntPtr]::Zero, 0)
    [void]$script:loadLog.Add(("  loaded {0} base=0x{1:X} -> {2} err={3}" -f $name, $m.Base, $r, [Runtime.InteropServices.Marshal]::GetLastWin32Error()))
    $loaded[$name] = $m
    return $m
}
function Resolve-Addr([string]$name, [int64]$rva){
    $m = Load-Mod $name
    if(-not $m){ return $null }
    $si = New-Object 'SR.N+SYMBOL_INFO'
    $si.SizeOfStruct = 88; $si.MaxNameLen = 1024
    $disp = [uint64]0
    if([SR.N]::SymFromAddrW($symH, [uint64]($m.Base + $rva), [ref]$disp, [ref]$si)){ return ('{0}!{1}+0x{2:X}' -f $name, $si.Name, $disp) }
    return ('(no export) err={0}' -f [Runtime.InteropServices.Marshal]::GetLastWin32Error())
}
if($SelfTest){
    $mb = [SR.N]::GetModuleHandleA('shell32.dll')
    $p = [SR.N]::GetProcAddress($mb, 'ShellExecuteExW')
    $rva = $p.ToInt64() - $mb.ToInt64()
    Write-Output ("selftest shell32!ShellExecuteExW rva=0x{0:X}" -f $rva)
    Write-Output ("  -> {0}" -f (Resolve-Addr 'shell32.dll' $rva))
}
foreach($it in $Items){
    if($it -match '^(.+)\+0x([0-9A-Fa-f]+)$'){
        $name = $Matches[1]; $rva = [Convert]::ToInt64($Matches[2], 16)
        Write-Output ("{0,-40} -> {1}" -f $it, (Resolve-Addr $name $rva))
    }
}
foreach($l in $script:loadLog){ Write-Output $l }
[void][SR.N]::SymCleanup($symH)

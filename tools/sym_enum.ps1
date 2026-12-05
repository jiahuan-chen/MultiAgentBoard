# sym_enum.ps1 -- enumerate symbols of a module inside a live process by wildcard mask (PDB from D:\downloads).
#   -Mask 'windows.storage!*CShellExecute*'
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([string]$Mask, [int]$TargetPid = 7744, [string]$Store = 'D:\downloads', [int]$Max = 400)
Add-Type -Namespace SE -Name N -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr GetCurrentProcess();
[DllImport("dbghelp.dll", SetLastError=true)] public static extern uint SymSetOptions(uint o);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymInitializeW(IntPtr h, string path, bool invade);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern ulong SymLoadModuleExW(IntPtr h, IntPtr hFile, string image, string module, ulong baseOfImage, uint size, IntPtr data, uint flags);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymEnumSymbolsW(IntPtr h, ulong baseOfImage, string mask, EnumCb cb, IntPtr ctx);
[DllImport("dbghelp.dll", SetLastError=true)] public static extern bool SymCleanup(IntPtr h);
public delegate bool EnumCb(IntPtr info, uint size, IntPtr ctx);
'@
$h = [SE.N]::GetCurrentProcess()
[void][SE.N]::SymSetOptions(0x2 -bor 0x4 -bor 0x200 -bor 0x400000)
[void][SE.N]::SymInitializeW($h, $Store, $false)
$modName = ($Mask -split '!')[0]
if($modName -notmatch '\.(dll|exe|pdb)$'){ $modName = $modName + '.dll' }
$proc = Get-Process -Id $TargetPid
$mi = $proc.Modules | Where-Object { $_.ModuleName -ieq $modName } | Select-Object -First 1
if(-not $mi){ Write-Output ("DEBUG modName=[{0}] pid={1} modules={2}" -f $modName, $proc.Id, $proc.Modules.Count); return }
[void][SE.N]::SymLoadModuleExW($h, [IntPtr]::Zero, $mi.FileName, $null, [uint64]$mi.BaseAddress.ToInt64(), [uint32]$mi.ModuleMemorySize, [IntPtr]::Zero, 0)
$script:rows = New-Object System.Collections.ArrayList
$cb = [SE.N+EnumCb]{ param($info, $size, $ctx)
    $addr = [Runtime.InteropServices.Marshal]::ReadInt64($info, 56)
    $nameLen = [Runtime.InteropServices.Marshal]::ReadInt32($info, 76)
    $name = [Runtime.InteropServices.Marshal]::PtrToStringUni([IntPtr]::Add($info, 84), $nameLen)
    $symSize = [Runtime.InteropServices.Marshal]::ReadInt32($info, 28)
    [void]$script:rows.Add([pscustomobject]@{ Addr = $addr; Size = $symSize; Name = $name })
    return $true }
$ok = [SE.N]::SymEnumSymbolsW($h, [uint64]$mi.BaseAddress.ToInt64(), $Mask, $cb, [IntPtr]::Zero)
Write-Output ("SymEnumSymbolsW({0}) = {1}, symbols: {2}, module base=0x{3:X}" -f $Mask, $ok, $script:rows.Count, $mi.BaseAddress.ToInt64())
$base = [int64]$mi.BaseAddress.ToInt64()
foreach($r in ($script:rows | Sort-Object Addr | Select-Object -First $Max)){ Write-Output ("  rva=0x{0:X7} size={1,-5} {2}" -f ($r.Addr - $base), $r.Size, $r.Name) }
[void][SE.N]::SymCleanup($h)

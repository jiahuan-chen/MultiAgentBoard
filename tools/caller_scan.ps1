# caller_scan.ps1 -- find the explorer.exe threads that are blocked INSIDE CShellExecute (the callers of the
# failing ShellExecute; they stay blocked while the error dialog is open). For each: thread creation time,
# thread start symbol, instruction pointer symbol, full return-address chain (PDB names) and path-like /
# GUID-like UTF-16 strings found on the stack. No dialog is produced. Read-only (brief suspend per thread).
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([int]$TargetPid = 7744, [int]$StackBytes = 24576, [int]$MaxChain = 90, [string]$Store = 'D:\downloads', [switch]$AllThreads)
Add-Type -Namespace CS -Name N -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr CreateToolhelp32Snapshot(uint flags, uint pid);
[DllImport("kernel32.dll")] public static extern bool Thread32First(IntPtr h, ref TE e);
[DllImport("kernel32.dll")] public static extern bool Thread32Next(IntPtr h, ref TE e);
[StructLayout(LayoutKind.Sequential)] public struct TE { public uint Size, Usage, Tid, OwnerPid; public int BasePri, DeltaPri; public uint Flags; }
[DllImport("kernel32.dll")] public static extern IntPtr OpenThread(uint access, bool inherit, uint tid);
[DllImport("kernel32.dll")] public static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);
[DllImport("kernel32.dll")] public static extern bool ReadProcessMemory(IntPtr h, IntPtr addr, byte[] buf, IntPtr size, out IntPtr read);
[DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
[DllImport("kernel32.dll")] public static extern int SuspendThread(IntPtr h);
[DllImport("kernel32.dll")] public static extern int ResumeThread(IntPtr h);
[DllImport("kernel32.dll")] public static extern bool GetThreadContext(IntPtr h, IntPtr ctx);
[DllImport("kernel32.dll")] public static extern bool GetThreadTimes(IntPtr h, out long c, out long e, out long k, out long u);
[DllImport("kernel32.dll")] public static extern IntPtr GetCurrentProcess();
[DllImport("ntdll.dll", EntryPoint="NtQueryInformationThread")] public static extern int NtQI_Tbi(IntPtr h, int cls, ref TBI info, int len, out int ret);
[DllImport("ntdll.dll", EntryPoint="NtQueryInformationThread")] public static extern int NtQI_Start(IntPtr h, int cls, ref IntPtr info, int len, out int ret);
[StructLayout(LayoutKind.Sequential)] public struct TBI { public int ExitStatus; public int Pad; public IntPtr Teb; public IntPtr Pid; public IntPtr Tid; public IntPtr Affinity; public int Priority; public int BasePriority; }
[DllImport("dbghelp.dll", SetLastError=true)] public static extern uint SymSetOptions(uint o);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymInitializeW(IntPtr h, string path, bool invade);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern ulong SymLoadModuleExW(IntPtr h, IntPtr hFile, string image, string module, ulong baseOfImage, uint size, IntPtr data, uint flags);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymFromAddrW(IntPtr h, ulong addr, out ulong disp, ref SYMBOL_INFO info);
[DllImport("dbghelp.dll", SetLastError=true)] public static extern bool SymCleanup(IntPtr h);
[StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] public struct SYMBOL_INFO { public uint SizeOfStruct; public uint TypeIndex; public ulong Reserved1; public ulong Reserved2; public uint Index; public uint Size; public ulong ModBase; public uint Flags; public ulong Value; public ulong Address; public uint Register; public uint Scope; public uint Tag; public uint NameLen; public uint MaxNameLen; [MarshalAs(UnmanagedType.ByValTStr, SizeConst=1024)] public string Name; }
'@
$proc = Get-Process -Id $TargetPid
$script:mods = @($proc.Modules | ForEach-Object { [pscustomobject]@{ Base = [int64]$_.BaseAddress.ToInt64(); Size = [int64]$_.ModuleMemorySize; Name = $_.ModuleName; File = $_.FileName } } | Sort-Object Base)
$script:bases = [long[]]($script:mods | ForEach-Object { $_.Base })
$ws = $script:mods | Where-Object { $_.Name -ieq 'windows.storage.dll' } | Select-Object -First 1
$script:hp = [CS.N]::OpenProcess(0x0410, $false, [uint32]$TargetPid)
$rvaList = @(0x01575A0,0x0180114,0x01802A8,0x0180EAC,0x0187F10,0x01898C4,0x01938A0,0x02256AC,0x0225978,0x0225B24,0x0225F24,0x02C937C,0x02C9514,0x02ECF40,0x02F0EC0,0x02F0F40,0x02F9170,0x02FE780,0x02FE81C,0x0303734,0x0304184,0x034FE04,0x05C18D0,0x05C2030,0x05C2060,0x05C2118,0x05C3760,0x05C3C70,0x05C3DB0,0x05C3EAC,0x05C4070,0x05C42D0,0x05C4358,0x05C43E4,0x05C4604)
$script:ranges = @(); foreach($r in $rvaList){ $script:ranges += ,@(($ws.Base + $r), ($ws.Base + $r + 0x900)) }
function In-Range([int64]$a){ foreach($p in $script:ranges){ if($a -ge $p[0] -and $a -lt $p[1]){ return $true } }; return $false }
$h = [CS.N]::GetCurrentProcess()
[void][CS.N]::SymSetOptions(0x2 -bor 0x4 -bor 0x200 -bor 0x400000)
[void][CS.N]::SymInitializeW($h, $Store, $false)
$script:symMods = @{}; $script:symCache = @{}
function Find-Mod([int64]$a){
    $lo = 0; $hi = $script:bases.Length - 1; $best = -1
    while($lo -le $hi){ $mid = ($lo + $hi) -shr 1; if($script:bases[$mid] -le $a){ $best = $mid; $lo = $mid + 1 } else { $hi = $mid - 1 } }
    if($best -lt 0){ return $null }
    $m = $script:mods[$best]
    if($a -lt ($m.Base + $m.Size)){ return $m }
    return $null
}
function Resolve-Addr([object]$m, [int64]$rva){
    $key = $m.Name + '+' + $rva
    if($script:symCache.ContainsKey($key)){ return $script:symCache[$key] }
    if(-not $script:symMods.ContainsKey($m.Name)){ [void][CS.N]::SymLoadModuleExW($h, [IntPtr]::Zero, $m.File, $null, [uint64]$m.Base, [uint32]$m.Size, [IntPtr]::Zero, 0); $script:symMods[$m.Name] = $true }
    $si = New-Object 'CS.N+SYMBOL_INFO'; $si.SizeOfStruct = 88; $si.MaxNameLen = 1024; $disp = [uint64]0
    $r = $null
    if([CS.N]::SymFromAddrW($h, [uint64]($m.Base + $rva), [ref]$disp, [ref]$si)){ $r = '{0}!{1}+0x{2:X}' -f $m.Name, $si.Name, $disp }
    $script:symCache[$key] = $r
    return $r
}
function Test-IsRet([int64]$addr){
    $b = New-Object byte[] 8; $r = [IntPtr]::Zero
    if(-not [CS.N]::ReadProcessMemory($script:hp, [IntPtr]::new($addr - 8), $b, [IntPtr]8, [ref]$r)){ return $false }
    if($b[3] -eq 0xE8){ return $true }
    foreach($k in @(1,2,3,4,5,6)){ if($b[$k] -eq 0xFF -and ((($b[$k+1] -shr 3) -band 7) -eq 2)){ return $true } }
    return $false
}
function Sym-Of([int64]$a){ $m = Find-Mod $a; if(-not $m){ return ('0x{0:X}' -f $a) }; $s = Resolve-Addr $m ($a - $m.Base); if($s){ return $s }; return ('{0}+0x{1:X}' -f $m.Name, ($a - $m.Base)) }
$tids = New-Object System.Collections.ArrayList
$snap = [CS.N]::CreateToolhelp32Snapshot(4, 0)
$e = New-Object 'CS.N+TE'; $e.Size = [uint32][Runtime.InteropServices.Marshal]::SizeOf([type]'CS.N+TE')
if([CS.N]::Thread32First($snap, [ref]$e)){ while($true){ if($e.OwnerPid -eq $TargetPid){ [void]$tids.Add([int]$e.Tid) }; if(-not [CS.N]::Thread32Next($snap, [ref]$e)){ break } } }
[void][CS.N]::CloseHandle($snap)
$cm = [Runtime.InteropServices.Marshal]::AllocHGlobal(1264 + 16); $ctx = [IntPtr]((($cm.ToInt64() + 15) -band -16))
$found = 0; $scanned = 0
try {
  foreach($tid in $tids){
    $ht = [CS.N]::OpenThread(0x004A, $false, [uint32]$tid)
    if($ht -eq [IntPtr]::Zero){ continue }
    $c = 0L; $x = 0L; $k = 0L; $u = 0L; $created = '?'
    if([CS.N]::GetThreadTimes($ht, [ref]$c, [ref]$x, [ref]$k, [ref]$u)){ $created = ([datetime]::FromFileTime($c)).ToString('HH:mm:ss.fff') }
    $sa = [IntPtr]::Zero; $ret = 0
    [void][CS.N]::NtQI_Start($ht, 9, [ref]$sa, 8, [ref]$ret)
    $sb = 0L; $sl = 0L; $rsp = 0L; $rip = 0L; $stack = $null
    try {
      $tbi = New-Object 'CS.N+TBI'
      if([CS.N]::NtQI_Tbi($ht, 0, [ref]$tbi, [Runtime.InteropServices.Marshal]::SizeOf([type]'CS.N+TBI'), [ref]$ret) -eq 0){
        $tb = New-Object byte[] 16; $g = [IntPtr]::Zero
        if([CS.N]::ReadProcessMemory($script:hp, [IntPtr]::new($tbi.Teb.ToInt64() + 8), $tb, [IntPtr]16, [ref]$g)){ $sb = [BitConverter]::ToInt64($tb, 0); $sl = [BitConverter]::ToInt64($tb, 8) }
      }
      if([CS.N]::SuspendThread($ht) -eq -1){ continue }
      try {
        [Runtime.InteropServices.Marshal]::WriteInt32($ctx, 0x30, 0x00100001)
        if([CS.N]::GetThreadContext($ht, $ctx)){ $rsp = [Runtime.InteropServices.Marshal]::ReadIntPtr($ctx, 0x98).ToInt64(); $rip = [Runtime.InteropServices.Marshal]::ReadIntPtr($ctx, 0xF8).ToInt64() }
      } finally { [void][CS.N]::ResumeThread($ht) }
      $lo = $rsp; if($lo -lt $sl -or $lo -ge $sb){ $lo = $sl }
      $len = [int][Math]::Min($StackBytes, $sb - $lo)
      if($len -gt 0){
        $buf = New-Object byte[] $len; $n = 0
        while($n -lt $len){ $step = [Math]::Min(8192, $len - $n); $part = New-Object byte[] $step; $g = [IntPtr]::Zero
          if(-not [CS.N]::ReadProcessMemory($script:hp, [IntPtr]::new($lo + $n), $part, [IntPtr]$step, [ref]$g)){ break }
          $gg = $g.ToInt64(); if($gg -le 0){ break }; [Array]::Copy($part, 0, $buf, $n, $gg); $n += $gg; if($gg -lt $step){ break } }
        if($n -gt 8){ if($n -lt $len){ $b2 = New-Object byte[] $n; [Array]::Copy($buf, $b2, $n); $buf = $b2 }; $stack = $buf }
      }
    } catch { } finally { [void][CS.N]::CloseHandle($ht) }
    if(-not $stack){ continue }
    $scanned++
    $inShell = (In-Range $rip)
    for($i = 0; $i -le $stack.Length - 8; $i += 8){ $v = [BitConverter]::ToInt64($stack, $i); if($v -gt 0x10000 -and ($v -band 3) -eq 0 -and (In-Range $v)){ $inShell = $true; break } }
    if(-not $inShell -and -not $AllThreads){ continue }
    $found++
    Write-Output ("=== tid={0} created={1} | start: {2} | rip: {3} | stack {4} bytes ===" -f $tid, $created, (Sym-Of $sa.ToInt64()), (Sym-Of $rip), $stack.Length)
    $n = 0; $last = ''
    for($i = 0; $i -le $stack.Length - 8; $i += 8){
      $v = [BitConverter]::ToInt64($stack, $i)
      if($v -le 0x10000 -or ($v -band 3) -ne 0){ continue }
      $m = Find-Mod $v; if(-not $m){ continue }
      if(-not (Test-IsRet $v)){ continue }
      $s = Resolve-Addr $m ($v - $m.Base); if(-not $s){ $s = '{0}+0x{1:X}' -f $m.Name, ($v - $m.Base) }
      if($s -eq $last){ continue }
      $last = $s; Write-Output ("     {0}" -f $s); $n++; if($n -ge $MaxChain){ break }
    }
    $txt = [Text.Encoding]::Unicode.GetString($stack)
    $seenS = [ordered]@{}
    foreach($mm in [regex]::Matches($txt, '[A-Za-z]:\\[^\x00-\x1F"<>\|]{3,220}|\\\\[^\x00-\x1F"<>\|]{4,200}|::\{[0-9A-Fa-f-]{36}\}|\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}|shell:[^\x00-\x1F]{2,120}')){
      $val = $mm.Value.TrimEnd([char]0); if($val.Length -lt 6 -or $seenS.Contains($val)){ continue }; $seenS[$val] = $true
    }
    $k2 = 0
    foreach($val in $seenS.Keys){ Write-Output ("     str: {0}" -f $val); $k2++; if($k2 -ge 40){ break } }
  }
} finally { [Runtime.InteropServices.Marshal]::FreeHGlobal($cm) }
Write-Output ("threads: total={0} scanned={1} inside CShellExecute={2}" -f $tids.Count, $scanned, $found)
[void][CS.N]::SymCleanup($h)
[void][CS.N]::CloseHandle($script:hp)

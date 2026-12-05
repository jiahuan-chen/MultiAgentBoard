# thread_probe.ps1 -- inspect threads of a live process: list recently created threads with their
# start module, and dump a given thread's stack (return addresses -> module+offset -> symbol via PDB).
#   -List -SinceMinutes 15                 : threads created in the last N minutes
#   -Tid 40172                             : full stack dump of one thread (loose: every module pointer is listed,
#                                             "*" marks values that follow a call instruction)
# Read-only: a dumped thread is suspended for the few ms needed to copy its stack.
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([int]$TargetPid = 7744, [int[]]$Tid = @(), [switch]$List, [double]$SinceMinutes = 15, [int]$MaxLines = 70, [string]$Store = 'D:\downloads')
Add-Type -Namespace TP -Name N -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr CreateToolhelp32Snapshot(uint flags, uint pid);
[DllImport("kernel32.dll")] public static extern bool Thread32First(IntPtr h, ref TE e);
[DllImport("kernel32.dll")] public static extern bool Thread32Next(IntPtr h, ref TE e);
[StructLayout(LayoutKind.Sequential)] public struct TE { public uint Size; public uint Usage; public uint Tid; public uint OwnerPid; public int BasePri; public int DeltaPri; public uint Flags; }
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
$script:mods = @($proc.Modules | ForEach-Object { [pscustomobject]@{ Base = [int64]$_.BaseAddress; Size = [int64]$_.ModuleMemorySize; Name = $_.ModuleName; File = $_.FileName } } | Sort-Object Base)
$script:bases = [long[]]($script:mods | ForEach-Object { $_.Base })
$script:hp = [TP.N]::OpenProcess(0x0410, $false, [uint32]$TargetPid)
function Find-Mod([int64]$a){
    $lo = 0; $hi = $script:bases.Length - 1; $best = -1
    while($lo -le $hi){ $mid = ($lo + $hi) -shr 1; if($script:bases[$mid] -le $a){ $best = $mid; $lo = $mid + 1 } else { $hi = $mid - 1 } }
    if($best -lt 0){ return $null }
    $m = $script:mods[$best]
    if($a -lt ($m.Base + $m.Size)){ return $m }
    return $null
}
function Test-IsRet([int64]$addr){
    $b = New-Object byte[] 8; $r = [IntPtr]::Zero
    if(-not [TP.N]::ReadProcessMemory($script:hp, [IntPtr]::new($addr - 8), $b, [IntPtr]8, [ref]$r)){ return $false }
    if($b[3] -eq 0xE8){ return $true }
    foreach($k in @(1,2,3,4,5,6)){ if($b[$k] -eq 0xFF -and ((($b[$k+1] -shr 3) -band 7) -eq 2)){ return $true } }
    return $false
}
function Read-Mem([int64]$addr, [int]$len){
    $buf = New-Object byte[] $len; $n = 0
    while($n -lt $len){
        $chunk = [Math]::Min(65536, $len - $n)
        $part = New-Object byte[] $chunk; $got = [IntPtr]::Zero
        if(-not [TP.N]::ReadProcessMemory($script:hp, [IntPtr]::new($addr + $n), $part, [IntPtr]$chunk, [ref]$got)){ break }
        $g = $got.ToInt64(); if($g -le 0){ break }
        [Array]::Copy($part, 0, $buf, $n, $g); $n += $g
        if($g -lt $chunk){ break }
    }
    if($n -le 0){ return $null }
    if($n -lt $len){ $b2 = New-Object byte[] $n; [Array]::Copy($buf, $b2, $n); return $b2 }
    return $buf
}
# ---- symbols ----
$symH = [TP.N]::GetCurrentProcess()
[void][TP.N]::SymSetOptions(0x2 -bor 0x4 -bor 0x200 -bor 0x400000)
[void][TP.N]::SymInitializeW($symH, $Store, $false)
$script:symMods = @{}
$script:symCache = @{}
function Resolve-Addr([object]$m, [int64]$rva){
    $key = $m.Name + '+' + $rva
    if($script:symCache.ContainsKey($key)){ return $script:symCache[$key] }
    if(-not $script:symMods.ContainsKey($m.Name)){ [void][TP.N]::SymLoadModuleExW($symH, [IntPtr]::Zero, $m.File, $null, [uint64]$m.Base, [uint32]$m.Size, [IntPtr]::Zero, 0); $script:symMods[$m.Name] = $true }
    $si = New-Object 'TP.N+SYMBOL_INFO'; $si.SizeOfStruct = 88; $si.MaxNameLen = 1024; $disp = [uint64]0
    $r = $null
    if([TP.N]::SymFromAddrW($symH, [uint64]($m.Base + $rva), [ref]$disp, [ref]$si)){ $r = ('{0}!{1}+0x{2:X}' -f $m.Name, $si.Name, $disp) }
    $script:symCache[$key] = $r
    return $r
}
function Get-TidList(){
    $l = New-Object System.Collections.ArrayList
    $h = [TP.N]::CreateToolhelp32Snapshot(4, 0)
    if($h -eq [IntPtr](-1)){ return $l }
    $e = New-Object 'TP.N+TE'; $e.Size = [uint32][Runtime.InteropServices.Marshal]::SizeOf([type]'TP.N+TE')
    if([TP.N]::Thread32First($h, [ref]$e)){
        while($true){
            if($e.OwnerPid -eq $TargetPid){ [void]$l.Add([int]$e.Tid) }
            if(-not [TP.N]::Thread32Next($h, [ref]$e)){ break }
        }
    }
    [void][TP.N]::CloseHandle($h)
    return $l
}
function Get-ThreadInfo([int]$tid){
    $ht = [TP.N]::OpenThread(0x004A, $false, [uint32]$tid)
    if($ht -eq [IntPtr]::Zero){ return $null }
    $c = 0L; $x = 0L; $k = 0L; $u = 0L; $created = $null
    if([TP.N]::GetThreadTimes($ht, [ref]$c, [ref]$x, [ref]$k, [ref]$u)){ $created = [datetime]::FromFileTime($c) }
    $sa = [IntPtr]::Zero; $ret = 0
    [void][TP.N]::NtQI_Start($ht, 9, [ref]$sa, 8, [ref]$ret)
    [void][TP.N]::CloseHandle($ht)
    return [pscustomobject]@{ Created = $created; Start = $sa.ToInt64() }
}
function Dump-Stack([int]$tid, [switch]$Loose){
    $ht = [TP.N]::OpenThread(0x004A, $false, [uint32]$tid)
    if($ht -eq [IntPtr]::Zero){ Write-Output ("  tid {0}: cannot open" -f $tid); return }
    $sb = 0L; $sl = 0L; $rsp = 0L; $rip = 0L; $stack = $null
    try {
        $tbi = New-Object 'TP.N+TBI'; $ret = 0
        if([TP.N]::NtQI_Tbi($ht, 0, [ref]$tbi, [Runtime.InteropServices.Marshal]::SizeOf([type]'TP.N+TBI'), [ref]$ret) -eq 0){
            $tb = Read-Mem ($tbi.Teb.ToInt64() + 8) 16
            if($tb){ $sb = [BitConverter]::ToInt64($tb, 0); $sl = [BitConverter]::ToInt64($tb, 8) }
        }
        [void][TP.N]::SuspendThread($ht)
        try {
            $cm = [Runtime.InteropServices.Marshal]::AllocHGlobal(1264)
            try {
                $ctx = [IntPtr]((($cm.ToInt64() + 15) -band -16))
                [Runtime.InteropServices.Marshal]::WriteInt32($ctx, 0x30, 0x00100001)
                if([TP.N]::GetThreadContext($ht, $ctx)){
                    $rsp = [Runtime.InteropServices.Marshal]::ReadIntPtr($ctx, 0x98).ToInt64()
                    $rip = [Runtime.InteropServices.Marshal]::ReadIntPtr($ctx, 0xF8).ToInt64()
                }
            } finally { [Runtime.InteropServices.Marshal]::FreeHGlobal($cm) }
        } finally { [void][TP.N]::ResumeThread($ht) }
        $lo = $rsp
        if($lo -lt $sl -or $lo -ge $sb){ $lo = $sl }
        $len = [int][Math]::Min(131072, $sb - $lo)
        if($len -gt 0){ $stack = Read-Mem $lo $len }
    } catch { Write-Output ("  tid {0}: error {1}" -f $tid, $_.Exception.Message) } finally { [void][TP.N]::CloseHandle($ht) }
    $rm = Find-Mod $rip
    $rs = if($rm){ Resolve-Addr $rm ($rip - $rm.Base) } else { $null }
    Write-Output ("  tid {0}: rip={1} rsp=0x{2:X} stack {3} bytes" -f $tid, $(if($rs){ $rs } elseif($rm){ '{0}+0x{1:X}' -f $rm.Name, ($rip - $rm.Base) } else { '0x{0:X}' -f $rip }), $lo, $(if($stack){ $stack.Length } else { 0 }))
    if(-not $stack){ return }
    $n = 0; $last = ''
    for($i = 0; $i -le $stack.Length - 8; $i += 8){
        $v = [BitConverter]::ToInt64($stack, $i)
        if($v -le 0x10000 -or ($v -band 3) -ne 0){ continue }
        $m = Find-Mod $v
        if(-not $m){ continue }
        $isRet = Test-IsRet $v
        if(-not $isRet -and -not $Loose){ continue }
        $s = Resolve-Addr $m ($v - $m.Base)
        if(-not $s){ $s = '{0}+0x{1:X}' -f $m.Name, ($v - $m.Base) }
        if($s -eq $last){ continue }
        $last = $s
        Write-Output ("     {0}{1}" -f $(if($isRet){ '* ' } else { '  ' }), $s)
        $n++; if($n -ge $MaxLines){ break }
    }
    $txt = [Text.Encoding]::Unicode.GetString($stack)
    $seenS = [ordered]@{}
    foreach($mm in [regex]::Matches($txt, '[\x20-\x7E\u4E00-\u9FFF]{5,200}')){
        $val = $mm.Value.Trim()
        if($val.Length -lt 5 -or $seenS.Contains($val)){ continue }
        $seenS[$val] = $true
    }
    $k = 0
    foreach($val in $seenS.Keys){ Write-Output ("     str: {0}" -f $val); $k++; if($k -ge 80){ break } }
}
if($List){
    $since = (Get-Date).AddMinutes(-$SinceMinutes)
    $rows = New-Object System.Collections.ArrayList
    foreach($t in (Get-TidList)){
        $i = Get-ThreadInfo $t
        if($i -and $i.Created -and $i.Created -ge $since){
            $sm = Find-Mod $i.Start
            [void]$rows.Add([pscustomobject]@{ Created = $i.Created; Tid = $t; Start = $(if($sm){ '{0}+0x{1:X}' -f $sm.Name, ($i.Start - $sm.Base) } else { '0x{0:X}' -f $i.Start }); StartMod = $(if($sm){ $sm.Name } else { '?' }) })
        }
    }
    Write-Output ("threads of pid {0} created since {1:HH:mm:ss}: {2} (total threads {3})" -f $TargetPid, $since, $rows.Count, (Get-TidList).Count)
    foreach($r in ($rows | Sort-Object Created)){ Write-Output ("  {0:HH:mm:ss.fff} tid={1,-6} {2}" -f $r.Created, $r.Tid, $r.Start) }
}
foreach($t in $Tid){ Dump-Stack $t -Loose:($Loose.IsPresent) }
[void][TP.N]::CloseHandle($script:hp)
[void][TP.N]::SymCleanup($symH)

# worker_catch.ps1 -- burst files in a Desktop sub-folder while sampling explorer.exe for NEW threads
# every ~20 ms; each new thread's stack (Rsp..StackBase, return addresses -> module+offset) is copied.
# Goal: catch the shell worker thread BEFORE it raises the "no association" dialog.
# Offsets are resolved to nearest exported symbol with the system dbghelp (no PDB, exports only).
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param(
    [int]$TargetPid = 7744,
    [string]$BurstDir = 'C:\Users\Windows\Desktop\MultiAgentBoard\logs\probe_catch',
    [int]$N = 300, [int]$PreMs = 1500, [int]$PostMs = 9000, [int]$IntervalMs = 20, [int]$MaxChain = 18,
    [int]$MaxPerThread = 3, [switch]$NoCleanup
)
Add-Type -Namespace WC -Name N -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr OpenThread(uint access, bool inherit, uint tid);
[DllImport("kernel32.dll")] public static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);
[DllImport("kernel32.dll")] public static extern bool ReadProcessMemory(IntPtr h, IntPtr addr, byte[] buf, IntPtr size, out IntPtr read);
[DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
[DllImport("kernel32.dll")] public static extern int SuspendThread(IntPtr h);
[DllImport("kernel32.dll")] public static extern int ResumeThread(IntPtr h);
[DllImport("kernel32.dll")] public static extern bool GetThreadContext(IntPtr h, IntPtr ctx);
[DllImport("kernel32.dll")] public static extern IntPtr GetCurrentProcess();
[DllImport("ntdll.dll", EntryPoint="NtQueryInformationThread")] public static extern int NtQI_Tbi(IntPtr h, int cls, ref TBI info, int len, out int ret);
[StructLayout(LayoutKind.Sequential)] public struct TBI { public int ExitStatus; public int Pad; public IntPtr Teb; public IntPtr Pid; public IntPtr Tid; public IntPtr Affinity; public int Priority; public int BasePriority; }
[DllImport("dbghelp.dll", SetLastError=true)] public static extern uint SymSetOptions(uint o);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymInitializeW(IntPtr h, string path, bool invade);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern ulong SymLoadModuleExW(IntPtr h, IntPtr hFile, string image, string module, ulong baseOfImage, uint size, IntPtr data, uint flags);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymFromAddrW(IntPtr h, ulong addr, out ulong disp, ref SYMBOL_INFO info);
[DllImport("dbghelp.dll", SetLastError=true)] public static extern bool SymCleanup(IntPtr h);
[StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] public struct SYMBOL_INFO { public uint SizeOfStruct; public uint TypeIndex; public ulong Reserved1; public ulong Reserved2; public uint Index; public uint Size; public ulong ModBase; public uint Flags; public ulong Value; public ulong Address; public uint Register; public uint Scope; public uint Tag; public uint NameLen; public uint MaxNameLen; [MarshalAs(UnmanagedType.ByValTStr, SizeConst=1024)] public string Name; }
'@
$proc0 = Get-Process -Id $TargetPid
$script:mods = @($proc0.Modules | ForEach-Object { [pscustomobject]@{ Base = [int64]$_.BaseAddress; Size = [int64]$_.ModuleMemorySize; Name = $_.ModuleName; File = $_.FileName } } | Sort-Object Base)
$script:bases = [long[]]($script:mods | ForEach-Object { $_.Base })
$script:hp = [WC.N]::OpenProcess(0x0410, $false, [uint32]$TargetPid)
Write-Output ("target pid {0} ({1}), modules={2}, threads={3}" -f $TargetPid, $proc0.ProcessName, $script:mods.Count, $proc0.Threads.Count)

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
    if(-not [WC.N]::ReadProcessMemory($script:hp, [IntPtr]::new($addr - 8), $b, [IntPtr]8, [ref]$r)){ return $false }
    if($b[3] -eq 0xE8){ return $true }
    foreach($k in @(1,2,3,4,5,6)){ if($b[$k] -eq 0xFF -and ((($b[$k+1] -shr 3) -band 7) -eq 2)){ return $true } }
    return $false
}
function Read-Mem([int64]$addr, [int]$len){
    $buf = New-Object byte[] $len; $n = 0
    while($n -lt $len){
        $chunk = [Math]::Min(65536, $len - $n)
        $part = New-Object byte[] $chunk; $got = [IntPtr]::Zero
        if(-not [WC.N]::ReadProcessMemory($script:hp, [IntPtr]::new($addr + $n), $part, [IntPtr]$chunk, [ref]$got)){ break }
        $g = $got.ToInt64(); if($g -le 0){ break }
        [Array]::Copy($part, 0, $buf, $n, $g); $n += $g
        if($g -lt $chunk){ break }
    }
    if($n -le 0){ return $null }
    if($n -lt $len){ $b2 = New-Object byte[] $n; [Array]::Copy($buf, $b2, $n); return $b2 }
    return $buf
}
$ctxMem = [Runtime.InteropServices.Marshal]::AllocHGlobal(1264)
$ctx = [IntPtr]((($ctxMem.ToInt64() + 15) -band -16))
function Get-StackChain([int]$tid){
    $ht = [WC.N]::OpenThread(0x004A, $false, [uint32]$tid)
    if($ht -eq [IntPtr]::Zero){ return $null }
    $sb = 0L; $sl = 0L; $rsp = 0L; $rip = 0L; $stack = $null; $chain = @()
    try {
        $tbi = New-Object 'WC.N+TBI'; $ret = 0
        if([WC.N]::NtQI_Tbi($ht, 0, [ref]$tbi, [Runtime.InteropServices.Marshal]::SizeOf([type]'WC.N+TBI'), [ref]$ret) -eq 0){
            $tb = Read-Mem ($tbi.Teb.ToInt64() + 8) 16
            if($tb){ $sb = [BitConverter]::ToInt64($tb, 0); $sl = [BitConverter]::ToInt64($tb, 8) }
        }
        [void][WC.N]::SuspendThread($ht)
        try {
            [Runtime.InteropServices.Marshal]::WriteInt32($ctx, 0x30, 0x00100001)
            if([WC.N]::GetThreadContext($ht, $ctx)){
                $rsp = [Runtime.InteropServices.Marshal]::ReadIntPtr($ctx, 0x98).ToInt64()
                $rip = [Runtime.InteropServices.Marshal]::ReadIntPtr($ctx, 0xF8).ToInt64()
            }
        } finally { [void][WC.N]::ResumeThread($ht) }
        $lo = $rsp
        if($lo -lt $sl -or $lo -ge $sb){ $lo = $sl }
        $len = [int][Math]::Min(131072, $sb - $lo)
        if($len -gt 0){ $stack = Read-Mem $lo $len }
    } catch { } finally { [void][WC.N]::CloseHandle($ht) }
    $rm = Find-Mod $rip
    if($rm){ $chain += ('{0}+0x{1:X}' -f $rm.Name, ($rip - $rm.Base)) }
    if($stack){
        $last = ''
        for($i = 0; $i -le $stack.Length - 8; $i += 8){
            $v = [BitConverter]::ToInt64($stack, $i)
            if($v -le 0x10000 -or ($v -band 3) -ne 0){ continue }
            $m = Find-Mod $v
            if($m -and (Test-IsRet $v)){
                $s = '{0}+0x{1:X}' -f $m.Name, ($v - $m.Base)
                if($s -ne $last){ $chain += $s; $last = $s }
                if($chain.Count -ge $MaxChain){ break }
            }
        }
    }
    return ($chain -join ' <- ')
}

$baseTids = [System.Collections.Generic.HashSet[int]]::new()
foreach($t in $proc0.Threads){ [void]$baseTids.Add($t.Id) }
$seen = @{}
$results = New-Object System.Collections.ArrayList
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$rs = [PowerShell]::Create()
$burstScript = { param($d,$n,$pre)
    Start-Sleep -Milliseconds $pre
    New-Item -ItemType Directory -Path $d -Force | Out-Null
    for($i = 0; $i -lt $n; $i++){ [IO.File]::WriteAllText((Join-Path $d ('g{0:d4}.pb' -f $i)), 'x') }
    return (Get-Date).ToString('HH:mm:ss.fff') }
$async = $rs.AddScript($burstScript).AddArgument($BurstDir).AddArgument($N).AddArgument($PreMs).BeginInvoke()
while($sw.ElapsedMilliseconds -lt ($PreMs + $PostMs)){
    try { $p = [System.Diagnostics.Process]::GetProcessById($TargetPid); $ths = $p.Threads } catch { break }
    $now = $sw.ElapsedMilliseconds
    foreach($t in $ths){
        if($baseTids.Contains($t.Id)){ continue }
        $cnt = 0; if($seen.ContainsKey($t.Id)){ $cnt = $seen[$t.Id] }
        if($cnt -ge $MaxPerThread){ continue }
        $seen[$t.Id] = $cnt + 1
        $sa = 0L; try { $sa = $t.StartAddress.ToInt64() } catch { $sa = 0 }
        $sm = Find-Mod $sa
        $chain = Get-StackChain $t.Id
        [void]$results.Add([pscustomobject]@{ Ms = $now; Tid = $t.Id; Start = $(if($sm){ '{0}+0x{1:X}' -f $sm.Name, ($sa - $sm.Base) } else { '0x{0:X}' -f $sa }); Chain = $chain })
    }
    Start-Sleep -Milliseconds $IntervalMs
}
try { [void]$async.AsyncWaitHandle.WaitOne(8000); $burstAt = [string](@($rs.EndInvoke($async))[0]) } catch { $burstAt = '?' }
$rs.Streams.Error.ReadAll() | ForEach-Object { "burst error: $_" }
$rs.Dispose()
[void][WC.N]::CloseHandle($script:hp)
if(-not $NoCleanup){ Remove-Item -LiteralPath $BurstDir -Recurse -Force -ErrorAction SilentlyContinue }
Write-Output ("sampling done: {0} samples over {1} ms (burst at {2}, -{3} ms in sampling)" -f $results.Count, $sw.ElapsedMilliseconds, $burstAt, $PreMs)

# ---- symbolize (exports only) ----
$symH = [WC.N]::GetCurrentProcess()
[void][WC.N]::SymSetOptions(0x2 -bor 0x4 -bor 0x200)
[void][WC.N]::SymInitializeW($symH, $null, $false)
$symCache = @{}
function Resolve-Sym([string]$tok){
    if($symCache.ContainsKey($tok)){ return $symCache[$tok] }
    $r = $null
    if($tok -match '^(.+)\+0x([0-9A-Fa-f]+)$'){
        $name = $Matches[1]; $off = [Convert]::ToInt64($Matches[2], 16)
        $m = $script:mods | Where-Object { $_.Name -ieq $name } | Select-Object -First 1
        if($m){
            if(-not $symCache.ContainsKey('MOD:' + $name)){ [void][WC.N]::SymLoadModuleExW($symH, [IntPtr]::Zero, $m.File, $null, [uint64]$m.Base, [uint32]$m.Size, [IntPtr]::Zero, 0); $symCache['MOD:' + $name] = $true }
            $si = New-Object 'WC.N+SYMBOL_INFO'
            $si.SizeOfStruct = [uint32][Runtime.InteropServices.Marshal]::SizeOf([type]'WC.N+SYMBOL_INFO'); $si.MaxNameLen = 1024
            $disp = [uint64]0
            if([WC.N]::SymFromAddrW($symH, [uint64]($m.Base + $off), [ref]$disp, [ref]$si)){ $r = ('{0}!{1}+0x{2:X}' -f $name, $si.Name, $disp) }
        }
    }
    $symCache[$tok] = $r
    return $r
}
$interesting = 'windows.storage|shcore|shell32|twinui|explorerframe|FileSync|Yun|wps|qing|kbase|kplugin|appresolver|ExplorerFrame|SHCore'
Write-Output "=== new threads (detail; samples within 6 s after the burst) ==="
foreach($r in $results){
    if($r.Ms -lt $PreMs - 300 -or $r.Ms -gt $PreMs + 6000){ continue }
    if($r.Chain -notmatch $interesting -and $r.Start -notmatch $interesting){ continue }
    $parts = @($r.Chain -split ' <- ' | Select-Object -First 14 | ForEach-Object { $s = Resolve-Sym $_; if($s){ $s } else { $_ } })
    Write-Output ("+{0,5} ms tid={1,-6} start={2,-34} {3}" -f ($r.Ms - $PreMs), $r.Tid, $r.Start, ($parts -join ' <- '))
}
Write-Output "=== histogram: start module of ALL new threads ==="
$results | Group-Object { ($_.Start -split '\+')[0] } | Sort-Object Count -Descending | ForEach-Object { Write-Output ("  {0,4} x {1}" -f $_.Count, $_.Name) }
[void][WC.N]::SymCleanup($symH)
[Runtime.InteropServices.Marshal]::FreeHGlobal($ctxMem)

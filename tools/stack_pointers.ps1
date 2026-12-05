# stack_pointers.ps1 -- read a thread's stack, treat every 8-byte slot that looks like a pointer as a pointer,
# read up to N bytes behind it and list the readable UTF-16 strings (paths, GUIDs, names) found there.
# Used to recover the argument (target) of a call whose parameters live on the heap.
# Read-only. ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([int]$TargetPid = 7744, [int[]]$Tid = @(), [int]$StackBytes = 49152, [int]$MaxPtrs = 900, [int]$DepthBytes = 384, [int]$MaxOut = 60)
Add-Type -Namespace SPT -Name N -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr OpenThread(uint access, bool inherit, uint tid);
[DllImport("kernel32.dll")] public static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);
[DllImport("kernel32.dll")] public static extern bool ReadProcessMemory(IntPtr h, IntPtr addr, byte[] buf, IntPtr size, out IntPtr read);
[DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
[DllImport("kernel32.dll")] public static extern int SuspendThread(IntPtr h);
[DllImport("kernel32.dll")] public static extern int ResumeThread(IntPtr h);
[DllImport("kernel32.dll")] public static extern bool GetThreadContext(IntPtr h, IntPtr ctx);
[DllImport("ntdll.dll", EntryPoint="NtQueryInformationThread")] public static extern int NtQI_Tbi(IntPtr h, int cls, ref TBI info, int len, out int ret);
[StructLayout(LayoutKind.Sequential)] public struct TBI { public int ExitStatus; public int Pad; public IntPtr Teb; public IntPtr Pid; public IntPtr Tid; public IntPtr Affinity; public int Priority; public int BasePriority; }
'@
$hp = [SPT.N]::OpenProcess(0x0410, $false, [uint32]$TargetPid)
function Read-Mem([int64]$addr, [int]$len){
    $buf = New-Object byte[] $len; $n = 0
    while($n -lt $len){ $step = [Math]::Min(8192, $len - $n); $part = New-Object byte[] $step; $g = [IntPtr]::Zero
        if(-not [SPT.N]::ReadProcessMemory($hp, [IntPtr]::new($addr + $n), $part, [IntPtr]$step, [ref]$g)){ break }
        $gg = $g.ToInt64(); if($gg -le 0){ break }; [Array]::Copy($part, 0, $buf, $n, $gg); $n += $gg; if($gg -lt $step){ break } }
    if($n -le 0){ return $null }
    if($n -lt $len){ $b2 = New-Object byte[] $n; [Array]::Copy($buf, $b2, $n); return $b2 }
    return $buf
}
$cm = [Runtime.InteropServices.Marshal]::AllocHGlobal(1264 + 16); $ctx = [IntPtr]((($cm.ToInt64() + 15) -band -16))
$rx = [regex]'[\x20-\x7E\u4E00-\u9FFF]{4,240}'
foreach($t in $Tid){
    $ht = [SPT.N]::OpenThread(0x004A, $false, [uint32]$t)
    if($ht -eq [IntPtr]::Zero){ Write-Output "tid $t : cannot open (gone?)"; continue }
    $sb = 0L; $sl = 0L; $rsp = 0L; $stack = $null; $regs = @()
    try {
        $tbi = New-Object 'SPT.N+TBI'; $ret = 0
        if([SPT.N]::NtQI_Tbi($ht, 0, [ref]$tbi, [Runtime.InteropServices.Marshal]::SizeOf([type]'SPT.N+TBI'), [ref]$ret) -eq 0){
            $tb = Read-Mem ($tbi.Teb.ToInt64() + 8) 16
            if($tb){ $sb = [BitConverter]::ToInt64($tb, 0); $sl = [BitConverter]::ToInt64($tb, 8) }
        }
        [void][SPT.N]::SuspendThread($ht)
        try {
            [Runtime.InteropServices.Marshal]::WriteInt32($ctx, 0x30, 0x00100003)
            if([SPT.N]::GetThreadContext($ht, $ctx)){
                $rsp = [Runtime.InteropServices.Marshal]::ReadIntPtr($ctx, 0x98).ToInt64()
                foreach($o in @(0x78,0x80,0x88,0x90,0xA0,0xA8,0xB0,0xB8,0xC0,0xC8,0xD0,0xD8,0xE0,0xE8,0xF0)){ $regs += [Runtime.InteropServices.Marshal]::ReadIntPtr($ctx, $o).ToInt64() }
            }
        } finally { [void][SPT.N]::ResumeThread($ht) }
        $lo = $rsp; if($lo -lt $sl -or $lo -ge $sb){ $lo = $sl }
        $len = [int][Math]::Min($StackBytes, $sb - $lo)
        if($len -gt 0){ $stack = Read-Mem $lo $len }
    } catch { Write-Output "tid $t : error $($_.Exception.Message)" } finally { [void][SPT.N]::CloseHandle($ht) }
    if(-not $stack){ Write-Output "tid $t : no stack"; continue }
    $cands = New-Object System.Collections.ArrayList
    foreach($r in $regs){ [void]$cands.Add($r) }
    for($i = 0; $i -le $stack.Length - 8; $i += 8){ [void]$cands.Add([BitConverter]::ToInt64($stack, $i)) }
    $seen = @{}; $out = [ordered]@{}; $n = 0
    foreach($v in $cands){
        if($v -lt 0x10000 -or $v -gt 0x7FFFFFFFFFFF -or ($v -band 7) -ne 0){ continue }
        if($seen.ContainsKey($v)){ continue }
        $seen[$v] = $true
        $n++; if($n -gt $MaxPtrs){ break }
        $blk = Read-Mem $v $DepthBytes
        if(-not $blk){ continue }
        $txt = [Text.Encoding]::Unicode.GetString($blk)
        foreach($m in $rx.Matches($txt)){
            $s = $m.Value.Trim()
            if($s.Length -lt 5){ continue }
            if($s -match '^[0-9A-Fa-f\-\. ]+$'){ continue }
            if(-not $out.Contains($s)){ $out[$s] = $v }
        }
        # PIDL hint: a unicode path stored right after a PIDL header (SIGDN) -> also scan as UTF-16 from offset 6
    }
    Write-Output ("=== tid {0}: stack {1} bytes, pointers followed: {2}, strings: {3} ===" -f $t, $stack.Length, [Math]::Min($n, $MaxPtrs), $out.Count)
    $k = 0
    foreach($s in $out.Keys){ Write-Output ("   {0}" -f $s); $k++; if($k -ge $MaxOut){ break } }
}
[Runtime.InteropServices.Marshal]::FreeHGlobal($cm)
[void][SPT.N]::CloseHandle($hp)

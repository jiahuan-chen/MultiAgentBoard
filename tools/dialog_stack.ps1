# dialog_stack.ps1 -- poor man's stack walk of the threads that own "Explorer.EXE" dialogs.
# For every such dialog: the owning thread's start address (module+offset), its instruction pointer,
# and the return addresses found on its stack (Rsp..StackBase) mapped to module+offset.
# Read-only: the dialog thread is suspended for the few milliseconds needed to copy its stack.
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([int]$TargetPid = 0, [int]$MaxBytes = 262144, [int]$MaxChain = 90)
Add-Type -Namespace DST -Name N -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
[DllImport("kernel32.dll")] public static extern IntPtr OpenThread(uint access, bool inherit, uint tid);
[DllImport("kernel32.dll")] public static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);
[DllImport("kernel32.dll")] public static extern bool ReadProcessMemory(IntPtr h, IntPtr addr, byte[] buf, IntPtr size, out IntPtr read);
[DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
[DllImport("kernel32.dll")] public static extern int SuspendThread(IntPtr h);
[DllImport("kernel32.dll")] public static extern int ResumeThread(IntPtr h);
[DllImport("kernel32.dll")] public static extern bool GetThreadContext(IntPtr h, IntPtr ctx);
[DllImport("ntdll.dll", EntryPoint="NtQueryInformationThread")] public static extern int NtQI_Tbi(IntPtr h, int cls, ref TBI info, int len, out int ret);
[DllImport("ntdll.dll", EntryPoint="NtQueryInformationThread")] public static extern int NtQI_Start(IntPtr h, int cls, ref IntPtr info, int len, out int ret);
[StructLayout(LayoutKind.Sequential)] public struct TBI { public int ExitStatus; public int Pad; public IntPtr Teb; public IntPtr Pid; public IntPtr Tid; public IntPtr Affinity; public int Priority; public int BasePriority; }
'@
$script:dialogs = New-Object System.Collections.ArrayList
$cb = [DST.N+EnumWindowsProc]{ param($h,$l)
    $c = New-Object System.Text.StringBuilder 256; [void][DST.N]::GetClassName($h,$c,256)
    if($c.ToString() -eq '#32770'){
        $t = New-Object System.Text.StringBuilder 256; [void][DST.N]::GetWindowText($h,$t,256)
        if($t.ToString() -eq 'Explorer.EXE'){
            $p = 0; $tid = [DST.N]::GetWindowThreadProcessId($h,[ref]$p)
            if($TargetPid -eq 0 -or $p -eq $TargetPid){ [void]$script:dialogs.Add([pscustomobject]@{ H = [int64]$h; Pid = [int]$p; Tid = [int]$tid }) }
        }
    }
    return $true }
[void][DST.N]::EnumWindows($cb,[IntPtr]::Zero)
Write-Output ("Explorer.EXE dialogs found: {0}" -f $script:dialogs.Count)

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
    if(-not [DST.N]::ReadProcessMemory($script:hp, [IntPtr]::new($addr - 8), $b, [IntPtr]8, [ref]$r)){ return $false }
    if($b[3] -eq 0xE8){ return $true }
    foreach($k in @(1,2,3,4,5,6)){ if($b[$k] -eq 0xFF -and ((($b[$k+1] -shr 3) -band 7) -eq 2)){ return $true } }
    return $false
}
function Read-Mem([int64]$addr, [int]$len){
    $buf = New-Object byte[] $len; $r = [IntPtr]::Zero
    $n = 0
    while($n -lt $len){
        $chunk = [Math]::Min(65536, $len - $n)
        $part = New-Object byte[] $chunk; $got = [IntPtr]::Zero
        if(-not [DST.N]::ReadProcessMemory($script:hp, [IntPtr]::new($addr + $n), $part, [IntPtr]$chunk, [ref]$got)){ break }
        $g = $got.ToInt64(); if($g -le 0){ break }
        [Array]::Copy($part, 0, $buf, $n, $g); $n += $g
        if($g -lt $chunk){ break }
    }
    if($n -le 0){ return $null }
    if($n -lt $len){ $buf2 = New-Object byte[] $n; [Array]::Copy($buf, $buf2, $n); return $buf2 }
    return $buf
}

$ctxMem = [Runtime.InteropServices.Marshal]::AllocHGlobal(1264)
$ctx = [IntPtr]((($ctxMem.ToInt64() + 15) -band -16))
try {
    foreach($pg in ($script:dialogs | Group-Object Pid)){
        $procId = [int]$pg.Name
        $proc = Get-Process -Id $procId -ErrorAction SilentlyContinue
        $script:mods = @($proc.Modules | ForEach-Object { [pscustomobject]@{ Base = [int64]$_.BaseAddress; Size = [int64]$_.ModuleMemorySize; Name = $_.ModuleName } } | Sort-Object Base)
        $script:bases = [long[]]($script:mods | ForEach-Object { $_.Base })
        $script:hp = [DST.N]::OpenProcess(0x0410, $false, [uint32]$procId)
        Write-Output ("=== pid {0} ({1}) modules={2} ===" -f $procId, $proc.ProcessName, $script:mods.Count)
        foreach($d in $pg.Group){
            $ht = [DST.N]::OpenThread(0x004A, $false, [uint32]$d.Tid)
            if($ht -eq [IntPtr]::Zero){ Write-Output ("  tid {0}: OpenThread failed {1}" -f $d.Tid, [Runtime.InteropServices.Marshal]::GetLastWin32Error()); continue }
            $startAddr = [IntPtr]::Zero; $ret = 0
            $tbi = New-Object 'DST.N+TBI'
            $sb = 0L; $sl = 0L; $rsp = 0L; $rip = 0L; $stack = $null
            try {
                $s1 = [DST.N]::NtQI_Tbi($ht, 0, [ref]$tbi, [Runtime.InteropServices.Marshal]::SizeOf([type]'DST.N+TBI'), [ref]$ret)
                if($s1 -eq 0){
                    $tb = Read-Mem ($tbi.Teb.ToInt64() + 8) 16
                    if($tb){ $sb = [BitConverter]::ToInt64($tb, 0); $sl = [BitConverter]::ToInt64($tb, 8) }
                }
                [void][DST.N]::NtQI_Start($ht, 9, [ref]$startAddr, 8, [ref]$ret)
                [void][DST.N]::SuspendThread($ht)
                try {
                    [Runtime.InteropServices.Marshal]::WriteInt32($ctx, 0x30, 0x00100001)
                    if([DST.N]::GetThreadContext($ht, $ctx)){
                        $rsp = [Runtime.InteropServices.Marshal]::ReadIntPtr($ctx, 0x98).ToInt64()
                        $rip = [Runtime.InteropServices.Marshal]::ReadIntPtr($ctx, 0xF8).ToInt64()
                    }
                } finally { [void][DST.N]::ResumeThread($ht) }
                $lo = $rsp
                if($lo -lt $sl -or $lo -ge $sb){ $lo = $sl }
                $len = [int][Math]::Min($MaxBytes, $sb - $lo)
                if($len -gt 0){ $stack = Read-Mem $lo $len }
            } catch { Write-Output ("  tid {0}: error {1}" -f $d.Tid, $_.Exception.Message) }
            finally { [void][DST.N]::CloseHandle($ht) }
            $sm = if($startAddr.ToInt64() -ne 0){ Find-Mod $startAddr.ToInt64() } else { $null }
            $rm = if($rip -ne 0){ Find-Mod $rip } else { $null }
            Write-Output ("  -- dialog 0x{0:X} tid={1} start={2} rip={3} stackBase=0x{4:X} rsp=0x{5:X} ({6} bytes read)" -f $d.H, $d.Tid, $(if($sm){ '{0}+0x{1:X}' -f $sm.Name, ($startAddr.ToInt64() - $sm.Base) } else { '0x{0:X}' -f $startAddr.ToInt64() }), $(if($rm){ '{0}+0x{1:X}' -f $rm.Name, ($rip - $rm.Base) } else { '?' }), $sb, $lo, $(if($stack){ $stack.Length } else { 0 }))
            if($stack){
                $chain = New-Object System.Collections.ArrayList
                $last = ''
                for($i = 0; $i -le $stack.Length - 8; $i += 8){
                    $v = [BitConverter]::ToInt64($stack, $i)
                    if($v -le 0x10000 -or ($v -band 3) -ne 0){ continue }
                    $m = Find-Mod $v
                    if($m -and (Test-IsRet $v)){
                        $s = '{0}+0x{1:X}' -f $m.Name, ($v - $m.Base)
                        if($s -ne $last){ [void]$chain.Add($s); $last = $s }
                        if($chain.Count -ge $MaxChain){ break }
                    }
                }
                $j = 0
                foreach($s in $chain){ Write-Output ("       [{0,2}] {1}" -f $j, $s); $j++ }
            }
        }
        [void][DST.N]::CloseHandle($script:hp)
    }
} finally { [Runtime.InteropServices.Marshal]::FreeHGlobal($ctxMem) }

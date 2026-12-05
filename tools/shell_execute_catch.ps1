# shell_execute_catch.ps1 -- high-rate in-process watcher (compiled C#): while bursts of files are
# created and deleted inside a Desktop sub-folder, poll EVERY thread of explorer.exe (~2 ms/pass;
# thread handles are cached; one thread refreshes the thread list, another scans); when a thread's
# instruction pointer or the top of its stack is inside the shell's CShellExecute functions, copy that
# thread's stack. Afterwards print: RIP symbol, return-address chain (PDB names) and path-like UTF-16
# strings found on the stack (= what was being opened).
# Read-only for the system: threads are suspended only for the microseconds needed to copy a stack.
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param(
    [int]$TargetPid = 7744,
    [string]$BurstRoot = 'C:\Users\Windows\Desktop\MultiAgentBoard\logs\probe_sx',
    [int]$N = 300,
    [int[]]$CreateAtMs = @(1000, 5000), [int[]]$DeleteAtMs = @(3000, 7000), [int]$TotalMs = 11000,
    [int]$MaxHits = 120, [int]$StackBytes = 49152, [int]$MaxChain = 80, [string]$Store = 'D:\downloads',
    [int]$TopBytes = 2560
)
$src = @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
namespace SW {
public class Hit { public int Tid; public long Pass; public long Ms; public long Rip; public long Rsp; public byte[] Stack; }
public static class Watcher {
  [StructLayout(LayoutKind.Sequential)] public struct TE { public uint Size, Usage, Tid, OwnerPid; public int BasePri, DeltaPri; public uint Flags; }
  [DllImport("kernel32.dll", SetLastError=true)] static extern IntPtr OpenThread(uint a, bool i, uint tid);
  [DllImport("kernel32.dll", SetLastError=true)] static extern IntPtr OpenProcess(uint a, bool i, uint pid);
  [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
  [DllImport("kernel32.dll")] static extern int SuspendThread(IntPtr h);
  [DllImport("kernel32.dll")] static extern int ResumeThread(IntPtr h);
  [DllImport("kernel32.dll")] static extern bool GetThreadContext(IntPtr h, IntPtr ctx);
  [DllImport("kernel32.dll")] static extern bool ReadProcessMemory(IntPtr h, IntPtr addr, byte[] buf, IntPtr size, out IntPtr read);
  [DllImport("kernel32.dll")] static extern IntPtr CreateToolhelp32Snapshot(uint flags, uint pid);
  [DllImport("kernel32.dll")] static extern bool Thread32First(IntPtr h, ref TE e);
  [DllImport("kernel32.dll")] static extern bool Thread32Next(IntPtr h, ref TE e);
  public static List<Hit> Hits = new List<Hit>();
  public static long Passes = 0; public static string Error = null; public static int ThreadsSeen = 0;
  static long[] _ranges; static long _modBase, _modEnd; static IntPtr _ctx;
  static List<uint> _tids = new List<uint>();
  static long _win32uBase, _win32uEnd;
  public static string Timeline = "";
  static bool InRange(long addr) { for (int i = 0; i < _ranges.Length; i += 2) { if (addr >= _ranges[i] && addr < _ranges[i + 1]) return true; } return false; }
  static void SnapLoop(int pid, int totalMs) {
    var sw = Stopwatch.StartNew();
    while (sw.ElapsedMilliseconds < totalMs) {
      var l = new List<uint>();
      IntPtr snap = CreateToolhelp32Snapshot(4, 0);
      if (snap != new IntPtr(-1)) {
        TE e = new TE(); e.Size = (uint)Marshal.SizeOf(typeof(TE));
        if (Thread32First(snap, ref e)) { do { if (e.OwnerPid == (uint)pid) l.Add(e.Tid); } while (Thread32Next(snap, ref e)); }
        CloseHandle(snap);
      }
      if (l.Count > 0) { _tids = l; ThreadsSeen = l.Count; }
    }
  }
  static void Burst(string dir, int nFiles, bool create, ref string timeline, Stopwatch sw) {
    if (create) { Directory.CreateDirectory(dir); for (int i = 0; i < nFiles; i++) File.WriteAllText(Path.Combine(dir, "h" + i.ToString("D4") + ".pb"), "x"); }
    else { try { Directory.Delete(dir, true); } catch { } }
    timeline += (create ? "create " : "delete ") + dir.Substring(dir.Length - 1) + "=+" + sw.ElapsedMilliseconds + " ";
  }
  public static void Run(int pid, long modBase, long modSize, long[] rvas, long win32uBase, long win32uSize, int totalMs, int[] createAt, int[] deleteAt, string burstRoot, int nFiles, int maxHits, int stackBytes, int topBytes) {
    try {
      _modBase = modBase; _modEnd = modBase + modSize; _win32uBase = win32uBase; _win32uEnd = win32uBase + win32uSize;
      _ranges = new long[rvas.Length * 2];
      for (int i = 0; i < rvas.Length; i++) { _ranges[i * 2] = modBase + rvas[i]; _ranges[i * 2 + 1] = modBase + rvas[i] + 0x900; }
      IntPtr cm = Marshal.AllocHGlobal(1264 + 16); _ctx = new IntPtr((cm.ToInt64() + 15) & ~15L);
      IntPtr hp = OpenProcess(0x0410, false, (uint)pid);
      Thread snap = new Thread(() => SnapLoop(pid, totalMs + 1000)); snap.IsBackground = true; snap.Start();
      var handles = new Dictionary<uint, IntPtr>();
      var count = new Dictionary<int, int>();
      var sw = Stopwatch.StartNew(); string timeline = "";
      int ci = 0, di = 0; IntPtr got;
      byte[] top = new byte[topBytes];
      while (sw.ElapsedMilliseconds < totalMs) {
        long now = sw.ElapsedMilliseconds;
        while (ci < createAt.Length && now >= createAt[ci]) { Burst(Path.Combine(burstRoot, ((char)('a' + ci)).ToString()), nFiles, true, ref timeline, sw); ci++; }
        while (di < deleteAt.Length && now >= deleteAt[di]) { Burst(Path.Combine(burstRoot, ((char)('a' + di)).ToString()), nFiles, false, ref timeline, sw); di++; }
        Passes++;
        var list = _tids;
        for (int t = 0; t < list.Count; t++) {
          uint tid = list[t];
          IntPtr ht;
          if (!handles.TryGetValue(tid, out ht)) { ht = OpenThread(0x004A, false, tid); if (ht == IntPtr.Zero) continue; handles[tid] = ht; }
          int c = count.ContainsKey((int)tid) ? count[(int)tid] : 0;
          if (c >= 3) continue;
          bool hit = false; long rip = 0, rsp = 0; byte[] full = null; bool isDlg = false;
          if (SuspendThread(ht) == -1) { handles.Remove(tid); CloseHandle(ht); continue; }
          try {
            Marshal.WriteInt32(_ctx, 0x30, 0x00100001);
            if (GetThreadContext(ht, _ctx)) {
              rsp = Marshal.ReadInt64(_ctx, 0x98); rip = Marshal.ReadInt64(_ctx, 0xF8);
              if (InRange(rip)) hit = true;
              if (!hit && rsp > 0x10000 && (rsp & 7) == 0) {
                if (ReadProcessMemory(hp, new IntPtr(rsp), top, (IntPtr)top.Length, out got) && got.ToInt64() >= 8) {
                  int n = (int)got.ToInt64();
                  for (int i = 0; i + 8 <= n; i += 8) { long v = BitConverter.ToInt64(top, i); if (v > 0x10000 && (v & 3) == 0 && v >= _modBase && v < _modEnd && InRange(v)) { hit = true; break; } }
                }
              }
              if (hit) {
                isDlg = (rip >= _win32uBase && rip < _win32uEnd);
                int want = isDlg ? 6144 : stackBytes;
                byte[] buf = new byte[want]; int have = 0;
                while (have < want) {
                  int step = Math.Min(4096, want - have);
                  if (!ReadProcessMemory(hp, new IntPtr(rsp + have), buf, (IntPtr)step, out got) || got.ToInt64() <= 0) break;
                  have += (int)got.ToInt64();
                  if (got.ToInt64() < step) break;
                }
                if (have > 0) { full = new byte[have]; Buffer.BlockCopy(buf, 0, full, 0, have); }
              }
            }
          } finally { ResumeThread(ht); }
          if (hit && full != null && Hits.Count < maxHits) {
            if (isDlg && c >= 1) continue;
            count[(int)tid] = c + 1; Hits.Add(new Hit { Tid = (int)tid, Pass = Passes, Ms = sw.ElapsedMilliseconds, Rip = rip, Rsp = rsp, Stack = full });
          }
        }
      }
      Timeline = timeline;
      CloseHandle(hp);
      foreach (var kv in handles) CloseHandle(kv.Value);
    } catch (Exception ex) { Error = ex.ToString(); }
  }
}
}
'@
Add-Type -TypeDefinition $src -Language CSharp
$proc = Get-Process -Id $TargetPid
$mi = $proc.Modules | Where-Object { $_.ModuleName -ieq 'windows.storage.dll' } | Select-Object -First 1
$base = [int64]$mi.BaseAddress.ToInt64(); $size = [int64]$mi.ModuleMemorySize
$mw = $proc.Modules | Where-Object { $_.ModuleName -ieq 'win32u.dll' } | Select-Object -First 1
$script:mods = @($proc.Modules | ForEach-Object { [pscustomobject]@{ Base = [int64]$_.BaseAddress.ToInt64(); Size = [int64]$_.ModuleMemorySize; Name = $_.ModuleName; File = $_.FileName } } | Sort-Object Base)
$script:bases = [long[]]($script:mods | ForEach-Object { $_.Base })
$rvaList = @(0x01575A0,0x0180114,0x01802A8,0x0180EAC,0x0187F10,0x01898C4,0x01938A0,0x02256AC,0x0225978,0x0225B24,0x0225F24,0x02C937C,0x02C9514,0x02ECF40,0x02F0EC0,0x02F0F40,0x02F9170,0x02FE780,0x02FE81C,0x0303734,0x0304184,0x034FE04,0x05C18D0,0x05C2030,0x05C2060,0x05C2118,0x05C3760,0x05C3C70,0x05C3DB0,0x05C3EAC,0x05C4070,0x05C42D0,0x05C4358,0x05C43E4,0x05C4604)
$t0 = Get-Date
New-Item -ItemType Directory -Path $BurstRoot -Force | Out-Null
[SW.Watcher]::Run($TargetPid, $base, $size, [long[]]$rvaList, [int64]$mw.BaseAddress.ToInt64(), [int64]$mw.ModuleMemorySize, $TotalMs, [int[]]$CreateAtMs, [int[]]$DeleteAtMs, $BurstRoot, $N, $MaxHits, $StackBytes, $TopBytes)
Write-Output ("watcher: start {0:HH:mm:ss.fff} passes={1} (~{2:N2} ms/pass) threads={3} hits={4}" -f $t0, [SW.Watcher]::Passes, ($TotalMs / [Math]::Max(1,[SW.Watcher]::Passes)), [SW.Watcher]::ThreadsSeen, [SW.Watcher]::Hits.Count)
Write-Output ("timeline: {0}" -f [SW.Watcher]::Timeline)
Write-Output ("error=[{0}]" -f [SW.Watcher]::Error)
Remove-Item -LiteralPath $BurstRoot -Recurse -Force -ErrorAction SilentlyContinue

Add-Type -Namespace SX -Name N -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr GetCurrentProcess();
[DllImport("kernel32.dll")] public static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);
[DllImport("kernel32.dll")] public static extern bool ReadProcessMemory(IntPtr h, IntPtr addr, byte[] buf, IntPtr size, out IntPtr read);
[DllImport("kernel32.dll")] public static extern IntPtr OpenThread(uint access, bool inherit, uint tid);
[DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
[DllImport("ntdll.dll", EntryPoint="NtQueryInformationThread")] public static extern int NtQI_Start(IntPtr h, int cls, ref IntPtr info, int len, out int ret);
[DllImport("dbghelp.dll", SetLastError=true)] public static extern uint SymSetOptions(uint o);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymInitializeW(IntPtr h, string path, bool invade);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern ulong SymLoadModuleExW(IntPtr h, IntPtr hFile, string image, string module, ulong baseOfImage, uint size, IntPtr data, uint flags);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymFromAddrW(IntPtr h, ulong addr, out ulong disp, ref SYMBOL_INFO info);
[DllImport("dbghelp.dll", SetLastError=true)] public static extern bool SymCleanup(IntPtr h);
[StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] public struct SYMBOL_INFO { public uint SizeOfStruct; public uint TypeIndex; public ulong Reserved1; public ulong Reserved2; public uint Index; public uint Size; public ulong ModBase; public uint Flags; public ulong Value; public ulong Address; public uint Register; public uint Scope; public uint Tag; public uint NameLen; public uint MaxNameLen; [MarshalAs(UnmanagedType.ByValTStr, SizeConst=1024)] public string Name; }
'@
$h = [SX.N]::GetCurrentProcess()
[void][SX.N]::SymSetOptions(0x2 -bor 0x4 -bor 0x200 -bor 0x400000)
[void][SX.N]::SymInitializeW($h, $Store, $false)
$script:hp = [SX.N]::OpenProcess(0x0410, $false, [uint32]$TargetPid)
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
    if(-not $script:symMods.ContainsKey($m.Name)){ [void][SX.N]::SymLoadModuleExW($h, [IntPtr]::Zero, $m.File, $null, [uint64]$m.Base, [uint32]$m.Size, [IntPtr]::Zero, 0); $script:symMods[$m.Name] = $true }
    $si = New-Object 'SX.N+SYMBOL_INFO'; $si.SizeOfStruct = 88; $si.MaxNameLen = 1024; $disp = [uint64]0
    $r = $null
    if([SX.N]::SymFromAddrW($h, [uint64]($m.Base + $rva), [ref]$disp, [ref]$si)){ $r = '{0}!{1}+0x{2:X}' -f $m.Name, $si.Name, $disp }
    $script:symCache[$key] = $r
    return $r
}
function Test-IsRet([int64]$addr){
    $b = New-Object byte[] 8; $r = [IntPtr]::Zero
    if(-not [SX.N]::ReadProcessMemory($script:hp, [IntPtr]::new($addr - 8), $b, [IntPtr]8, [ref]$r)){ return $false }
    if($b[3] -eq 0xE8){ return $true }
    foreach($k in @(1,2,3,4,5,6)){ if($b[$k] -eq 0xFF -and ((($b[$k+1] -shr 3) -band 7) -eq 2)){ return $true } }
    return $false
}
function Get-Start([int]$tid){
    $ht = [SX.N]::OpenThread(0x40, $false, [uint32]$tid)
    if($ht -eq [IntPtr]::Zero){ return 'gone' }
    $sa = [IntPtr]::Zero; $ret = 0
    [void][SX.N]::NtQI_Start($ht, 9, [ref]$sa, 8, [ref]$ret)
    [void][SX.N]::CloseHandle($ht)
    $m = Find-Mod $sa.ToInt64()
    if(-not $m){ return '0x{0:X}' -f $sa.ToInt64() }
    $r = Resolve-Addr $m ($sa.ToInt64() - $m.Base)
    if($r){ return $r }
    return '{0}+0x{1:X}' -f $m.Name, ($sa.ToInt64() - $m.Base)
}
# which phase does a hit belong to
$marks = @()
foreach($x in $CreateAtMs){ $marks += [pscustomobject]@{ Ms = $x; Name = "create+$x" } }
foreach($x in $DeleteAtMs){ $marks += [pscustomobject]@{ Ms = $x; Name = "delete+$x" } }
$marks = @($marks | Sort-Object Ms)
foreach($hit in [SW.Watcher]::Hits){
    $rm = Find-Mod $hit.Rip
    $rs = if($rm){ Resolve-Addr $rm ($hit.Rip - $rm.Base) } else { $null }
    $phase = 'pre'; $rel = $hit.Ms
    foreach($mk in $marks){ if($hit.Ms -ge $mk.Ms){ $phase = $mk.Name; $rel = $hit.Ms - $mk.Ms } }
    Write-Output ("=== hit tid={0} pass={1} t=+{2} ms ({3} +{4} ms) rip={5} stack={6} bytes | start: {7} ===" -f $hit.Tid, $hit.Pass, $hit.Ms, $phase, $rel, $rs, $hit.Stack.Length, (Get-Start $hit.Tid))
    $st = $hit.Stack; $n = 0; $last = ''
    for($i = 0; $i -le $st.Length - 8; $i += 8){
        $v = [BitConverter]::ToInt64($st, $i)
        if($v -le 0x10000 -or ($v -band 3) -ne 0){ continue }
        $m = Find-Mod $v
        if(-not $m){ continue }
        if(-not (Test-IsRet $v)){ continue }
        $s = Resolve-Addr $m ($v - $m.Base)
        if(-not $s){ $s = '{0}+0x{1:X}' -f $m.Name, ($v - $m.Base) }
        if($s -eq $last){ continue }
        $last = $s
        Write-Output ("     {0}" -f $s)
        $n++; if($n -ge $MaxChain){ break }
    }
    $txt = [Text.Encoding]::Unicode.GetString($st)
    $seenS = [ordered]@{}
    foreach($mm in [regex]::Matches($txt, '[A-Za-z]:\\[^\x00-\x1F"<>\|]{3,220}|\\\\[^\x00-\x1F"<>\|]{4,200}|::\{[0-9A-Fa-f-]{36}\}|shell:[^\x00-\x1F]{2,120}')){
        $val = $mm.Value.TrimEnd([char]0)
        if($val.Length -lt 6 -or $seenS.Contains($val)){ continue }
        $seenS[$val] = $true
    }
    $k = 0
    foreach($val in $seenS.Keys){ Write-Output ("     str: {0}" -f $val); $k++; if($k -ge 40){ break } }
}
[void][SX.N]::SymCleanup($h)
[void][SX.N]::CloseHandle($script:hp)

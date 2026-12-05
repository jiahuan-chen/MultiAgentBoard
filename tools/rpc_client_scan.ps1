# rpc_client_scan.ps1 -- scan EVERY accessible process for threads that are blocked inside an RPC CLIENT call
# (rpcrt4!NdrClientCall* on the stack). The process asking Explorer to "open" something is among them while
# the Explorer-side error dialog is open. Output: pid, process, thread creation time, and the caller's chain
# (module+offset, newest first). Read-only: each thread is suspended for the microseconds needed to copy
# the top of its stack.
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([int]$TopBytes = 16384, [int]$MaxChain = 70, [string]$Store = 'D:\downloads', [int[]]$OnlyPid = @(), [switch]$Raw)
$src = @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
namespace RC {
public class Mod { public string Name; public long Base; public long Size; }
public class Hit { public int Pid; public string Proc; public int Tid; public long Created; public long Rip; public string Chain; public int NoAccess; }
public static class Scanner {
  [StructLayout(LayoutKind.Sequential)] public struct TE { public uint Size, Usage, Tid, OwnerPid; public int BasePri, DeltaPri; public uint Flags; }
  [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] public struct PE32 { public uint Size, Usage, ProcessId; public IntPtr DefaultHeapId; public uint ModuleId, Threads, ParentProcessId; public int PriClassBase; public uint Flags; [MarshalAs(UnmanagedType.ByValTStr, SizeConst=260)] public string ExeFile; }
  [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] public struct ME32 { public uint Size, ModuleId, ProcessId, GlblcntUsage, ProccntUsage; public IntPtr modBaseAddr; public uint modBaseSize; public IntPtr hModule; [MarshalAs(UnmanagedType.ByValTStr, SizeConst=256)] public string szModule; [MarshalAs(UnmanagedType.ByValTStr, SizeConst=260)] public string szExePath; }
  [DllImport("kernel32.dll", SetLastError=true)] static extern IntPtr OpenThread(uint a, bool i, uint tid);
  [DllImport("kernel32.dll", SetLastError=true)] static extern IntPtr OpenProcess(uint a, bool i, uint pid);
  [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
  [DllImport("kernel32.dll")] static extern int SuspendThread(IntPtr h);
  [DllImport("kernel32.dll")] static extern int ResumeThread(IntPtr h);
  [DllImport("kernel32.dll")] static extern bool GetThreadContext(IntPtr h, IntPtr ctx);
  [DllImport("kernel32.dll")] static extern bool GetThreadTimes(IntPtr h, out long c, out long e, out long k, out long u);
  [DllImport("kernel32.dll")] static extern bool ReadProcessMemory(IntPtr h, IntPtr addr, byte[] buf, IntPtr size, out IntPtr read);
  [DllImport("kernel32.dll")] static extern IntPtr CreateToolhelp32Snapshot(uint flags, uint pid);
  [DllImport("kernel32.dll")] static extern bool Thread32First(IntPtr h, ref TE e);
  [DllImport("kernel32.dll")] static extern bool Thread32Next(IntPtr h, ref TE e);
  [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern bool Process32FirstW(IntPtr h, ref PE32 e);
  [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern bool Process32NextW(IntPtr h, ref PE32 e);
  [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern bool Module32FirstW(IntPtr h, ref ME32 e);
  [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern bool Module32NextW(IntPtr h, ref ME32 e);
  public static List<Hit> Hits = new List<Hit>();
  public static List<string> NoAccess = new List<string>();
  public static int ProcsScanned = 0, ThreadCount = 0, WithRpc = 0;
  public static string Error = null;
  static Mod Find(List<Mod> mods, long a) {
    int lo = 0, hi = mods.Count - 1, best = -1;
    while (lo <= hi) { int mid = (lo + hi) >> 1; if (mods[mid].Base <= a) { best = mid; lo = mid + 1; } else hi = mid - 1; }
    if (best < 0) return null; var m = mods[best]; if (a < m.Base + m.Size) return m; return null;
  }
  static int RvaOff(byte[] b, int secOff, int n, uint rva) {
    for (int i = 0; i < n; i++) { int s = secOff + i * 40; uint vs = BitConverter.ToUInt32(b, s + 8), va = BitConverter.ToUInt32(b, s + 12), rs = BitConverter.ToUInt32(b, s + 16), ro = BitConverter.ToUInt32(b, s + 20);
      if (rva >= va && rva < va + Math.Max(vs, rs)) return (int)(rva - va + ro); }
    return -1;
  }
  // ranges (rva start/end) of rpcrt4 functions whose exported name starts with a client-call prefix
  public static List<long[]> ClientRanges(string path) {
    var res = new List<long[]>();
    byte[] b = File.ReadAllBytes(path);
    int lf = BitConverter.ToInt32(b, 0x3C); int nsec = BitConverter.ToUInt16(b, lf + 6); int optSize = BitConverter.ToUInt16(b, lf + 20); int opt = lf + 24;
    int dd = (BitConverter.ToUInt16(b, opt) == 0x20b) ? opt + 112 : opt + 96; uint erva = BitConverter.ToUInt32(b, dd), esz = BitConverter.ToUInt32(b, dd + 4);
    int so = opt + optSize; int e = RvaOff(b, so, nsec, erva); if (e < 0) return res;
    uint nFun = BitConverter.ToUInt32(b, e + 20), nNam = BitConverter.ToUInt32(b, e + 24), aFun = BitConverter.ToUInt32(b, e + 28), aNam = BitConverter.ToUInt32(b, e + 32), aOrd = BitConverter.ToUInt32(b, e + 36);
    int oFun = RvaOff(b, so, nsec, aFun), oNam = RvaOff(b, so, nsec, aNam), oOrd = RvaOff(b, so, nsec, aOrd);
    var all = new SortedSet<uint>(); var wanted = new List<uint>();
    for (int i = 0; i < nFun; i++) all.Add(BitConverter.ToUInt32(b, oFun + i * 4));
    string[] pref = new string[] { "NdrClientCall", "Ndr64AsyncClientCall", "NdrAsyncClientCall", "Ndr64DcomAsyncClientCall", "NdrExtStubClientCall" };
    for (int i = 0; i < nNam; i++) {
      int nr = RvaOff(b, so, nsec, BitConverter.ToUInt32(b, oNam + i * 4)); if (nr < 0) continue;
      int len = 0; while (b[nr + len] != 0) len++;
      string name = Encoding.ASCII.GetString(b, nr, len);
      bool ok = false; foreach (string p in pref) if (name.StartsWith(p)) ok = true;
      if (ok) { ushort ord = BitConverter.ToUInt16(b, oOrd + i * 2); wanted.Add(BitConverter.ToUInt32(b, oFun + ord * 4)); }
    }
    foreach (uint w in wanted) { uint next = uint.MaxValue; foreach (uint a in all) if (a > w && a < next) next = a; if (next == uint.MaxValue) next = w + 0x2000; res.Add(new long[] { w, next }); }
    // merge overlapping
    var sorted = new List<long[]>(res); sorted.Sort((x, y) => x[0].CompareTo(y[0])); var merged = new List<long[]>();
    foreach (var r in sorted) { if (merged.Count > 0 && r[0] <= merged[merged.Count - 1][1]) { if (r[1] > merged[merged.Count - 1][1]) merged[merged.Count - 1][1] = r[1]; } else merged.Add(new long[] { r[0], r[1] }); }
    return merged;
  }
  public static void Run(string rpcrt4Path, int topBytes, int maxChain, int[] onlyPid) {
    try {
      var rr = ClientRanges(rpcrt4Path);
      if (rr.Count == 0) { Error = "no rpcrt4 client-call exports found"; return; }
      var tids = new Dictionary<int, List<uint>>();
      IntPtr ts = CreateToolhelp32Snapshot(4, 0);
      TE te = new TE(); te.Size = (uint)Marshal.SizeOf(typeof(TE));
      if (ts != new IntPtr(-1)) { if (Thread32First(ts, ref te)) { do { List<uint> l; if (!tids.TryGetValue((int)te.OwnerPid, out l)) { l = new List<uint>(); tids[(int)te.OwnerPid] = l; } l.Add(te.Tid); } while (Thread32Next(ts, ref te)); } CloseHandle(ts); }
      int self = Process.GetCurrentProcess().Id;
      IntPtr ps = CreateToolhelp32Snapshot(2, 0);
      if (ps == new IntPtr(-1)) { Error = "process snapshot failed"; return; }
      PE32 pe = new PE32(); pe.Size = (uint)Marshal.SizeOf(typeof(PE32));
      IntPtr cm = Marshal.AllocHGlobal(1264 + 16); IntPtr ctx = new IntPtr((cm.ToInt64() + 15) & ~15L);
      byte[] top = new byte[topBytes]; byte[] page = new byte[4096]; byte[] pre = new byte[8]; IntPtr got;
      long c, x, k, u;
      if (Process32FirstW(ps, ref pe)) {
        do {
          int pid = (int)pe.ProcessId; if (pid == self || pid <= 4) continue;
          if (onlyPid.Length > 0 && Array.IndexOf(onlyPid, pid) < 0) continue;
          IntPtr hp = OpenProcess(0x0410, false, (uint)pid);
          if (hp == IntPtr.Zero) { NoAccess.Add(pid.ToString() + ":" + pe.ExeFile); continue; }
          var mods = new List<Mod>(); Mod rpc = null;
          IntPtr ms = IntPtr.Zero;
          for (int a = 0; a < 3; a++) { ms = CreateToolhelp32Snapshot(0x18, (uint)pid); if (ms != new IntPtr(-1) || Marshal.GetLastWin32Error() != 24) break; System.Threading.Thread.Sleep(10); }
          if (ms != new IntPtr(-1)) {
            ME32 me = new ME32(); me.Size = (uint)Marshal.SizeOf(typeof(ME32));
            if (Module32FirstW(ms, ref me)) { do { var m = new Mod { Name = me.szModule.ToLowerInvariant(), Base = me.modBaseAddr.ToInt64(), Size = me.modBaseSize }; mods.Add(m); if (m.Name == "rpcrt4.dll") rpc = m; } while (Module32NextW(ms, ref me)); }
            CloseHandle(ms);
          }
          List<uint> tl; if (rpc == null || !tids.TryGetValue(pid, out tl)) { CloseHandle(hp); continue; }
          ProcsScanned++; WithRpc++;
          mods.Sort((a, b) => a.Base.CompareTo(b.Base));
          var rs = new long[rr.Count]; var re = new long[rr.Count];
          for (int i = 0; i < rr.Count; i++) { rs[i] = rpc.Base + rr[i][0]; re[i] = rpc.Base + rr[i][1]; }
          for (int t = 0; t < tl.Count; t++) {
            IntPtr ht = OpenThread(0x004A, false, tl[t]); if (ht == IntPtr.Zero) continue;
            ThreadCount++;
            bool hit = false; long created = 0, rsp = 0, rip = 0; int have = 0;
            if (SuspendThread(ht) != -1) {
              try {
                if (GetThreadTimes(ht, out c, out x, out k, out u)) created = c;
                Marshal.WriteInt32(ctx, 0x30, 0x00100001);
                if (GetThreadContext(ht, ctx)) {
                  rsp = Marshal.ReadInt64(ctx, 0x98); rip = Marshal.ReadInt64(ctx, 0xF8);
                  if (rsp > 0x10000 && (rsp & 7) == 0) {
                    for (int off = 0; off < topBytes; off += 4096) {
                      if (!ReadProcessMemory(hp, new IntPtr(rsp + off), page, (IntPtr)4096, out got) || got.ToInt64() <= 0) break;
                      int g = (int)got.ToInt64(); Buffer.BlockCopy(page, 0, top, off, g); have = off + g; if (g < 4096) break;
                    }
                    for (int i = 0; i + 8 <= have; i += 8) { long v = BitConverter.ToInt64(top, i); for (int q = 0; q < rs.Length; q++) if (v >= rs[q] && v < re[q]) { hit = true; break; } if (hit) break; }
                  }
                }
              } finally { ResumeThread(ht); }
            }
            CloseHandle(ht);
            if (!hit) continue;
            var parts = new List<string>(); string last = "";
            for (int i = 0; i + 8 <= have && parts.Count < maxChain; i += 8) {
              long v = BitConverter.ToInt64(top, i); if (v <= 0x10000 || (v & 3) != 0) continue;
              Mod m = Find(mods, v); if (m == null) continue;
              if (!ReadProcessMemory(hp, new IntPtr(v - 8), pre, (IntPtr)8, out got)) continue;
              bool isRet = pre[3] == 0xE8; if (!isRet) for (int q = 1; q <= 6; q++) if (pre[q] == 0xFF && ((pre[q + 1] >> 3) & 7) == 2) { isRet = true; break; }
              if (!isRet) continue;
              string s = m.Name + "+0x" + (v - m.Base).ToString("X"); if (s == last) continue; last = s; parts.Add(s);
            }
            if (parts.Count > 0) Hits.Add(new Hit { Pid = pid, Proc = pe.ExeFile, Tid = (int)tl[t], Created = created, Rip = rip, Chain = string.Join(" <- ", parts.ToArray()) });
          }
          CloseHandle(hp);
        } while (Process32NextW(ps, ref pe));
      }
      CloseHandle(ps); Marshal.FreeHGlobal(cm);
    } catch (Exception ex) { Error = ex.ToString(); }
  }
}
}
'@
Add-Type -TypeDefinition $src -Language CSharp
$t0 = Get-Date
[RC.Scanner]::Run('C:\Windows\System32\rpcrt4.dll', $TopBytes, $MaxChain, [int[]]$OnlyPid)
Write-Output ("scan {0:HH:mm:ss.fff} took {1:N1} s | processes with rpcrt4 scanned={2} threads={3} rpc-client threads={4} no-access={5} error=[{6}]" -f $t0, ((Get-Date) - $t0).TotalSeconds, [RC.Scanner]::ProcsScanned, [RC.Scanner]::ThreadCount, [RC.Scanner]::Hits.Count, [RC.Scanner]::NoAccess.Count, [RC.Scanner]::Error)
if($Raw){ foreach($n in [RC.Scanner]::NoAccess){ Write-Output ("  no-access: {0}" -f $n) } }
# resolve tokens to symbols (PDBs in the store when present, exports otherwise)
Add-Type -Namespace RX -Name N -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr GetCurrentProcess();
[DllImport("dbghelp.dll", SetLastError=true)] public static extern uint SymSetOptions(uint o);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymInitializeW(IntPtr h, string path, bool invade);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern ulong SymLoadModuleExW(IntPtr h, IntPtr hFile, string image, string module, ulong baseOfImage, uint size, IntPtr data, uint flags);
[DllImport("dbghelp.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SymFromAddrW(IntPtr h, ulong addr, out ulong disp, ref SYMBOL_INFO info);
[DllImport("dbghelp.dll", SetLastError=true)] public static extern bool SymCleanup(IntPtr h);
[StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] public struct SYMBOL_INFO { public uint SizeOfStruct; public uint TypeIndex; public ulong Reserved1; public ulong Reserved2; public uint Index; public uint Size; public ulong ModBase; public uint Flags; public ulong Value; public ulong Address; public uint Register; public uint Scope; public uint Tag; public uint NameLen; public uint MaxNameLen; [MarshalAs(UnmanagedType.ByValTStr, SizeConst=1024)] public string Name; }
'@
$h = [RX.N]::GetCurrentProcess()
[void][RX.N]::SymSetOptions(0x2 -bor 0x4 -bor 0x200 -bor 0x400000)
[void][RX.N]::SymInitializeW($h, $Store, $false)
$script:modCache = @{}; $script:symCache = @{}
$script:psCache = @{}
function Get-ModInfo([int]$pid2, [string]$name){
    $key = "$pid2|$name"
    if($script:modCache.ContainsKey($key)){ return $script:modCache[$key] }
    $r = $null
    try {
        if(-not $script:psCache.ContainsKey($pid2)){ $script:psCache[$pid2] = (Get-Process -Id $pid2 -ErrorAction Stop).Modules }
        $mods = $script:psCache[$pid2]
        foreach($m in $mods){ if($m.ModuleName -ieq $name){ $r = [pscustomobject]@{ Base = [int64]$m.BaseAddress.ToInt64(); Size = [int64]$m.ModuleMemorySize; Name = $m.ModuleName; File = $m.FileName }; break } }
    } catch { $r = $null }
    $script:modCache[$key] = $r
    return $r
}
function Resolve-Tok([int]$pid2, [string]$tok){
    if($tok -match '^(.+)\+0x([0-9A-Fa-f]+)$'){
        $name = $Matches[1]; $off = [Convert]::ToInt64($Matches[2], 16)
        $m = Get-ModInfo $pid2 $name
        if(-not $m){ return $tok }
        $key = $tok
        if($script:symCache.ContainsKey($key)){ return $script:symCache[$key] }
        $mk = "$pid2|$name"
        if(-not $script:symMods){ $script:symMods = @{} }
        if(-not $script:symMods.ContainsKey($mk)){ [void][RX.N]::SymLoadModuleExW($h, [IntPtr]::Zero, $m.File, $null, [uint64]$m.Base, [uint32]$m.Size, [IntPtr]::Zero, 0); $script:symMods[$mk] = $true }
        $si = New-Object 'RX.N+SYMBOL_INFO'; $si.SizeOfStruct = 88; $si.MaxNameLen = 1024; $disp = [uint64]0
        $res = $tok
        if([RX.N]::SymFromAddrW($h, [uint64]($m.Base + $off), [ref]$disp, [ref]$si)){ $res = '{0}!{1}+0x{2:X}' -f $name, $si.Name, $disp }
        $script:symCache[$key] = $res
        return $res
    }
    return $tok
}
$interesting = 'windows\.storage|twinui|shell32|shcore|ExplorerFrame|StartMenuExperienceHost|SearchHost|ShellExperienceHost|AppResolver|RuntimeBroker|wpf|wpss|qing|Yun|OneDrive|FileSync|explorer\.exe|SHCore|windows\.storage\.search'
foreach($hit in [RC.Scanner]::Hits){
    $isInt = ($hit.Chain -match $interesting)
    $ct = if($hit.Created -gt 0){ [datetime]::FromFileTime($hit.Created).ToString('MM-dd HH:mm:ss.fff') } else { '?' }
    $head = "pid={0,-6} {1,-30} tid={2,-6} thread-created={3}" -f $hit.Pid, $hit.Proc, $hit.Tid, $ct
    if($isInt){
        $toks = @($hit.Chain -split ' <- ' | Select-Object -First 46)
        $res = @($toks | ForEach-Object { Resolve-Tok $hit.Pid $_ })
        Write-Output ("=== {0}" -f $head)
        Write-Output ("     {0}" -f ($res -join ' <- '))
    } else {
        $top3 = @($hit.Chain -split ' <- ' | Select-Object -First 5 | ForEach-Object { ($_ -split '\+')[0] } | Select-Object -Unique)
        Write-Output ("  (other) {0} modules: {1}" -f $head, ($top3 -join ', '))
    }
}
[void][RX.N]::SymCleanup($h)

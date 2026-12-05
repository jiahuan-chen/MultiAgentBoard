# log_unknown_open.ps1 -- catch-all handler for files that have no file association.
# Registered under HKCU\Software\Classes\Unknown\shell\open\command.
# Instead of the "Explorer.EXE has no association" dialog, this script records
# WHAT was opened and WHO asked for it, so the real trigger can be identified.
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([Parameter(Mandatory=$false)][string]$Target = '')

$dir = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $dir 'logs'
if(-not (Test-Path -LiteralPath $logDir)){ New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
$log = Join-Path $logDir 'unknown_open.log'

$ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff'
$pinfo = ''
try {
    $me = Get-CimInstance Win32_Process -Filter "ProcessId=$PID" -ErrorAction Stop
    $parent = $me.ParentProcessId
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$parent" -ErrorAction SilentlyContinue
    if($p){
        $cl = [string]$p.CommandLine
        if($cl.Length -gt 300){ $cl = $cl.Substring(0,300) + '...' }
        $pinfo = "caller=$($p.Name) pid=$parent cmd=$cl"
        $gp = Get-CimInstance Win32_Process -Filter "ProcessId=$($p.ParentProcessId)" -ErrorAction SilentlyContinue
        if($gp){ $pinfo += " | grandparent=$($gp.Name) pid=$($gp.ProcessId)" }
    } else {
        $pinfo = "caller pid=$parent (already exited)"
    }
} catch {
    $pinfo = "caller lookup failed: $($_.Exception.Message)"
}

$extra = ''
if($Target -and (Test-Path -LiteralPath $Target)){
    $fi = Get-Item -LiteralPath $Target -Force
    $extra = " | size=$($fi.Length) mtime=$($fi.LastWriteTime.ToString('HH:mm:ss')) ext=[$($fi.Extension)]"
}

Add-Content -LiteralPath $log -Value "[$ts] target=[$Target] $pinfo$extra" -Encoding UTF8

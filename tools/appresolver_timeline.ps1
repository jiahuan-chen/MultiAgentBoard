# appresolver_timeline.ps1 -- list AppResolver scans (Shell-Core 28017) with the logging process id.
# Purpose: show WHICH process performs the scans and whether they only occur around CDP browser launches.
# Read-only. ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([datetime]$From = (Get-Date).AddHours(-2), [datetime]$To = (Get-Date))
$ev = Get-WinEvent -FilterHashtable @{LogName='Microsoft-Windows-Shell-Core/Operational'; Id=28017; StartTime=$From; EndTime=$To} -ErrorAction SilentlyContinue | Sort-Object TimeCreated
Write-Output ("scans between {0:HH:mm:ss} and {1:HH:mm:ss}: {2}" -f $From, $To, @($ev).Count)
$procNames = @{}
foreach($e in $ev){
    $p = $e.ProcessId
    if(-not $procNames.ContainsKey($p)){
        $n = (Get-Process -Id $p -ErrorAction SilentlyContinue).ProcessName
        if(-not $n){ $n = 'exited' }
        $procNames[$p] = $n
    }
    Write-Output ("  {0:HH:mm:ss.fff}  pid={1,-6} {2,-10} tid={3}" -f $e.TimeCreated, $p, $procNames[$p], $e.ThreadId)
}

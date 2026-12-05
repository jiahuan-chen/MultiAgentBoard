# probe_ext_assoc.ps1 -- bind ONE throw-away extension (.pb by default) to the logger, so that every
# "open" of such a file is RECORDED (target + caller) instead of showing the no-association dialog.
# Unlike the Unknown catch-all this is a real per-extension ProgId, so the stock restrictions do not apply.
#   -Action Install / Remove / Status
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param(
    [ValidateSet('Install','Remove','Status')][string]$Action = 'Status',
    [string]$Ext = '.pb',
    [string]$ProgId = 'DoubaoProbe.File'
)
$extKey = "HKCU:\Software\Classes\$Ext"
$progKey = "HKCU:\Software\Classes\$ProgId"
$cmdKey = Join-Path $progKey 'shell\open\command'
$logger = Join-Path $PSScriptRoot 'log_unknown_open.ps1'
$ps51 = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
Add-Type -Namespace PE -Name N -MemberDefinition '[DllImport("shell32.dll")] public static extern void SHChangeNotify(uint id, uint flags, IntPtr a, IntPtr b);'
switch($Action){
    'Install' {
        foreach($k in @($progKey, (Join-Path $progKey 'shell'), (Join-Path $progKey 'shell\open'), $cmdKey)){
            if(-not (Test-Path -LiteralPath $k)){ New-Item -Path $k -Force | Out-Null }
        }
        Set-ItemProperty -Path $progKey -Name '(default)' -Value 'Probe file (logger)'
        Set-ItemProperty -Path $cmdKey -Name '(default)' -Value ('"' + $ps51 + '" -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $logger + '" "%1"')
        if(-not (Test-Path -LiteralPath $extKey)){ New-Item -Path $extKey -Force | Out-Null }
        Set-ItemProperty -Path $extKey -Name '(default)' -Value $ProgId
        [void][PE.N]::SHChangeNotify(0x08000000, 0, [IntPtr]::Zero, [IntPtr]::Zero)
        Write-Output ("installed: {0} -> {1}" -f $Ext, $ProgId)
    }
    'Remove' {
        foreach($k in @($extKey, $progKey)){ if(Test-Path -LiteralPath $k){ Remove-Item -LiteralPath $k -Recurse -Force; Write-Output ("removed {0}" -f $k) } }
        [void][PE.N]::SHChangeNotify(0x08000000, 0, [IntPtr]::Zero, [IntPtr]::Zero)
    }
    'Status' {
        foreach($k in @($extKey, $cmdKey)){
            if(Test-Path -LiteralPath $k){ $i = Get-Item -LiteralPath $k; Write-Output ("  {0} => [{1}]" -f $k, $i.GetValue('')) } else { Write-Output ("  {0} <missing>" -f $k) }
        }
    }
}

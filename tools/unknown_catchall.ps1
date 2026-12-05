# unknown_catchall.ps1 -- catch-all file association for "unknown / no extension" file types.
#
# Why: every time something asks Explorer to "open" a file whose extension has no
# association, Explorer shows "Explorer.EXE: this file has no app associated with it".
# Registering HKCU\Software\Classes\Unknown\shell\open\command gives every such file a
# handler, so the dialog can never appear again, no matter which new extension shows up.
#
#   -Action Install  -Mode Log     -> handler = log_unknown_open.ps1 (diagnostic: records target + caller)
#   -Action Install  -Mode Notepad -> handler = notepad.exe "%1" (steady state)
#   -Action Status                 -> show effective command via AssocQueryString (no dialog)
#   -Action Remove                 -> delete the HKCU Unknown key (back to stock behaviour)
#
# Scope: HKCU only, no admin needed, fully reversible.
# ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param(
    [ValidateSet('Install','Status','Remove')][string]$Action = 'Status',
    [ValidateSet('Log','Notepad')][string]$Mode = 'Notepad'
)

$ErrorActionPreference = 'Stop'
$key = 'HKCU:\Software\Classes\Unknown'
$cmdKey = Join-Path $key 'shell\open\command'
$logger = Join-Path $PSScriptRoot 'log_unknown_open.ps1'
$ps51 = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'

function Get-AssocCmd([string]$name) {
    if(-not ('A.Q' -as [type])){
        Add-Type -Namespace A -Name Q -MemberDefinition '[DllImport("Shlwapi.dll", CharSet=CharSet.Unicode)] public static extern uint AssocQueryString(uint flags, uint str, string pszAssoc, string pszExtra, System.Text.StringBuilder pszOut, ref uint pcchOut);'
    }
    $sb = New-Object System.Text.StringBuilder 2048
    $len = 2048
    $hr = [A.Q]::AssocQueryString(0, 1, $name, $null, $sb, [ref]$len)
    [pscustomobject]@{ Name=$name; Hr=('0x{0:X8}' -f $hr); Cmd=$sb.ToString() }
}

switch($Action){
    'Install' {
        if($Mode -eq 'Log'){
            if(-not (Test-Path -LiteralPath $logger)){ throw "logger script missing: $logger" }
            $cmd = '"' + $ps51 + '" -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $logger + '" "%1"'
            $label = 'Log (diagnostic)'
        } else {
            $cmd = 'C:\WINDOWS\System32\notepad.exe "%1"'
            $label = 'Notepad'
        }
        # NOTE: never `New-Item -Force` an existing registry key: it recreates the key
        # and wipes every subkey/value under it. Create only when missing.
        $verbKey = Join-Path $key 'shell\open'
        foreach($k in @($key, (Join-Path $key 'shell'), $verbKey, $cmdKey)){
            if(-not (Test-Path -LiteralPath $k)){ New-Item -Path $k -Force | Out-Null }
        }
        Set-ItemProperty -Path $cmdKey -Name '(default)' -Value $cmd
        Set-ItemProperty -Path $verbKey -Name 'FriendlyAppName' -Value $label
        # HKLM ships Unknown\shell\open with ProgrammaticAccessOnly + DelegateExecute, which
        # hides the verb from ShellExecute. Override value-by-value from HKCU.
        Set-ItemProperty -Path $verbKey -Name 'ProgrammaticAccessOnly' -Value 0 -Type DWord
        Set-ItemProperty -Path $cmdKey -Name 'DelegateExecute' -Value '' -Type String
        if(-not ('W.N' -as [type])){
            Add-Type -Namespace W -Name N -MemberDefinition '[DllImport("shell32.dll")] public static extern void SHChangeNotify(uint id, uint flags, IntPtr a, IntPtr b);'
        }
        [void][W.N]::SHChangeNotify(0x08000000, 0, [IntPtr]::Zero, [IntPtr]::Zero)   # SHCNE_ASSOCCHANGED
        Write-Output ("installed mode={0}" -f $Mode)
        foreach($n in @('Unknown','.zqx7diag')){
            $r = Get-AssocCmd $n
            Write-Output ("  verify {0,-10} hr={1} cmd=[{2}]" -f $r.Name, $r.Hr, $r.Cmd)
        }
    }
    'Status' {
        Write-Output ("key exists: {0}" -f (Test-Path $key))
        if(Test-Path $cmdKey){ Write-Output ("  command: {0}" -f (Get-ItemProperty $cmdKey).'(default)') }
        foreach($n in @('Unknown','.zqx7diag')){
            $r = Get-AssocCmd $n
            Write-Output ("  query  {0,-10} hr={1} cmd=[{2}]" -f $r.Name, $r.Hr, $r.Cmd)
        }
    }
    'Remove' {
        if(Test-Path $key){ Remove-Item -Path $key -Recurse -Force; Write-Output 'removed HKCU Unknown key' } else { Write-Output 'nothing to remove' }
    }
}

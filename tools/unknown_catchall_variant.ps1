# unknown_catchall_variant.ps1 -- switch HOW the HKCU Unknown override neutralises the stock DelegateExecute.
#   -Variant Empty   : HKCU DelegateExecute = ""        (programmatic attempts fail silently -- suppresses the dialog but hides the target)
#   -Variant Stock   : HKCU DelegateExecute value removed, HKLM's stock delegate {e44e9428-...} executes the command (target gets logged)
# Read-only on everything except HKCU\Software\Classes\Unknown\shell\open\command. ASCII only on purpose.
param([ValidateSet('Empty','Stock')][string]$Variant = 'Stock')
$cmdKey = 'HKCU:\Software\Classes\Unknown\shell\open\command'
function Describe($k){
    $names = $k.GetValueNames()
    $de = '<missing>'
    if($names -contains 'DelegateExecute'){ $de = [string]$k.GetValue('DelegateExecute') }
    return ("default=[" + $k.GetValue('') + "]  DelegateExecute=[" + $de + "]")
}
$k = Get-Item -LiteralPath $cmdKey
Write-Output ("before: " + (Describe $k))
if($Variant -eq 'Empty'){
    Set-ItemProperty -Path $cmdKey -Name 'DelegateExecute' -Value '' -Type String
} else {
    Remove-ItemProperty -Path $cmdKey -Name 'DelegateExecute' -ErrorAction SilentlyContinue
}
Add-Type -Namespace W -Name N2 -MemberDefinition '[DllImport("shell32.dll")] public static extern void SHChangeNotify(uint id, uint flags, IntPtr a, IntPtr b);'
[void][W.N2]::SHChangeNotify(0x08000000, 0, [IntPtr]::Zero, [IntPtr]::Zero)
$m = Get-Item 'Registry::HKEY_CLASSES_ROOT\Unknown\shell\open\command'
Write-Output ("after : " + (Describe $m))

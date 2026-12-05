# userassist_recent.ps1 -- decode HKCU Explorer\UserAssist (names are ROT13) and list recent entries.
# UserAssist records apps launched through the shell; names can reveal what Explorer really started.
# Read-only. ASCII only on purpose: Windows PowerShell 5.1 mis-reads BOM-less non-ASCII comments.
param([int]$Top = 30, [datetime]$Since = (Get-Date).AddHours(-3))
function Convert-Rot13([string]$s){
    -join ($s.ToCharArray() | ForEach-Object {
        $c=[int]$_
        if($c -ge 65 -and $c -le 90){ [char](($c-65+13)%26+65) }
        elseif($c -ge 97 -and $c -le 122){ [char](($c-97+13)%26+97) }
        else { $_ } })
}
$rows = New-Object System.Collections.ArrayList
$ua = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\UserAssist'
Get-ChildItem $ua -ErrorAction SilentlyContinue | ForEach-Object {
    $cp = Join-Path $_.PSPath 'Count'
    $item = Get-ItemProperty $cp -ErrorAction SilentlyContinue
    if($item){
        $item.PSObject.Properties | Where-Object { $_.Name -notmatch '^PS' } | ForEach-Object {
            $b = $_.Value
            if($b -is [byte[]] -and $b.Length -ge 72){
                $rc = [BitConverter]::ToInt32($b,4)
                $cands = @()
                foreach($off in 16,60){
                    $ft = [BitConverter]::ToInt64($b,$off)
                    if($ft -gt 130000000000000000 -and $ft -lt 140000000000000000){ $cands += [datetime]::FromFileTime($ft) }   # 2013..2044
                }
                $t = $null
                if($cands.Count){ $t = ($cands | Sort-Object -Descending)[0] }
                [void]$rows.Add([pscustomobject]@{ T=$t; RC=$rc; Len=$b.Length; Name=(Convert-Rot13 $_.Name); Guid=$_.Name.Length })
            }
        }
    }
}
Write-Output ("entries with a plausible timestamp since {0:MM-dd HH:mm}: {1}" -f $Since, @($rows | Where-Object { $_.T -and $_.T -ge $Since }).Count)
$rows | Where-Object { $_.T -and $_.T -ge $Since } | Sort-Object T -Descending | Select-Object -First $Top | ForEach-Object {
    Write-Output ("  {0:MM-dd HH:mm:ss}  runs={1,-3} len={2}  {3}" -f $_.T, $_.RC, $_.Len, $_.Name)
}
Write-Output "--- all entries mentioning Edge / cdp / profile / OpenWith (any time) ---"
$rows | Where-Object { $_.Name -match 'MSEdge|msedge|cdp|p9\d{3}|OpenWith|rundll|Unknown|\.exe' } | Sort-Object T -Descending | Select-Object -First 15 | ForEach-Object {
    $ts = if($_.T){ $_.T.ToString('MM-dd HH:mm:ss') } else { '------------' }
    Write-Output ("  {0}  runs={1,-3}  {2}" -f $ts, $_.RC, $_.Name)
}

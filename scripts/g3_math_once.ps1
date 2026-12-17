#Requires -Version 5.1
param([ValidatePattern('^[A-Za-z]:\\$')][string]$InputDrive, [switch]$ApprovedOneRun, [switch]$InspectProfiles)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Numerics

function Get-MathNumber([string]$Text) {
    if ($Text.Length -gt 128 -or $Text -cnotmatch '\A(?<sign>[+-]?)(?<whole>[0-9]+)(?:\.(?<fraction>[0-9]+))?(?:[Ee](?<power>[+-]?[0-9]{1,3}))?\z') {
        throw 'INVALID_NUMBER'
    }
    $digits = ($Matches['whole'] + $Matches['fraction']).TrimStart('0')
    if (!$digits) { return @{ N = [bigint]0; P = 0 } }
    $power = [int]$Matches['power'] - ([string]$Matches['fraction']).Length
    $short = $digits.TrimEnd('0')
    $power += $digits.Length - $short.Length
    if ([math]::Abs($power + $short.Length - 1) -gt 64) { throw 'INVALID_NUMBER' }
    return @{ N = [bigint]::Parse(($Matches.sign + $short), [Globalization.CultureInfo]::InvariantCulture); P = $power }
}

function Test-MathValue([string]$Expected, [string]$Actual, [int]$TolerancePower) {
    if ($Expected -ceq 'INVALID') { return $Actual -ceq 'INVALID' }
    try { $right = Get-MathNumber $Actual } catch { return $false }
    $left = Get-MathNumber $Expected
    if (!$TolerancePower) { return ($left.N -eq $right.N -and $left.P -eq $right.P) }
    $base = [math]::Min($TolerancePower, [math]::Min($left.P, $right.P))
    $difference = $left.N * [bigint]::Pow(10, $left.P - $base) - $right.N * [bigint]::Pow(10, $right.P - $base)
    return [bigint]::Abs($difference) -le [bigint]::Pow(10, $TolerancePower - $base)
}

function Read-MathRows([string]$Path, [int]$Width) {
    if ((Get-Item -LiteralPath $Path).Length -gt 128KB) { throw 'CSV_TOO_LARGE' }
    $rows = [Collections.Generic.Dictionary[string,string[]]]::new([StringComparer]::Ordinal)
    foreach ($line in Get-Content -LiteralPath $Path) {
        $cells = $line.Split(',')
        if ($cells.Count -ne $Width -or $cells[0] -cnotmatch '\A[A-Za-z0-9_.-]+\z' -or $rows.ContainsKey($cells[0])) {
            throw 'CSV_SCHEMA_OR_DUPLICATE_ID'
        }
        $rows.Add($cells[0], $cells)
    }
    return ,$rows
}

function Compare-MathTable([string]$ExpectedFile, [string]$ActualFile, [int]$Width) {
    $expected = Read-MathRows $ExpectedFile $Width
    $actual = Read-MathRows $ActualFile $Width
    $matched = @{ BUY = 0; SELL = 0; numeric = 0 }
    $counts = @{ BUY = 0; SELL = 0; numeric = 0 }
    $issues = [Collections.Generic.List[string]]::new()
    foreach ($id in $expected.Keys) {
        $group = if ($Width -eq 2) { 'numeric' } elseif ($id.StartsWith('sell_')) { 'SELL' } else { 'BUY' }
        $counts[$group]++
        if (!$actual.ContainsKey($id)) { $issues.Add("MISSING ${id}"); continue }
        $before = $issues.Count
        for ($i = 1; $i -lt $Width; $i++) {
            $power = if ($Width -eq 2) { 0 } elseif ($i -in 2,3,7) { -9 } else { -12 }
            if (!(Test-MathValue $expected[$id][$i] $actual[$id][$i] $power)) {
                $issues.Add("${id}: column $i expected=$($expected[$id][$i]) observed=$($actual[$id][$i])")
            }
        }
        if ($issues.Count -eq $before) { $matched[$group]++ }
        if ($id -ceq 'real_16') {
            $state = if ($issues.Count -eq $before) { 'MATCH' } else { 'MISMATCH' }
            Write-Host ("real_16 {0}: SL={1}/{2} TP={3}/{4} risk={5}/{6} (observed/expected)" -f
                $state, $actual[$id][4], $expected[$id][4], $actual[$id][5], $expected[$id][5], $actual[$id][7], $expected[$id][7])
        }
    }
    foreach ($id in $actual.Keys) { if (!$expected.ContainsKey($id)) { $issues.Add("UNEXPECTED ${id}") } }
    if ($Width -eq 2) {
        if ($counts.numeric -ne 30) { throw 'WRONG_PINNED_NUMERIC_COUNT' }
        Write-Host "Numeric: $($matched.numeric)/30"
    } else {
        if ($counts.BUY -ne 58 -or $counts.SELL -ne 58 -or !$expected.ContainsKey('real_16')) { throw 'WRONG_PINNED_VECTOR_COUNT' }
        Write-Host "BUY: $($matched.BUY)/58; SELL: $($matched.SELL)/58"
    }
    foreach ($issue in $issues) { Write-Host $issue }
    return ($issues.Count -eq 0)
}

function Invoke-MathProcess([string]$Exe, [string]$Arguments, [int]$Seconds) {
    $process = Start-Process -FilePath $Exe -WorkingDirectory (Split-Path $Exe) -ArgumentList $Arguments -PassThru
    if (!$process.WaitForExit($Seconds * 1000)) { throw "NATIVE_TIMEOUT_PID_$($process.Id); close this guest process, do not retry" }
}

function Assert-NoBrokerProfile([string[]]$Paths) {
    $pending = [Collections.Generic.Stack[string]]::new()
    $seen = 0
    $editor = 0
    try {
        foreach ($path in $Paths) { if (Test-Path -LiteralPath $path) { $pending.Push($path) } }
        while ($pending.Count) {
            $item = Get-Item -LiteralPath ($pending.Pop()) -Force
            if (++$seen -gt 20000 -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw 'PROFILE_INSPECTION_INCONCLUSIVE'
            }
            if ($item.PSIsContainer) {
                if ($item.Name -match '^[0-9]+$' -and $item.Parent.Name -ieq 'Trades') {
                    throw 'BROKER_ACCOUNT_HISTORY_FOUND'
                }
                foreach ($child in Get-ChildItem -LiteralPath $item.FullName -Force) { $pending.Push($child.FullName) }
                continue
            }
            if ($item.Name -match '^(accounts\.(dat|ini|json)|mail-[0-9]+\.dat)$' -or $item.Extension -in '.pfx','.p12') {
                throw 'BROKER_ACCOUNT_STORE_OR_CERTIFICATE_FOUND'
            }
            if ($item.Name -in 'metaeditor.ini','metaeditor.log') { $editor++ }
            if ($item.Name -notin 'common.ini','terminal.ini','metaeditor.ini','metatester.ini') { continue }
            if ($item.Length -gt 1MB) { throw 'PROFILE_INSPECTION_INCONCLUSIVE' }
            $ini = [IO.File]::ReadAllText($item.FullName)
            if ($ini.Contains([char]0) -or $ini.Contains([char]0xfffd)) { throw 'PROFILE_INSPECTION_INCONCLUSIVE' }
            foreach ($entry in [regex]::Matches($ini, '(?im)^\s*(login|account|accountnumber|mql5login|password|investorpassword|certpassword|mql5password)\s*=([^\r\n]*)')) {
                $value = $entry.Groups[2].Value.Trim().Trim('"',"'").Trim()
                if ($value -and ($entry.Groups[1].Value -match 'password' -or $value -ne '0')) {
                    throw 'SAVED_ACCOUNT_OR_CREDENTIAL_SETTING_FOUND'
                }
            }
        }
    } catch {
        $reason = $_.Exception.Message
        if ($reason -cmatch '^(PROFILE_INSPECTION_INCONCLUSIVE|BROKER_ACCOUNT_HISTORY_FOUND|BROKER_ACCOUNT_STORE_OR_CERTIFICATE_FOUND|SAVED_ACCOUNT_OR_CREDENTIAL_SETTING_FOUND)$') { throw $reason }
        throw 'PROFILE_INSPECTION_INCONCLUSIVE'
    }
    Write-Host "PROFILE_SCREEN_CLEAR: $seen entries, $editor Editor settings/log files; no known account markers; no profile copied"
}

if ($MyInvocation.InvocationName -eq '.') { return }
if ($ApprovedOneRun -and $InspectProfiles) { throw 'CHOOSE_INSPECTION_OR_NATIVE_RUN' }
if (!$ApprovedOneRun -and !$InspectProfiles) { throw 'SEPARATE_OPERATOR_APPROVAL_REQUIRED' }
if (!$InputDrive -or $PSScriptRoot.TrimEnd('\') -ine $InputDrive.TrimEnd('\')) { throw 'RUN_FROM_RESEARCH_DVD_REQUIRED' }
$volumes = @(Get-CimInstance Win32_LogicalDisk)
if (!($volumes | Where-Object { $_.DeviceID -eq $InputDrive.TrimEnd('\') -and $_.DriveType -eq 5 -and $_.VolumeName -ceq 'G3_MATH_A514_V3' }) -or
    !($volumes | Where-Object { $_.DeviceID -eq 'E:' -and $_.VolumeName -ceq 'G3_MATH_OUT' -and $_.FileSystem -eq 'NTFS' })) {
    throw 'RESEARCH_DVD_OR_OUTPUT_VOLUME_NOT_FOUND'
}
if ((Get-FileHash -LiteralPath (Join-Path $InputDrive 'numeric_package.json') -Algorithm SHA256).Hash -ine
    'a514ef43165603a00061f8419ef90dc6a5ef93f0d44fbd94bd2a85839cb9973e') { throw 'RESEARCH_PACKAGE_PIN_MISMATCH' }
if (Get-Process MetaEditor64,terminal64,metatester64 -ErrorAction SilentlyContinue) { throw 'NATIVE_PROCESS_ALREADY_RUNNING' }
$priorProfiles = @("$env:APPDATA\MetaQuotes", "$env:ProgramData\MetaQuotes", "$env:LOCALAPPDATA\MetaQuotes",
    "$env:LOCALAPPDATA\G3_MATH_504A8FB3", "$env:LOCALAPPDATA\G3_MATH_A514EF43")
Assert-NoBrokerProfile $priorProfiles
if ($InspectProfiles) { return }

$root = Join-Path $env:LOCALAPPDATA 'G3_MATH_A514_V3'
$output = 'E:\G3_HANDOFF_V3'
$experts = Join-Path $root 'MQL5\Experts'
$files = Join-Path $root 'MQL5\Files'
$expectedParity = Join-Path $PSScriptRoot 'expected_parity.csv'
$expectedNumeric = Join-Path $PSScriptRoot 'expected_numeric.csv'
if (!(Test-Path $expectedParity -PathType Leaf) -or !(Test-Path $expectedNumeric -PathType Leaf)) { throw 'PINNED_EXPECTED_TABLES_MISSING' }
if ((Test-Path $root) -or (Test-Path $output)) { throw 'ATTEMPT_ALREADY_EXISTS_DO_NOT_RETRY' }
$null = New-Item -ItemType Directory -Path $root
$null = New-Item -ItemType Directory -Path $experts,$files,$output
foreach ($group in @(
    @{ To = $root; Names = @('MetaEditor64.exe','terminal64.exe','metatester64.exe','math.ini') },
    @{ To = $experts; Names = @('StrategyParity.mq5','ParityDecimal.mqh') },
    @{ To = $files; Names = @('s11b_parity.csv','s11b_numeric.csv') }
)) {
    foreach ($name in $group.Names) { [IO.File]::Copy((Join-Path $InputDrive $name), (Join-Path $group.To $name), $false) }
}

$source = Join-Path $experts 'StrategyParity.mq5'
$binary = Join-Path $experts 'StrategyParity.ex5'
$compilerLog = Join-Path $output 'compiler.log'
$ini = Join-Path $root 'math.ini'
Invoke-MathProcess (Join-Path $root 'MetaEditor64.exe') "/portable /compile:`"$source`" /log:`"$compilerLog`"" 180
if (!(Test-Path $binary -PathType Leaf) -or !(Test-Path $compilerLog -PathType Leaf) -or
    (Get-Content -LiteralPath $compilerLog -Raw) -notmatch '\b0 errors,\s*0 warnings\b') {
    throw 'COMPILE_NOT_CONFIRMED; inspect compiler.log, do not start Tester'
}
Get-FileHash -LiteralPath $binary -Algorithm SHA256 | Format-List
Assert-NoBrokerProfile ($priorProfiles + $root)
Invoke-MathProcess (Join-Path $root 'terminal64.exe') "/portable /config:`"$ini`"" 300

$tester = Join-Path $root 'Tester'
$captures = @(Get-ChildItem -LiteralPath $tester -Filter 's11b_parity_result.csv' -File -Recurse |
    Where-Object { $_.DirectoryName -match '\\Agent-127\.0\.0\.1-[0-9]+\\MQL5\\Files$' })
if ($captures.Count -ne 1) { throw 'EXACTLY_ONE_LOCAL_AGENT_CAPTURE_REQUIRED' }
$capture = $captures[0].DirectoryName
$agentLogs = Join-Path (Split-Path (Split-Path $capture)) 'logs'
$marker = @(Get-ChildItem -LiteralPath $agentLogs -Filter '*.log' -File |
    Select-String -SimpleMatch 'PARITY_MATH_ONLY fixtures complete; no market/order path')
if ($marker.Count -ne 1) { throw 'EXACTLY_ONE_MATH_ONLY_COMPLETION_REQUIRED' }
$parity = Join-Path $output 's11b_parity_result.csv'
$numeric = Join-Path $output 's11b_numeric_result.csv'
[IO.File]::Copy($captures[0].FullName, $parity, $false)
[IO.File]::Copy((Join-Path $capture 's11b_numeric_result.csv'), $numeric, $false)
$p = Compare-MathTable $expectedParity $parity 11
$n = Compare-MathTable $expectedNumeric $numeric 2
if (!$p -or !$n) { throw "NATIVE_MATH_PARITY_FAIL; evidence retained in $output" }
Write-Host 'NATIVE_MATH_PARITY_PASS (in-guest comparison only; no trusted receipt)'

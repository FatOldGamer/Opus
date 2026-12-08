function Write-InventorBaselineReceipt([string] $Directory, [string] $Name, [System.Collections.IDictionary] $Record) {
    $path = Join-Path $Directory $Name
    $temp = "$path.pending"
    $stream = [IO.File]::Open($temp, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try {
        $bytes = [Text.UTF8Encoding]::new($false).GetBytes(($Record | ConvertTo-Json -Depth 15) + "`n")
        $stream.Write($bytes, 0, $bytes.Length)
    } finally { $stream.Dispose() }
    [IO.File]::Move($temp, $path)
}

function Read-InventorBaselineDefender {
    try {
        $state = Get-MpComputerStatus -ErrorAction Stop
        if ($null -eq $state.RealTimeProtectionEnabled) { throw 'RealTimeProtectionEnabled ontbreekt.' }
        return [ordered]@{
            observed_utc = [DateTime]::UtcNow.ToString('o')
            available = $true; realtime_enabled = [bool]$state.RealTimeProtectionEnabled
            tamper_protected = $state.IsTamperProtected; mode = $state.AMRunningMode
        }
    } catch {
        return [ordered]@{
            observed_utc = [DateTime]::UtcNow.ToString('o'); available = $false
            error = $_.Exception.Message; realtime_enabled = $null
        }
    }
}

function Wait-InventorBaselineDefenderOff([string] $Directory, [int] $InventorId,
    [Parameter(Mandatory)][ValidateRange(1,2147483647)][int] $OpusReceiptTimeoutMs, [int] $GateTimeoutSeconds = 480) {
    $operatorRequirement = Join-Path $Directory 'operator-confirmation-required.json'
    $operatorRun = if ([IO.File]::Exists($operatorRequirement)) {
        (Get-Content -LiteralPath $operatorRequirement -Raw -Encoding UTF8 | ConvertFrom-Json).run_id
    }
    if ([IO.File]::Exists($operatorRequirement) -and $operatorRun -cnotmatch '^r[0-9]+$') {
        throw 'De verplichte bedienersbevestiging heeft geen geldig run-ID.'
    }
    $operatorReceipt = Join-Path $Directory 'operator-defender-confirmed.json'
    $initial = Read-InventorBaselineDefender
    Write-InventorBaselineReceipt $Directory 'defender-arm.json' ([ordered]@{
        pid = $InventorId; adapter_pid = $PID; initial = $initial; wait_seconds = $GateTimeoutSeconds
    })
    if (-not $initial.available) { throw 'De gewone Windows-sessie kan de actuele Defender-status niet verifiëren.' }
    Write-PairedAuditProgress 'Defender gate ready'
    $watch = [Diagnostics.Stopwatch]::StartNew()
    do {
        if ([IO.File]::Exists((Join-Path $Directory 'cancel-before-action.json'))) {
            throw 'De meetactie is vóór de start afgebroken.'
        }
        if ($operatorRun) {
            if (-not [IO.File]::Exists($operatorReceipt)) {
                Start-Sleep -Seconds 2
                continue
            }
            $confirmation = Get-Content -LiteralPath $operatorReceipt -Raw -Encoding UTF8 | ConvertFrom-Json
            $confirmedAt = [DateTimeOffset]$confirmation.confirmed_utc
            $armedAt = [DateTimeOffset]$initial.observed_utc
            if ($confirmation.run_id -cne $operatorRun -or $confirmation.pid -ne $InventorId -or
                $confirmation.realtime_enabled -isnot [bool] -or $confirmation.realtime_enabled -or
                $confirmedAt -lt $armedAt -or $confirmedAt -gt [DateTimeOffset]::UtcNow) {
                throw 'De bedienersbevestiging hoort niet bij deze gereedstaande proef.'
            }
        }
        $state = Read-InventorBaselineDefender
        if ($watch.Elapsed.TotalSeconds -ge $GateTimeoutSeconds) { break }
        if ($state.available -and -not $state.realtime_enabled) {
            Write-InventorBaselineReceipt $Directory 'defender-off-confirmed.json' $state
            Write-PairedAuditProgress 'Opus Defender gate opened'
            $opusReceipt = Join-Path $Directory 'opus-action-complete.json'
            $opusWait = [Diagnostics.Stopwatch]::StartNew()
            do {
                if ([IO.File]::Exists((Join-Path $Directory 'cancel-before-action.json'))) {
                    throw 'De meetactie is vóór de start afgebroken.'
                }
                if ([IO.File]::Exists($opusReceipt)) {
                    $ended = Get-Content -LiteralPath $opusReceipt -Raw -Encoding UTF8 | ConvertFrom-Json
                    if ($ended.status -ne 'ok') { throw 'De Opus-proef gaf geen geldige uitvoer.' }
                    $postOpus = Read-InventorBaselineDefender
                    if (-not $postOpus.available -or $postOpus.realtime_enabled) {
                        throw 'Windows bevestigde de gedeelde Defender-instelling niet na de Opus-proef.'
                    }
                    return $postOpus
                }
                Start-Sleep -Milliseconds 100
            } while ($opusWait.Elapsed.TotalMilliseconds -lt $OpusReceiptTimeoutMs)
            throw 'Geen ontvangstbewijs voor de Opus-proef onder dezelfde Defender-instelling.'
        }
        Start-Sleep -Seconds 2
    } while ($watch.Elapsed.TotalSeconds -lt $GateTimeoutSeconds)
    if ($operatorRun -and -not [IO.File]::Exists($operatorReceipt)) {
        throw 'De proef heeft geen bedienersbevestiging ontvangen.'
    }
    throw 'Windows bevestigde geen uitgeschakelde realtimebeveiliging vóór de tekenactie.'
}

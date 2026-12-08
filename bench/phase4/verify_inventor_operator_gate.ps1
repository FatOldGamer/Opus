$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'inventor_baseline_gate.ps1')

function Read-InventorBaselineDefender {
    return [ordered]@{
        observed_utc = [DateTime]::UtcNow.ToString('o')
        available = $true
        realtime_enabled = $script:simulatedRealtime
        tamper_protected = $true
        mode = 'Normal'
    }
}

function Write-PairedAuditProgress([string] $Milestone) {
    $script:milestones.Add($Milestone)
    if ($Milestone -eq 'Defender gate ready' -and $script:acknowledgmentRun) {
        $ready = Join-Path $script:caseDirectory 'defender-arm.json'
        if (-not [IO.File]::Exists($ready)) { throw 'The ready milestone preceded the readiness receipt.' }
        Start-Sleep -Milliseconds 20
        Write-InventorBaselineReceipt $script:caseDirectory 'operator-defender-confirmed.json' ([ordered]@{
            run_id = $script:acknowledgmentRun
            pid = $script:inventorId
            confirmed_utc = [DateTime]::UtcNow.ToString('o')
            realtime_enabled = $false
        })
    }
    if ($Milestone -eq 'Opus Defender gate opened') {
        $off = Join-Path $script:caseDirectory 'defender-off-confirmed.json'
        if (-not [IO.File]::Exists($off)) { throw 'The Opus milestone preceded the Windows status receipt.' }
        if ($script:writeOpusReceipt) {
            Write-InventorBaselineReceipt $script:caseDirectory 'opus-action-complete.json' ([ordered]@{ status = 'ok' })
        }
    }
}

function Invoke-OperatorGateCase([string] $Name, [bool] $Realtime, [string] $AcknowledgmentRun, [bool] $ShouldStart,
    [bool] $WriteReceipt = $true) {
    $script:caseDirectory = Join-Path $testRoot $Name
    [void][IO.Directory]::CreateDirectory($script:caseDirectory)
    $script:inventorId = 12345
    $script:simulatedRealtime = $Realtime
    $script:writeOpusReceipt = $WriteReceipt
    $script:acknowledgmentRun = $AcknowledgmentRun
    $script:milestones = New-Object 'System.Collections.Generic.List[string]'
    Write-InventorBaselineReceipt $script:caseDirectory 'operator-confirmation-required.json' ([ordered]@{ run_id = 'r13' })

    $failure = $null
    $result = $null
    try { $result = Wait-InventorBaselineDefenderOff $script:caseDirectory $script:inventorId -OpusReceiptTimeoutMs 100 -GateTimeoutSeconds 1 }
    catch { $failure = $_.Exception.Message }

    if ($script:milestones.Count -eq 0 -or $script:milestones[0] -ne 'Defender gate ready') {
        throw "${Name}: the gate did not announce readiness. $failure"
    }
    $opened = $script:milestones.Contains('Opus Defender gate opened')
    $offReceipt = [IO.File]::Exists((Join-Path $script:caseDirectory 'defender-off-confirmed.json'))
    if (-not $WriteReceipt) {
        if (-not $opened -or -not $offReceipt -or $failure -notlike 'Geen ontvangstbewijs voor de Opus-proef*') {
            throw "${Name}: a missing Opus receipt was not rejected by the receipt deadline. $failure"
        }
    } elseif ($ShouldStart) {
        if ($failure -or -not $opened -or -not $offReceipt -or -not $result.available -or $result.realtime_enabled) {
            throw "${Name}: the user confirmation and current Windows status did not start the handshake. $failure"
        }
    } elseif (-not $failure -or $opened -or $offReceipt -or $null -ne $result) {
        throw "${Name}: the gate started without both required confirmations."
    }
}

$testParent = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).ProviderPath.TrimEnd('\')
$testRoot = Join-Path $testParent ('opus-inventor-operator-gate-' + [Guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($testRoot)
try {
    Invoke-OperatorGateCase 'already-off-without-confirmation' $false '' $false
    Invoke-OperatorGateCase 'wrong-run-confirmation' $false 'r99' $false
    Invoke-OperatorGateCase 'windows-still-on' $true 'r13' $false
    Invoke-OperatorGateCase 'confirmed-windows-off' $false 'r13' $true
    Invoke-OperatorGateCase 'missing-opus-receipt' $false 'r13' $false $false
} finally {
    $resolved = (Resolve-Path -LiteralPath $testRoot).ProviderPath
    if (-not [string]::Equals($resolved, $testRoot, [StringComparison]::OrdinalIgnoreCase) -or
        -not [string]::Equals([IO.Path]::GetDirectoryName($resolved), $testParent, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Unexpected temporary test directory.'
    }
    Remove-Item -LiteralPath $resolved -Recurse
}

Write-Output 'Inventor operator confirmation verification passed without COM or Windows Defender.'

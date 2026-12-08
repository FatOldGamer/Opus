$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'drawing_update_action.ps1')

function Assert-True([bool] $Condition, [string] $Message) {
    if (-not $Condition) { throw $Message }
}

function New-TestSheet([string] $Name, [int] $DelayMs = 0) {
    $sheet = [pscustomobject]@{
        Name = $Name
        UpdateCount = 0
        UpdateDelayMs = $DelayMs
        Pending = $true
    }
    Add-Member -InputObject $sheet -MemberType ScriptMethod -Name Update -Value {
        $this.UpdateCount++
        if ($this.UpdateDelayMs) { [Threading.Thread]::Sleep($this.UpdateDelayMs) }
        $this.Pending = $false
    }
    return $sheet
}

function New-TestDocument($Sheets, [int] $ReleaseDelayMs = 0) {
    $settings = [pscustomobject]@{
        Deferred = $true
        ReleaseDelayMs = $ReleaseDelayMs
        ReleaseCount = 0
    }
    Add-Member -InputObject $settings -MemberType ScriptProperty -Name DeferUpdates -Value {
        $this.Deferred
    } -SecondValue {
        param($Value)
        if (-not $Value) {
            $this.ReleaseCount++
            if ($this.ReleaseDelayMs) { [Threading.Thread]::Sleep($this.ReleaseDelayMs) }
        }
        $this.Deferred = $Value
    }
    $document = [pscustomobject]@{
        DrawingSettings = $settings
        Sheets = $Sheets
        UpdateCount = 0
        ReadinessCount = 0
        AnnotationCount = 0
    }
    Add-Member -InputObject $document -MemberType ScriptMethod -Name Update2 -Value {
        param([bool] $AcceptErrors)
        if ($AcceptErrors) { throw 'The verification requires Update2(false).' }
        $this.UpdateCount++
        foreach ($sheet in $this.Sheets) { $sheet.Update() }
        return $true
    }
    return $document
}

function Get-Readiness($Document, $Views) {
    $Document.ReadinessCount++
    $unfinished = @($Views.Keys | Where-Object { $Views[$_].Parent.Pending })
    return @{ document_requires_update = [bool]$unfinished.Count; unfinished = $unfinished }
}

function Get-Annotations($Document, [bool] $ReadBomWitness) {
    $Document.AnnotationCount++
    return @{ exact_witness = $ReadBomWitness }
}

function Assert-PhaseTotals($Observed) {
    $keys = @('drawing_settings', 'defer_release', 'sheet_grouping', 'engine_update',
        'readiness', 'poll_sleep', 'annotations', 'other')
    $totals = $Observed.phase_totals_ms
    Assert-True ($totals.Count -eq $keys.Count) 'An unexpected number of action phases was recorded.'
    $sum = 0.0
    foreach ($phase in $keys) {
        Assert-True ($totals.Contains($phase) -and $totals[$phase] -is [ValueType]) "Missing numeric total for $phase."
        $milliseconds = [double]$totals[$phase]
        Assert-True ($milliseconds -ge 0 -and -not [double]::IsInfinity($milliseconds)) "Invalid duration for $phase."
        $sum += $milliseconds
    }
    Assert-True ([Math]::Abs($sum - $Observed.action_elapsed_ms) -lt 0.01) 'Action phases did not reconcile with elapsed time.'
}

function Assert-ReadinessTimes($Observed, [int[]] $Views, [int[]] $Pending) {
    $reads = @($Observed.readiness_calls)
    Assert-True ($reads.Count -eq $Views.Count -and $reads.Count -eq $Pending.Count) 'Readiness call times were dropped.'
    $priorEnd = 0.0
    $sum = 0.0
    for ($index = 0; $index -lt $reads.Count; $index++) {
        $call = $reads[$index]
        Assert-True ($call.view_count -eq $Views[$index] -and $call.unfinished_count -eq $Pending[$index]) 'Readiness counters do not match the observed views.'
        Assert-True ($call.document_requires_update -eq ($Pending[$index] -gt 0)) 'Readiness lost its update-requirement state.'
        Assert-True ($call.start_ms -ge $priorEnd -and $call.elapsed_ms -ge 0) 'Readiness intervals overlap or regress.'
        $priorEnd = $call.start_ms + $call.elapsed_ms
        $sum += $call.elapsed_ms
    }
    Assert-True ([Math]::Abs($sum - $Observed.phase_totals_ms.readiness) -lt 0.01) 'The readiness calls do not reconcile with their phase total.'
}

function Invoke-SheetUpdateVerification {
    $sheetA = New-TestSheet 'A'
    $sheetB = New-TestSheet 'B'
    $document = New-TestDocument @($sheetA, $sheetB)
    $views = [ordered]@{
        front = @{ Parent = $sheetA }
        side = @{ Parent = $sheetA }
        section = @{ Parent = $sheetB }
    }
    $timer = [Diagnostics.Stopwatch]::new()
    $report = [ordered]@{}
    $result = Invoke-NativeExactDrawingAction -Document $document -Views $views -TimeoutMs 10000 `
        -Route 'sheets' -Timer $timer -Report $report

    $observed = $report.action_diagnostics
    Assert-True ($observed.outcome -eq 'complete' -and -not $timer.IsRunning) 'The exact action did not finish.'
    Assert-True ($document.DrawingSettings.ReleaseCount -eq 1) 'The drawing defer flag was not released once.'
    Assert-True ($document.UpdateCount -eq 0) 'The per-sheet route also forced a document update.'
    Assert-True ($sheetA.UpdateCount -eq 1 -and $sheetB.UpdateCount -eq 1) 'Each pending sheet should be updated once.'
    Assert-True ($document.ReadinessCount -eq 4 -and $observed.readiness_checks -eq 4) 'The readiness calls changed.'
    Assert-True ($document.AnnotationCount -eq 1 -and $result.annotations.exact_witness) 'The exact witness was lost.'
    Assert-True (@($observed.engine_calls).Count -eq 2) 'The two per-sheet timings are missing.'
    Assert-True ($observed.engine_calls[0].sheet -eq 'A' -and $observed.engine_calls[1].sheet -eq 'B') 'The recorded sheet order changed.'
    Assert-True ($null -ne $observed.drawing_settings_read_ms -and $null -ne $observed.defer_release_ms -and
        $null -ne $observed.annotation_ms) 'The action phase times are incomplete.'
    Assert-True ($observed.action_elapsed_ms -eq $timer.Elapsed.TotalMilliseconds) 'The recorded action duration moved outside the stopwatch.'
    Assert-PhaseTotals $observed
    Assert-ReadinessTimes $observed @(3, 2, 1, 3) @(3, 2, 1, 0)
    $engineMs = ($observed.engine_calls | ForEach-Object { $_.elapsed_ms } | Measure-Object -Sum).Sum
    Assert-True ([Math]::Abs($engineMs - $observed.phase_totals_ms.engine_update) -lt 0.01) 'Per-sheet times do not reconcile with their phase total.'
    Assert-True ($observed.phase_totals_ms.annotations -eq $observed.annotation_ms) 'Annotation timing does not reconcile.'
}

function Invoke-DeferredReleaseTimeoutVerification {
    $sheet = New-TestSheet 'A'
    $document = New-TestDocument @($sheet) -ReleaseDelayMs 400
    $timer = [Diagnostics.Stopwatch]::new()
    $report = [ordered]@{}
    $timedOut = $false
    try {
        $null = Invoke-NativeExactDrawingAction -Document $document -Views ([ordered]@{ front = @{ Parent = $sheet } }) `
            -TimeoutMs 200 -Route 'sheets' -Timer $timer -Report $report
    } catch [TimeoutException] {
        $timedOut = $true
    }

    $observed = $report.action_diagnostics
    Assert-True ($timedOut -and $observed.outcome -eq 'timeout' -and -not $timer.IsRunning) 'The late native return must remain a timeout.'
    Assert-True ($observed.phase -eq 'release drawing defer' -and $observed.defer_release_ms -ge 400) 'The blocking native phase was not identified.'
    Assert-True ($observed.action_elapsed_ms -ge 400 -and $report.action_elapsed_at_timeout_ms -ge 200) 'The overrun was not retained as diagnostic time.'
    Assert-True ($observed.readiness_checks -eq 0 -and @($observed.engine_calls).Count -eq 0 -and
        $null -eq $observed.annotation_ms) 'A later phase started after the action deadline.'
    Assert-True ($sheet.UpdateCount -eq 0 -and $document.AnnotationCount -eq 0) 'The action ran after the late native return.'
    Assert-PhaseTotals $observed
    Assert-True ($observed.phase_totals_ms.defer_release -eq $observed.defer_release_ms) 'The main timeout was not charged to the blocking phase.'
    foreach ($phase in @('engine_update', 'sheet_grouping', 'readiness', 'annotations', 'poll_sleep')) {
        Assert-True ($observed.phase_totals_ms[$phase] -eq 0) "Unstarted phase $phase has a recorded duration."
    }
    Assert-ReadinessTimes $observed @() @()
}

function Invoke-SheetTimeoutVerification {
    $sheetA = New-TestSheet 'A' -DelayMs 400
    $sheetB = New-TestSheet 'B'
    $document = New-TestDocument @($sheetA, $sheetB)
    $views = [ordered]@{
        front = @{ Parent = $sheetA }
        section = @{ Parent = $sheetB }
    }
    $timer = [Diagnostics.Stopwatch]::new()
    $report = [ordered]@{}
    $timedOut = $false
    try {
        $null = Invoke-NativeExactDrawingAction -Document $document -Views $views -TimeoutMs 200 `
            -Route 'sheets' -Timer $timer -Report $report
    } catch [TimeoutException] {
        $timedOut = $true
    }

    $observed = $report.action_diagnostics
    Assert-True ($timedOut -and $observed.outcome -eq 'timeout' -and -not $timer.IsRunning) 'A late per-sheet return was admitted.'
    Assert-True ($sheetA.UpdateCount -eq 1 -and $sheetB.UpdateCount -eq 0 -and $document.AnnotationCount -eq 0) 'Work continued after the sheet deadline.'
    Assert-True (@($observed.engine_calls).Count -eq 1 -and $observed.engine_calls[0].sheet -eq 'A' -and
        $observed.engine_calls[0].elapsed_ms -ge 400) 'The one observed slow sheet was not timed.'
    Assert-PhaseTotals $observed
    Assert-ReadinessTimes $observed @(2, 1) @(2, 1)
}

Invoke-SheetUpdateVerification
Invoke-DeferredReleaseTimeoutVerification
Invoke-SheetTimeoutVerification
Write-Output 'Drawing phase timing and synchronous deadline verification passed without COM.'

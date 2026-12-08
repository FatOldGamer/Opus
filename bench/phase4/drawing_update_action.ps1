function Invoke-NativeExactDrawingAction {
    <#
    .SYNOPSIS
    Qualifies one exact native drawing refresh with a cooperative action deadline.

    .DESCRIPTION
    The caller supplies Get-Readiness and Get-Annotations. The registered timer
    starts before releasing DeferUpdates and ends after exact annotations. Native
    calls are synchronous and therefore can cross the deadline while in progress.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] $Document,
        [Parameter(Mandatory)] [System.Collections.IDictionary] $Views,
        [ValidateRange(1, 1800000)] [int] $TimeoutMs = 180000,
        [ValidateSet('document', 'automatic', 'sheets')] [string] $Route = 'document',
        [bool] $ReadBomWitness = $true,
        [Parameter(Mandatory)] [Diagnostics.Stopwatch] $Timer,
        [Parameter(Mandatory)] [System.Collections.IDictionary] $Report,
        [Diagnostics.Process] $InventorProcess,
        [switch] $ObserveWaits,
        [int] $InventorWindowThreadId,
        [string] $TraceControl,
        [System.Collections.IDictionary] $TraceState
    )

    if ($Timer.IsRunning -or $Timer.ElapsedTicks -ne 0) { throw 'Use a new stopped drawing action stopwatch.' }
    $Timer.Start()
    if ($TraceControl) { $actionStartQpc = [Diagnostics.Stopwatch]::GetTimestamp() }
    $calls = [Collections.Generic.List[object]]::new()
    $readinessCalls = [Collections.Generic.List[object]]::new()
    $diagnostics = [ordered]@{
        route = $Route
        deadline_ms = $TimeoutMs
        phase = 'release drawing defer'
        outcome = 'running'
        drawing_settings_read_ms = $null
        defer_release_elapsed_ms = $null
        defer_release_ms = $null
        defer_release_process_cpu_ms = $null
        process_cpu_sample_failures = 0
        engine_calls = @()
        readiness_checks = 0
        last_readiness = $null
        last_readiness_elapsed_ms = $null
        last_readiness_call_ms = $null
        last_sheet_readiness = $null
        annotation_ms = $null
        phase_totals_ms = [ordered]@{
            drawing_settings = 0.0; defer_release = 0.0; sheet_grouping = 0.0
            engine_update = 0.0; readiness = 0.0; poll_sleep = 0.0; annotations = 0.0; other = 0.0
        }
    }
    $Report['action_diagnostics'] = $diagnostics
    $processObserver = $null
    $chainObserver = $null

    function Assert-ActionDeadline([string] $Phase) {
        $diagnostics.phase = $Phase
        if ($timer.Elapsed.TotalMilliseconds -lt $TimeoutMs) { return }

        $timer.Stop()
        $Report['action_elapsed_at_timeout_ms'] = $timer.Elapsed.TotalMilliseconds
        $diagnostics.outcome = 'timeout'
        $remainingViews = if ($null -ne $diagnostics.last_readiness) {
            "; unfinished views at last drawing check: $($diagnostics.last_readiness.unfinished.Count)"
        } else { '' }
        throw [TimeoutException]::new("Native exact drawing did not meet $TimeoutMs ms during $Phase$remainingViews.")
    }

    function Read-ActionReadiness($TrackedViews, [string] $Phase, [bool] $WholeDrawing) {
        Assert-ActionDeadline $Phase
        $read = [ordered]@{
            phase = $Phase; view_count = $TrackedViews.Count; start_ms = $timer.Elapsed.TotalMilliseconds
            elapsed_ms = $null; unfinished_count = $null; document_requires_update = $null
        }
        $readinessCalls.Add($read)
        try { $state = Get-Readiness $Document $TrackedViews }
        finally {
            $readEnd = $timer.Elapsed.TotalMilliseconds
            $read.elapsed_ms = $readEnd - $read.start_ms
        }
        $read.unfinished_count = $state.unfinished.Count
        $read.document_requires_update = $state.document_requires_update
        $diagnostics.readiness_checks++
        if ($WholeDrawing) {
            $diagnostics.last_readiness = $state
            $diagnostics.last_readiness_elapsed_ms = $readEnd
            $diagnostics.last_readiness_call_ms = $read.elapsed_ms
        } else {
            $diagnostics.last_sheet_readiness = [ordered]@{
                phase = $Phase; state = $state; elapsed_ms = $readEnd; call_ms = $read.elapsed_ms
            }
        }
        Assert-ActionDeadline $Phase
        return $state
    }

    function Read-InventorCpuMs {
        if ($null -eq $InventorProcess) { return }
        try {
            $InventorProcess.Refresh()
            return $InventorProcess.TotalProcessorTime.TotalMilliseconds
        } catch { $diagnostics.process_cpu_sample_failures++ }
    }

    try {
        Assert-ActionDeadline 'read drawing settings'
        $settingsStart = $timer.Elapsed.TotalMilliseconds
        try { $settings = $Document.DrawingSettings }
        finally { $diagnostics.drawing_settings_read_ms = $timer.Elapsed.TotalMilliseconds - $settingsStart }
        Assert-ActionDeadline 'read drawing settings'
        Assert-ActionDeadline 'release drawing defer'
        $releaseStart = $null
        $releaseStartQpc = $null
        try {
            if ($ObserveWaits) {
                $diagnostics.process_observer_start_ms = $timer.Elapsed.TotalMilliseconds
                $processObserver = [Opus.InventorWaitSampler]::Start(
                    $InventorProcess.Id, 250, [int[]]@($InventorWindowThreadId))
                $chainObserver = [OpusInventor.WaitChainObserver]::new(
                    $InventorWindowThreadId, [OpusInventor.WaitChain]::GetCallingThreadId(), 1000, 30)
                $diagnostics.wait_chain_observer_start_ms = $timer.Elapsed.TotalMilliseconds
                $chainObserver.Start()
            }
            $releaseCpu = Read-InventorCpuMs
            Assert-ActionDeadline 'release drawing defer'
            if ($TraceControl) {
                Write-InventorTraceReceipt $TraceControl 'setter-enter.json' ([ordered]@{
                    nonce = $TraceState.nonce; pid = $TraceState.pid; window_tid = $TraceState.window_tid
                    qpc_frequency = $TraceState.qpc_frequency; action_start_qpc = $actionStartQpc
                    pre_call_qpc = [Diagnostics.Stopwatch]::GetTimestamp()
                })
                Assert-ActionDeadline 'release drawing defer'
                $releaseStartQpc = [Diagnostics.Stopwatch]::GetTimestamp()
            }
            $releaseStart = $timer.Elapsed.TotalMilliseconds
            $diagnostics.defer_release_start_ms = $releaseStart
            $settings.DeferUpdates = $false
        }
        finally {
            if ($null -ne $releaseStart) {
                $diagnostics.defer_release_elapsed_ms = $timer.Elapsed.TotalMilliseconds
                $diagnostics.defer_release_ms = $diagnostics.defer_release_elapsed_ms - $releaseStart
            }
            if ($null -ne $releaseStartQpc) { $releaseEndQpc = [Diagnostics.Stopwatch]::GetTimestamp() }
            if ($null -ne $processObserver) { $processObserver.RequestStop() }
            if ($null -ne $chainObserver) { $chainObserver.RequestStop() }
            if ($null -ne $releaseStart) {
                $cpuEnd = Read-InventorCpuMs
                if ($null -ne $releaseCpu -and $null -ne $cpuEnd) {
                    $diagnostics.defer_release_process_cpu_ms = $cpuEnd - $releaseCpu
                }
            }
            if ($null -ne $releaseStartQpc) {
                $diagnostics.defer_etw_window = [ordered]@{
                    nonce = $TraceState.nonce; pid = $TraceState.pid; window_tid = $TraceState.window_tid
                    qpc_frequency = $TraceState.qpc_frequency; action_start_qpc = $actionStartQpc
                    start_qpc = $releaseStartQpc; end_qpc = $releaseEndQpc
                }
                Write-InventorTraceReceipt $TraceControl 'setter-exit.json' $diagnostics.defer_etw_window
            }
        }
        Assert-ActionDeadline 'release drawing defer'

        if ($Route -eq 'document') {
            if ($ObserveWaits) { [void](Read-ActionReadiness $Views 'read initially pending drawing views' $true) }
            $operation = 'DrawingDocument.Update2(false)'
            $cpuStart = Read-InventorCpuMs
            Assert-ActionDeadline $operation
            $call = [ordered]@{ operation = $operation; start_ms = $timer.Elapsed.TotalMilliseconds
                               returned_success = $null; process_cpu_ms = $null }
            $calls.Add($call)
            try { $call.returned_success = [bool]$Document.Update2($false) }
            finally {
                $call.elapsed_ms = $timer.Elapsed.TotalMilliseconds - $call.start_ms
                $cpuEnd = Read-InventorCpuMs
                if ($null -ne $cpuStart -and $null -ne $cpuEnd) { $call.process_cpu_ms = $cpuEnd - $cpuStart }
            }
            Assert-ActionDeadline $operation
            if (-not $call.returned_success) { throw 'DrawingDocument.Update2(false) failed.' }
        } elseif ($Route -eq 'sheets') {
            $initial = Read-ActionReadiness $Views 'read initially pending drawing views' $true
            $sheets = [ordered]@{}
            $groupStart = $timer.Elapsed.TotalMilliseconds
            try {
                foreach ($viewName in $initial.unfinished) {
                    Assert-ActionDeadline 'resolve native sheet for a pending view'
                    $sheet = $Views[$viewName].Parent
                    Assert-ActionDeadline 'read pending native sheet name'
                    $sheetName = [string]$sheet.Name
                    Assert-ActionDeadline 'read pending native sheet name'
                    if (-not $sheetName) { throw "The pending drawing view '$viewName' has no named parent sheet." }
                    if (-not $sheets.Contains($sheetName)) {
                        $sheets[$sheetName] = @{ sheet = $sheet; views = [ordered]@{} }
                    }
                    $sheets[$sheetName].views[$viewName] = $Views[$viewName]
                }
            } finally {
                $diagnostics.phase_totals_ms.sheet_grouping = $timer.Elapsed.TotalMilliseconds - $groupStart
            }
            foreach ($sheetName in $sheets.Keys) {
                $group = $sheets[$sheetName]
                $pending = Read-ActionReadiness $group.views "check pending sheet '$sheetName'" $false
                if (-not $pending.unfinished.Count) { continue }
                $operation = "Sheet.Update() for '$sheetName'"
                $cpuStart = Read-InventorCpuMs
                Assert-ActionDeadline $operation
                $call = [ordered]@{ operation = 'Sheet.Update()'; sheet = $sheetName;
                                    start_ms = $timer.Elapsed.TotalMilliseconds; returned_success = $null; process_cpu_ms = $null }
                $calls.Add($call)
                try {
                    [void]$group.sheet.Update()
                    $call.returned_success = $true
                } finally {
                    $call.elapsed_ms = $timer.Elapsed.TotalMilliseconds - $call.start_ms
                    $cpuEnd = Read-InventorCpuMs
                    if ($null -ne $cpuStart -and $null -ne $cpuEnd) { $call.process_cpu_ms = $cpuEnd - $cpuStart }
                }
                Assert-ActionDeadline $operation
            }
        }

        $pollIntervalMs = if ($Route -eq 'automatic') { 250 } else { 15 }
        while ($true) {
            $readiness = Read-ActionReadiness $Views 'wait for exact drawing views' $true
            if (-not $readiness.document_requires_update -and $readiness.unfinished.Count -eq 0) { break }
            $sleepStart = $timer.Elapsed.TotalMilliseconds
            try { Start-Sleep -Milliseconds $pollIntervalMs }
            finally { $diagnostics.phase_totals_ms.poll_sleep += $timer.Elapsed.TotalMilliseconds - $sleepStart }
        }

        Assert-ActionDeadline 'read exact drawing annotations'
        $annotationStart = $timer.Elapsed.TotalMilliseconds
        try { $annotations = Get-Annotations $Document $ReadBomWitness }
        finally { $diagnostics.annotation_ms = $timer.Elapsed.TotalMilliseconds - $annotationStart }
        Assert-ActionDeadline 'read exact drawing annotations'
        $timer.Stop()
        # Avoid admitting a result if the stopwatch crosses the boundary between
        # the last cooperative check and stopping it.
        Assert-ActionDeadline 'complete exact drawing action'
        $diagnostics.outcome = 'complete'
        return @{ timer = $timer; annotations = $annotations; readiness = $readiness }
    } catch {
        if ($diagnostics.outcome -ne 'timeout') {
            $diagnostics.error = $_.Exception.Message
            Assert-ActionDeadline $diagnostics.phase
            $diagnostics.outcome = 'failed'
        }
        throw
    } finally {
        if ($timer.IsRunning) { $timer.Stop() }
        $diagnostics.engine_calls = $calls.ToArray()
        $diagnostics.readiness_calls = $readinessCalls.ToArray()
        $diagnostics.action_elapsed_ms = $timer.Elapsed.TotalMilliseconds
        $totals = $diagnostics.phase_totals_ms
        $totals.drawing_settings = [double]$diagnostics.drawing_settings_read_ms
        $totals.defer_release = [double]$diagnostics.defer_release_ms
        $totals.annotations = [double]$diagnostics.annotation_ms
        foreach ($entry in $calls) { $totals.engine_update += $entry.elapsed_ms }
        foreach ($entry in $readinessCalls) { $totals.readiness += $entry.elapsed_ms }
        $accounted = ($totals.Values | Measure-Object -Sum).Sum
        $totals.other = $diagnostics.action_elapsed_ms - $accounted
        if ($null -ne $processObserver) {
            try { $diagnostics.defer_process_samples = $processObserver.Stop() }
            catch { $diagnostics.defer_process_observer_error = $_.Exception.Message }
        }
        if ($null -ne $chainObserver) {
            try { $diagnostics.defer_wait_chain_samples = $chainObserver.Finish() }
            catch { $diagnostics.defer_wait_chain_observer_error = $_.Exception.Message }
        }
    }
}

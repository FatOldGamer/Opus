[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$Fixture,
    [Parameter(Mandatory)]
    [string]$CheckpointCopy,
    [Parameter(Mandatory)]
    [ValidateRange(1, 4990)]
    [int]$CheckpointModules,
    [ValidateRange(10, 20)]
    [int]$Count = 10,
    [ValidateSet('full', 'express')]
    [string]$Mode = 'full',
    [switch]$SavePilot,
    [switch]$VisibleBrowser,
    [string]$ReportFile
)

# Use a regular same-folder copy of assembly.in-progress.iam.
# SavePilot writes only an explicit assembly.top-promote-pilot.save-<tag>.iam copy.
# The batch assembly exists only in memory.
$ErrorActionPreference = 'Stop'
$ContractHash = 'eebc7e4021465149fa8613620a119afdd1a5a802cbc567f0c5e7db47999cdc22'
$AssemblyDocument = 12291
$WrapperName = 'OpusTemporaryPromotionBatch'

function Get-Module([string]$Root, [int]$Index) {
    $id = 'm{0:00000}' -f $Index
    return [ordered]@{
        id = $id
        path = Join-Path $Root "modules/$id.iam"
        translation_mm = @((500 * ($Index % 71)), (500 * [Math]::Floor($Index / 71)), 0)
    }
}

function Assert-ModuleOccurrence($Occurrence, $Module, [bool]$RequireGrounded) {
    if ($Occurrence.Name -cne $Module.id -or ($RequireGrounded -and -not $Occurrence.Grounded) -or
        $Occurrence.ReferencedDocumentDescriptor.ReferencedFileDescriptor.FullFileName -ine $Module.path) {
        throw "Wrong occurrence identity, source or grounding for $($Module.id)."
    }
    $transform = $Occurrence.Transformation
    for ($row = 1; $row -le 3; $row++) {
        for ($column = 1; $column -le 3; $column++) {
            $expected = if ($row -eq $column) { 1.0 } else { 0.0 }
            if ([Math]::Abs($transform.Cell($row, $column) - $expected) -gt 1e-9) {
                throw "Unexpected orientation for $($Module.id)."
            }
        }
    }
    $point = $transform.Translation
    $actual = @(([double]$point.X * 10), ([double]$point.Y * 10), ([double]$point.Z * 10))
    for ($axis = 0; $axis -lt 3; $axis++) {
        if ([Math]::Abs($actual[$axis] - $Module.translation_mm[$axis]) -gt 1e-6) {
            throw "Unexpected translation for $($Module.id)."
        }
    }
}

function Get-FixtureDocuments($App, [string]$Root) {
    $prefix = $Root + [IO.Path]::DirectorySeparatorChar
    foreach ($document in $App.Documents) {
        $path = [string]$document.FullFileName
        if ($path -and $path.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) { $document }
    }
}

function Close-FixtureLinks($App, [string]$Root) {
    # The initial guard requires no fixture documents. This never closes an unrelated document.
    $ownedFixture = @(Get-FixtureDocuments $App $Root | Sort-Object -Property DocumentType -Descending)
    foreach ($owned in $ownedFixture) { if ($owned.Open) { $owned.Close($true) } }
}

function Get-NativeState($App, $Top = $null) {
    $documents = $App.Documents
    $state = [ordered]@{
        application_documents = [int]$documents.Count
        loaded_documents = [int]$documents.LoadedCount
        is_open_express = if ($null -ne $Top) { [bool]$Top.IsOpenExpress } else { $null }
        inventor_pid = $null
        private_bytes = $null
        working_set_bytes = $null
    }
    $processes = @(Get-Process -Name Inventor -ErrorAction SilentlyContinue)
    try {
        if ($processes.Count -eq 1) {
            $state.inventor_pid = $processes[0].Id
            $state.private_bytes = [long]$processes[0].PrivateMemorySize64
            $state.working_set_bytes = [long]$processes[0].WorkingSet64
        }
    } finally {
        foreach ($process in $processes) { $process.Dispose() }
    }
    return $state
}

function Get-Time($Clock) {
    $elapsed = $Clock.Elapsed.TotalMilliseconds
    $Clock.Restart()
    return $elapsed
}

if ([Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') { throw 'Use powershell.exe -NoProfile -Sta.' }
$root = (Resolve-Path -LiteralPath $Fixture).Path.TrimEnd('\', '/')
$copy = Get-Item -LiteralPath $CheckpointCopy
$pending = Join-Path $root 'assembly.in-progress.iam'
$header = Get-Content -LiteralPath (Join-Path $root 'state/build.json') -Raw | ConvertFrom-Json
if ($header.size -ne 'large' -or $header.spec_sha256 -cne $ContractHash -or
    (Test-Path -LiteralPath (Join-Path $root 'assembly.iam'))) {
    throw 'Use the unpublished registered native large fixture.'
}
if ($copy.PSIsContainer -or $copy.Directory.FullName -ine $root -or
    $copy.Name -cnotmatch '^assembly\.top-promote-pilot\.[a-zA-Z0-9_-]+\.iam$' -or
    $copy.LinkType -or ($copy.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'Use a regular, separate assembly.top-promote-pilot.<tag>.iam in the fixture directory.'
}
if ($SavePilot -and $copy.Name -cnotmatch '^assembly\.top-promote-pilot\.save-[a-zA-Z0-9_-]+\.iam$') {
    throw 'SavePilot requires a separately named expendable assembly.top-promote-pilot.save-<tag>.iam copy.'
}
$digest = (Get-FileHash -LiteralPath $pending -Algorithm SHA256).Hash
if ($digest -cne (Get-FileHash -LiteralPath $copy.FullName -Algorithm SHA256).Hash) {
    throw 'Checkpoint copy differs from the unpublished checkpoint.'
}
if ($CheckpointModules + $Count -gt 5000) { throw 'There are fewer next modules than requested.' }
if ($ReportFile -and ([IO.Path]::GetExtension($ReportFile) -ine '.json' -or (Test-Path -LiteralPath $ReportFile))) {
    throw 'ReportFile must name a new JSON file.'
}
$modules = @(for ($index = $CheckpointModules; $index -lt $CheckpointModules + $Count; $index++) {
    $module = Get-Module $root $index
    $receipt = Get-Content -LiteralPath (Join-Path $root "state/modules/$($module.id).json") -Raw | ConvertFrom-Json
    if ($receipt.file -cne "modules/$($module.id).iam" -or $receipt.limits_error -or
        $receipt.sha256 -cne (Get-FileHash -LiteralPath $module.path -Algorithm SHA256).Hash) {
        throw "Missing verified source module $($module.id)."
    }
    $module.sha256 = $receipt.sha256
    $module
})

$app = [Runtime.InteropServices.Marshal]::GetActiveObject('Inventor.Application')
if (-not $app.Ready -or $header.inventor_build -ne $app.SoftwareVersion.BuildIdentifier) {
    throw 'The matching Inventor runtime is not ready.'
}
if (@(Get-FixtureDocuments $app $root).Count -ne 0) {
    throw 'Some fixture documents are open. This pilot owns none of those documents.'
}
$documents = $app.Documents
$top = $null
$batch = $null
$report = [ordered]@{
    status = 'blocked'
    inventor_build = $app.SoftwareVersion.BuildIdentifier
    checkpoint_modules = $CheckpointModules
    checkpoint_sha256 = $digest
    requested_mode = $Mode
    pilot_file = $copy.Name
    save_requested = $SavePilot.IsPresent
    visible_browser_requested = $VisibleBrowser.IsPresent
    loaded_before = [int]$documents.LoadedCount
    timing = [ordered]@{}
    placements = @()
}
$step = 'open checkpoint copy in requested mode'
try {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $options = $app.TransientObjects.CreateNameValueMap()
    $options.Add('ExpressModeBehavior', $(if ($Mode -eq 'express') { 'OpenExpress' } else { 'OpenFull' }))
    $top = $documents.OpenWithOptions($copy.FullName, $options, $VisibleBrowser.IsPresent)
    $report.timing.open_ms = Get-Time $clock
    if ($top.FullFileName -ine $copy.FullName -or [bool]$top.IsOpenExpress -ne ($Mode -eq 'express') -or
        (-not $VisibleBrowser -and $top.Views.Count -ne 0)) {
        throw 'Inventor did not open the intended checkpoint copy in the requested mode.'
    }
    $report.loaded_after_open = [int]$documents.LoadedCount
    $report.after_open = Get-NativeState $app $top
    $definition = $top.ComponentDefinition
    $occurrences = $definition.Occurrences
    if ($occurrences.Count -ne $CheckpointModules) { throw 'Checkpoint root count differs from the requested count.' }
    $prefixSample = @(Get-Module $root 0; Get-Module $root ($CheckpointModules - 1))
    foreach ($module in $prefixSample) {
        Assert-ModuleOccurrence $occurrences.ItemByName($module.id) $module $true
    }

    $step = 'prepare unsaved native batch'
    $route = [Diagnostics.Stopwatch]::StartNew()
    $clock.Restart()
    $geometry = $app.TransientGeometry
    $batch = $documents.Add($AssemblyDocument, $app.FileManager.GetTemplateFile($AssemblyDocument), $false)
    $batchDefinition = $batch.ComponentDefinition
    $batchAnchors = $app.TransientObjects.CreateObjectCollection()
    foreach ($module in $modules) {
        $matrix = $geometry.CreateMatrix()
        $position = $module.translation_mm
        $matrix.SetTranslation($geometry.CreateVector($position[0] / 10, $position[1] / 10, $position[2] / 10))
        $occurrence = $batchDefinition.Occurrences.Add($module.path, $matrix)
        $occurrence.Name = $module.id
        [void]$batchAnchors.Add($occurrence)
    }
    $batchDefinition.SetOccurrencesProperty($batchAnchors, 'Grounded', $true)
    if (-not $batch.Update2($false)) { throw 'The temporary batch did not update.' }
    $report.timing.prepare_batch_ms = Get-Time $clock
    foreach ($module in $modules) {
        Assert-ModuleOccurrence $batchDefinition.Occurrences.ItemByName($module.id) $module $true
    }

    $step = 'mount unsaved batch at identity'
    $clock.Restart()
    $wrapper = $occurrences.AddByComponentDefinition($batchDefinition, $geometry.CreateMatrix())
    $wrapper.Name = $WrapperName
    $wrapper.Grounded = $true
    $report.timing.mount_batch_ms = Get-Time $clock
    $children = $wrapper.SubOccurrences
    if ($occurrences.Count -ne ($CheckpointModules + 1) -or $children.Count -ne $Count) {
        throw 'The temporary wrapper does not have the expected direct child count.'
    }
    $start = $children.Item(1)
    $end = $children.Item($Count)
    if ($start.Name -cne $modules[0].id -or $end.Name -cne $modules[-1].id) {
        throw 'Browser range endpoints differ from the contiguous module batch.'
    }

    $step = 'resolve Model browser range'
    $clock.Restart()
    if ($VisibleBrowser) { $top.Activate() }
    $pane = $top.BrowserPanes.Item('Model')
    $targetNode = $pane.GetBrowserNodeFromObject($wrapper)
    $startNode = $pane.GetBrowserNodeFromObject($start)
    $endNode = $pane.GetBrowserNodeFromObject($end)
    $report.timing.resolve_browser_range_ms = Get-Time $clock
    $step = 'promote contiguous occurrence range'
    $pane.Reorder($targetNode, $true, $startNode, $endNode)
    $report.timing.promote_range_ms = Get-Time $clock

    $step = 'reacquire direct root occurrences and remove empty wrapper'
    $anchors = $app.TransientObjects.CreateObjectCollection()
    $unanchored = 0
    foreach ($module in $modules) {
        $occurrence = $occurrences.ItemByName($module.id)
        Assert-ModuleOccurrence $occurrence $module $false
        if (-not $occurrence.Grounded) { $unanchored++ }
        [void]$anchors.Add($occurrence)
    }
    $report.lost_grounding = $unanchored
    $report.timing.reacquire_ms = Get-Time $clock
    if ($unanchored -ne 0) { $definition.SetOccurrencesProperty($anchors, 'Grounded', $true) }
    $report.timing.bulk_anchor_ms = Get-Time $clock
    if ($occurrences.Count -eq ($CheckpointModules + $Count + 1)) {
        $remaining = $occurrences.ItemByName($WrapperName)
        if ($remaining.SubOccurrences.Count -ne 0) { throw 'Promotion left children under the wrapper.' }
        $remaining.Delete()
    }
    $report.timing.remove_empty_batch_ms = Get-Time $clock
    $step = 'update and verify exact root topology'
    if (-not $top.Update2($false) -or $top.RequiresUpdate) { throw 'The root did not complete its native update.' }
    $report.timing.root_update_ms = Get-Time $clock
    $route.Stop()
    $report.timing.end_to_end_batch_ms = $route.Elapsed.TotalMilliseconds
    if ($occurrences.Count -ne ($CheckpointModules + $Count)) { throw 'Final direct root occurrence count is wrong.' }
    if ($top.ReferencedDocumentDescriptors.Count -ne $occurrences.Count) { throw 'The root has an extra or missing native document link.' }
    $placements = foreach ($module in $modules) {
        $occurrence = $occurrences.ItemByName($module.id)
        Assert-ModuleOccurrence $occurrence $module $true
        if (-not $SavePilot -and $occurrence.SubOccurrences.Count -ne 10) {
            throw "Native module hierarchy changed for $($module.id)."
        }
        @{ id = $module.id; source = "modules/$($module.id).iam"; grounded = $true; translation_mm = $module.translation_mm }
    }
    foreach ($module in $prefixSample) { Assert-ModuleOccurrence $occurrences.ItemByName($module.id) $module $true }
    $report.placements = @($placements)
    $report.native_top_count = $occurrences.Count
    $report.loaded_after_update = [int]$documents.LoadedCount
    $report.after_update = Get-NativeState $app $top
    if ($SavePilot) {
        $step = 'validate expendable copy before native save'
        $freshCopy = Get-Item -LiteralPath $copy.FullName
        if ($top.FullFileName -ine $copy.FullName -or $freshCopy.LinkType -or
            ($freshCopy.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
            $digest -cne (Get-FileHash -LiteralPath $freshCopy.FullName -Algorithm SHA256).Hash -or
            $digest -cne (Get-FileHash -LiteralPath $pending -Algorithm SHA256).Hash) {
            throw 'The expendable copy or published-source guard changed before Save2.'
        }
        $report.save = [ordered]@{ before = Get-NativeState $app $top }
        if ($Mode -eq 'express' -and -not $report.save.before.is_open_express) {
            throw 'Native placement already promoted the copy; no Express save can be tested in this arm.'
        }
        $identity = [string]$top.InternalName
        $step = 'Save2 on expendable checkpoint copy'
        $clock.Restart()
        $top.Save2($false)
        $report.timing.save_ms = Get-Time $clock
        $report.save.after = Get-NativeState $app $top
        $report.save.sha256 = (Get-FileHash -LiteralPath $copy.FullName -Algorithm SHA256).Hash
        if ($report.save.sha256 -ceq $digest) { throw 'The native save did not commit the promoted modules.' }

        $step = 'close save copy and release its owned documents'
        $top.Close($true)
        $top = $null
        if ($batch.Open) { $batch.Close($true) }
        $batch = $null
        Close-FixtureLinks $app $root
        if (@(Get-FixtureDocuments $app $root).Count -ne 0) { throw 'Fixture references remained resident before reopen.' }
        $report.save.before_reopen = Get-NativeState $app
        $step = 'reopen the saved copy and verify native placement'
        $clock.Restart()
        $top = $documents.OpenWithOptions($copy.FullName, $options, $false)
        $report.timing.reopen_ms = Get-Time $clock
        $report.save.after_reopen = Get-NativeState $app $top
        if ($top.FullFileName -ine $copy.FullName -or $top.InternalName -ine $identity -or
            [bool]$top.IsOpenExpress -ne ($Mode -eq 'express') -or $top.Views.Count -ne 0) {
            throw 'The saved copy did not reopen with its original native identity and requested mode.'
        }
        $reopened = $top.ComponentDefinition.Occurrences
        if ($reopened.Count -ne $CheckpointModules + $Count -or
            $top.ReferencedDocumentDescriptors.Count -ne $reopened.Count) {
            throw 'The saved copy did not preserve its exact direct root topology.'
        }
        foreach ($module in $modules) {
            $occurrence = $reopened.ItemByName($module.id)
            Assert-ModuleOccurrence $occurrence $module $true
            if ($occurrence.SubOccurrences.Count -ne 10) { throw "Saved module hierarchy differs for $($module.id)." }
        }
        foreach ($module in $prefixSample) { Assert-ModuleOccurrence $reopened.ItemByName($module.id) $module $true }
        $report.save.reopen_verified = $true
    }
    $report.status = if ($Mode -eq 'express' -and -not $report.after_update.is_open_express) {
        'completed_after_implicit_promotion'
    } else { 'completed' }
} catch {
    $report.failure = @{
        step = $step
        line = $_.InvocationInfo.ScriptLineNumber
        hresult = '{0:X8}' -f $_.Exception.GetBaseException().HResult
        message = $_.Exception.Message
    }
} finally {
    $cleanupErrors = [Collections.Generic.List[string]]::new()
    foreach ($owned in @($top, $batch)) {
        if ($null -eq $owned) { continue }
        try { if ($owned.Open) { $owned.Close($true) } }
        catch { $cleanupErrors.Add($_.Exception.Message) }
    }
    try {
        Close-FixtureLinks $app $root
    } catch { $cleanupErrors.Add($_.Exception.Message) }
    if ($cleanupErrors.Count -gt 0) {
        $report.cleanup_errors = $cleanupErrors.ToArray()
        $report.status = 'cleanup_not_confirmed'
    }
}
$pilotDigest = (Get-FileHash -LiteralPath $copy.FullName -Algorithm SHA256).Hash
$report.canonical_checkpoint_unchanged = (Get-FileHash -LiteralPath $pending -Algorithm SHA256).Hash -ceq $digest
$report.pilot_input_unchanged = $pilotDigest -ceq $digest
$report.checkpoint_copies_unchanged = $report.canonical_checkpoint_unchanged -and $report.pilot_input_unchanged
$report.module_sources_unchanged = $true
foreach ($module in $modules) {
    if ((Get-FileHash -LiteralPath $module.path -Algorithm SHA256).Hash -cne $module.sha256) {
        $report.module_sources_unchanged = $false
    }
}
if (-not $report.canonical_checkpoint_unchanged -or -not $report.module_sources_unchanged -or
    (-not $SavePilot -and -not $report.pilot_input_unchanged)) {
    $report.status = 'source_bytes_changed'
}
if ($SavePilot -and $report.status -eq 'completed' -and $pilotDigest -cne $report.save.sha256) {
    $report.status = 'saved_pilot_changed_after_reopen'
}
$json = $report | ConvertTo-Json -Depth 10
if ($ReportFile) { [IO.File]::WriteAllText([IO.Path]::GetFullPath($ReportFile), $json, [Text.UTF8Encoding]::new($false)) }
$json
if ($report.status -ne 'completed') { exit 2 }

[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$Fixture,
    [Parameter(Mandatory)]
    [string]$CheckpointCopy,
    [Parameter(Mandatory)]
    [ValidateRange(1, 4999)]
    [int]$CheckpointModules,
    [ValidateRange(10, 20)]
    [int]$Count = 10,
    [ValidateSet('express', 'full', 'both')]
    [string]$Mode = 'both',
    [string]$ReportFile
)

# Windows PowerShell STA. Run only after the native builder has released the fixture.
# Prepare a real copy beside assembly.in-progress.iam, named assembly.top-placement-pilot.<tag>.iam.
# Every arm starts from that unchanged copy and discards all edits, including after failures.
$ErrorActionPreference = 'Stop'
$ContractHash = 'eebc7e4021465149fa8613620a119afdd1a5a802cbc567f0c5e7db47999cdc22'
$LengthTolerance = 1e-6

function Get-Module([string]$Root, [int]$Index) {
    $id = 'm{0:00000}' -f $Index
    return [ordered]@{
        id = $id
        path = Join-Path $Root "modules/$id.iam"
        receipt = Join-Path $Root "state/modules/$id.json"
        translation_mm = @((500 * ($Index % 71)), (500 * [Math]::Floor($Index / 71)), 0)
    }
}

function Assert-Receipt($Module) {
    $record = Get-Content -LiteralPath $Module.receipt -Raw | ConvertFrom-Json
    $expected = "modules/$($Module.id).iam"
    if ($record.file -cne $expected -or $record.limits_error -or
        $record.sha256 -cne (Get-FileHash -LiteralPath $Module.path -Algorithm SHA256).Hash) {
        throw "Native module has no matching verified receipt: $($Module.id)."
    }
}

function Assert-Placement($Occurrence, $Module) {
    if ($Occurrence.Name -cne $Module.id -or -not [bool]$Occurrence.Grounded -or
        $Occurrence.ReferencedDocumentDescriptor.ReferencedFileDescriptor.FullFileName -ine $Module.path) {
        throw "Native name, grounding or source link differs for $($Module.id)."
    }
    $matrix = $Occurrence.Transformation
    for ($row = 1; $row -le 3; $row++) {
        for ($column = 1; $column -le 3; $column++) {
            $expected = if ($row -eq $column) { 1.0 } else { 0.0 }
            if ([Math]::Abs($matrix.Cell($row, $column) - $expected) -gt 1e-9) {
                throw "Unexpected rotation of $($Module.id)."
            }
        }
    }
    $point = $matrix.Translation
    $actual = @(([double]$point.X * 10), ([double]$point.Y * 10), ([double]$point.Z * 10))
    for ($axis = 0; $axis -lt 3; $axis++) {
        if ([Math]::Abs($actual[$axis] - $Module.translation_mm[$axis]) -gt $LengthTolerance) {
            throw "Unexpected translation of $($Module.id)."
        }
    }
    return $actual
}

function Get-FixtureDocuments($App, [string]$Root) {
    $prefix = $Root.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    foreach ($document in $App.Documents) {
        $path = [string]$document.FullFileName
        if ($path -and $path.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
            $document
        }
    }
}

function Close-FixtureDocuments($App, [string]$Root) {
    # Fixture documents are required to be absent on entry. Close only the ones we opened.
    $owned = @(Get-FixtureDocuments $App $Root | Sort-Object -Property DocumentType -Descending)
    foreach ($document in $owned) {
        if ([bool]$document.Open) { $document.Close($true) }
    }
}

function Snapshot($Documents, $Top) {
    return [ordered]@{
        application_documents = [int]$Documents.Count
        application_loaded = [int]$Documents.LoadedCount
        is_open_express = if ($null -ne $Top) { [bool]$Top.IsOpenExpress } else { $null }
        views = if ($null -ne $Top) { [int]$Top.Views.Count } else { $null }
    }
}

function Measure-Placement($App, [string]$Root, [string]$Path, [string]$Arm, $Modules) {
    $documents = $App.Documents
    $result = [ordered]@{ requested_mode = $Arm; before_open = Snapshot $documents $null }
    if (@(Get-FixtureDocuments $App $Root).Count -ne 0) {
        $result.status = 'blocked'
        $result.failure = @{ step = 'verify session scope'; message = 'The fixture is already present in this Inventor session.' }
        return $result
    }
    $samples = [Collections.Generic.List[object]]::new()
    $top = $null
    $step = 'open checkpoint'
    [Console]::Error.WriteLine("Opening $Arm copy for $($Modules.Count) placements.")
    try {
        $options = $App.TransientObjects.CreateNameValueMap()
        $options.Add('ExpressModeBehavior', $(if ($Arm -eq 'express') { 'OpenExpress' } else { 'OpenFull' }))
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $top = $documents.OpenWithOptions($Path, $options, $false)
        $clock.Stop()
        $result.open_ms = $clock.Elapsed.TotalMilliseconds
        $result.after_open = Snapshot $documents $top
        if ($top.FullFileName -ine $Path -or $result.after_open.views -ne 0) {
            throw 'Inventor did not open the prepared copy in hidden mode.'
        }
        if ($result.after_open.is_open_express -ne ($Arm -eq 'express')) {
            throw 'Inventor did not enter the requested opening mode.'
        }
        $step = 'inspect checkpoint prefix'
        $occurrences = $top.ComponentDefinition.Occurrences
        if ($occurrences.Count -ne $CheckpointModules) { throw 'Unexpected checkpoint module count.' }
        foreach ($index in @(0, ($CheckpointModules - 1) | Select-Object -Unique)) {
            $module = Get-Module $Root $index
            [void](Assert-Placement $occurrences.ItemByName($module.id) $module)
        }
        $result.after_prefix_sample = Snapshot $documents $top
        if ($Arm -eq 'express' -and -not $result.after_prefix_sample.is_open_express) {
            throw 'The prefix inspection promoted the Express checkpoint.'
        }
        $geometry = $App.TransientGeometry
        foreach ($module in $Modules) {
            $substep = @{
                module = $module.id
                source = "modules/$($module.id).iam"
                expected_translation_mm = $module.translation_mm
            }
            $step = "make transform for $($module.id)"
            $clock.Restart()
            $matrix = $geometry.CreateMatrix()
            $position = $module.translation_mm
            $matrix.SetTranslation($geometry.CreateVector($position[0] / 10, $position[1] / 10, $position[2] / 10))
            $transformMs = $clock.Elapsed.TotalMilliseconds
            $step = "add $($module.id)"
            $occurrence = $occurrences.Add($module.path, $matrix)
            $addEnd = $clock.Elapsed.TotalMilliseconds
            $step = "name $($module.id)"
            $occurrence.Name = $module.id
            $nameEnd = $clock.Elapsed.TotalMilliseconds
            $step = "ground $($module.id)"
            $occurrence.Grounded = $true
            $groundEnd = $clock.Elapsed.TotalMilliseconds
            $step = "verify $($module.id)"
            $translation = @(Assert-Placement $occurrence $module)
            $clock.Stop()
            $substep.transform_ms = $transformMs
            $substep.add_ms = $addEnd - $transformMs
            $substep.name_ms = $nameEnd - $addEnd
            $substep.ground_ms = $groundEnd - $nameEnd
            $substep.verify_ms = $clock.Elapsed.TotalMilliseconds - $groundEnd
            $substep.elapsed_ms = $clock.Elapsed.TotalMilliseconds
            $substep.translation_mm = $translation
            $samples.Add($substep)
        }
        $result.after_placement = Snapshot $documents $top
        $step = 'update native root'
        $clock.Restart()
        $updated = $top.Update2($false)
        $clock.Stop()
        $result.update_ms = $clock.Elapsed.TotalMilliseconds
        $result.after_update = Snapshot $documents $top
        if (-not $updated -or $top.RequiresUpdate -or $occurrences.Count -ne $CheckpointModules + $Modules.Count) {
            throw 'Native update did not reach the expected placement endpoint.'
        }
        $step = 'post-update placement evidence'
        foreach ($module in $Modules) {
            [void](Assert-Placement $occurrences.ItemByName($module.id) $module)
        }
        $result.after_validation = Snapshot $documents $top
        $result.status = if ($Arm -eq 'express' -and -not $result.after_update.is_open_express) {
            'completed_after_implicit_promotion'
        } else { 'completed' }
    } catch {
        $result.status = 'blocked'
        $result.failure = [ordered]@{
            step = $step
            line = $_.InvocationInfo.ScriptLineNumber
            hresult = '{0:X8}' -f $_.Exception.GetBaseException().HResult
            message = $_.Exception.Message
        }
    } finally {
        try {
            if ($null -ne $top) { $top.Close($true) }
            Close-FixtureDocuments $App $Root
            $result.after_close = Snapshot $documents $null
        } catch {
            $result.cleanup_error = $_.Exception.Message
        }
    }
    $result.placements = $samples.ToArray()
    return $result
}

if ([Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') { throw 'Use powershell.exe -NoProfile -Sta.' }
$root = (Resolve-Path -LiteralPath $Fixture).Path.TrimEnd('\', '/')
$copy = Get-Item -LiteralPath $CheckpointCopy
$pending = Join-Path $root 'assembly.in-progress.iam'
$header = Get-Content -LiteralPath (Join-Path $root 'state/build.json') -Raw | ConvertFrom-Json
if ($header.size -ne 'large' -or $header.spec_sha256 -cne $ContractHash -or
    (Test-Path -LiteralPath (Join-Path $root 'assembly.iam'))) {
    throw 'Use the registered native large fixture while its top-level assembly is still unpublished.'
}
if ($copy.PSIsContainer -or $copy.Directory.FullName -ine $root -or
    $copy.Name -cnotmatch '^assembly\.top-placement-pilot\.[a-zA-Z0-9_-]+\.iam$' -or
    $copy.LinkType -or ($copy.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'CheckpointCopy must be a regular, separate pilot IAM in the same fixture directory.'
}
$digest = (Get-FileHash -LiteralPath $pending -Algorithm SHA256).Hash
if ($digest -cne (Get-FileHash -LiteralPath $copy.FullName -Algorithm SHA256).Hash) {
    throw 'CheckpointCopy differs from the unpublished checkpoint.'
}
if ($CheckpointModules + $Count -gt 5000) { throw 'There are fewer next modules than requested.' }
if ($ReportFile -and ([IO.Path]::GetExtension($ReportFile) -ine '.json' -or (Test-Path -LiteralPath $ReportFile))) {
    throw 'ReportFile must name a new JSON file.'
}
$modules = @(for ($index = $CheckpointModules; $index -lt $CheckpointModules + $Count; $index++) {
    $module = Get-Module $root $index
    Assert-Receipt $module
    $module
})
$app = [Runtime.InteropServices.Marshal]::GetActiveObject('Inventor.Application')
if (-not $app.Ready -or $header.inventor_build -ne $app.SoftwareVersion.BuildIdentifier) {
    throw 'The matching Inventor runtime is not ready.'
}
$arms = if ($Mode -eq 'both') { 'express', 'full' } else { $Mode }
$results = [Collections.Generic.List[object]]::new()
foreach ($arm in $arms) {
    $result = Measure-Placement $app $root $copy.FullName $arm $modules
    $results.Add($result)
    if ($result.cleanup_error) { break }
}
$afterCopy = (Get-FileHash -LiteralPath $copy.FullName -Algorithm SHA256).Hash
$afterSource = (Get-FileHash -LiteralPath $pending -Algorithm SHA256).Hash
$report = [ordered]@{
    status = if ($results.Count -eq @($arms).Count -and @($results | Where-Object { $_.status -eq 'blocked' -or $_.cleanup_error }).Count -eq 0) {
        'completed'
    } else { 'diagnostic_incomplete' }
    inventor_build = $app.SoftwareVersion.BuildIdentifier
    checkpoint_modules = $CheckpointModules
    checkpoint_sha256 = $digest
    pilot_bytes_unchanged = $afterCopy -ceq $digest
    unpublished_source_bytes_unchanged = $afterSource -ceq $digest
    scope = 'Same unopened copy and placement inputs for both arms, no save. Timed placement phases and one native update; OS file cache not reset.'
    prefix_audit = 'First and last checkpoint modules by native source, grounding and full transform.'
    arms = $results.ToArray()
}
if (-not $report.pilot_bytes_unchanged -or -not $report.unpublished_source_bytes_unchanged) {
    $report.status = 'source_bytes_changed'
}
$json = $report | ConvertTo-Json -Depth 12
if ($ReportFile) { [IO.File]::WriteAllText([IO.Path]::GetFullPath($ReportFile), $json, [Text.UTF8Encoding]::new($false)) }
$json
if ($report.status -ne 'completed') { exit 2 }

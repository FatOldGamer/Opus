[CmdletBinding()]
param(
    [ValidateSet('plan', 'build', 'run', 'probe-express')]
    [string]$Action = 'plan',
    [ValidateSet('small', 'medium', 'large')]
    [string]$Size = 'small',
    [string]$Fixture,
    [string]$ReportFile,
    [string]$ProgressLog,
    [ValidateRange(1, 10000)]
    [int]$Trials = 60,
    [switch]$SkipWarmup,
    [switch]$AllowFullCalibration,
    [switch]$VisibleBuild,
    [switch]$ResumeParts,
    [switch]$ResumeBuild,
    [string]$PrototypeFixture,
    [ValidateSet('parts', 'modules', 'top')]
    [string]$BuildThrough = 'top',
    [ValidateRange(0, 50000)]
    [int]$MaxNativeWrites = 0,
    [ValidateRange(1, 500)]
    [int]$NativeCleanupEvery = 16,
    [ValidateRange(0, 5000)]
    [int]$TopCheckpointEvery = 1000,
    [ValidateRange(0, 5000)]
    [int]$TopBatchSize = 0,
    [ValidateSet('selective', 'promote')]
    [string]$ExpressEdit = 'selective',
    [switch]$ScopedAudit,
    [switch]$AuditTopIsolation,
    [switch]$AllowComFactory
)

# Windows PowerShell 5.1 STA. Use an active licensed Inventor desktop session.
# plan is offline. build takes a new directory. run never saves any document.
# TopBatchSize 0 uses direct placement; positive values cap native promotion batches.
# See AssemblyJointDefinition.LinearPosition, Documents.OpenWithOptions, and
# AssemblyDocument.IsOpenExpress in the Autodesk Inventor API documentation.
$ErrorActionPreference = 'Stop'
$PartDocument = 12290
$AssemblyDocument = 12291
$Cut = 20482
$Join = 20481
$Positive = 20993
$SlideJoint = 102403
$StartPointIntent = 57857
$MillimeterLength = 11269
$VeryHighMassAccuracy = 24580
$Tolerance = 0.000001 # millimeters, as registered in the common contract
$VolumeTolerance = 0.00001 # cubic millimeters
$FixtureHash = 'eebc7e4021465149fa8613620a119afdd1a5a802cbc567f0c5e7db47999cdc22'
$Kinds = [ordered]@{
    base   = @(200, 120, 12, 1)
    rail   = @(160, 10, 10, 2)
    sled   = @(40, 80, 10, 1)
    spacer = @(8, 8, 8, 2)
    bolt   = @(5, 5, 6, 4)
}
$Roles = [ordered]@{
    base       = @('base',   0,   0,   0)
    'rail-1'   = @('rail',   20,  20,  12)
    'rail-2'   = @('rail',   20,  90,  12)
    sled       = @('sled',   45,  20,  22)
    'spacer-1' = @('spacer', 8,   40,  12)
    'spacer-2' = @('spacer', 184, 72,  12)
    'bolt-1'   = @('bolt',   8,   8,   12)
    'bolt-2'   = @('bolt',   192, 8,   12)
    'bolt-3'   = @('bolt',   8,   112, 12)
    'bolt-4'   = @('bolt',   192, 112, 12)
}
$ModuleCount, $DefinitionCount = switch ($Size) {
    'small' { 10, 20 }
    'medium' { 500, 500 }
    'large' { 5000, 5000 }
}
$Columns = [int][Math]::Ceiling([Math]::Sqrt($ModuleCount))
$PartsByKind = @{}
$Parts = [Collections.Generic.List[object]]::new()
foreach ($kind in $Kinds.Keys) { $PartsByKind[$kind] = [Collections.Generic.List[object]]::new() }
while ($Parts.Count -lt $DefinitionCount) {
    foreach ($kind in $Kinds.Keys) {
        if ($Parts.Count -ge $DefinitionCount) { break }
        $variants = $PartsByKind[$kind]
        if ($variants.Count -ge $ModuleCount * $Kinds[$kind][3]) { continue }
        $variant = [ordered]@{
            kind = $kind
            id = '{0}:{1:0000}' -f $kind, $variants.Count
            file = 'parts/{0}-{1:0000}.ipt' -f $kind, $variants.Count
            bore_radius_mm = 0.4 + 0.5 * $Parts.Count / $DefinitionCount
        }
        $variants.Add($variant)
        $Parts.Add($variant)
    }
}

function Write-ProgressNote([string]$Message) {
    if ($ProgressLog) {
        $line = '{0:o} {1}{2}' -f [DateTime]::UtcNow, $Message, [Environment]::NewLine
        [IO.File]::AppendAllText([IO.Path]::GetFullPath($ProgressLog), $line)
    }
}

function Get-ModuleId([int]$Index) { 'm{0:00000}' -f $Index }

function Get-MillimeterExpression([double]$Value) {
    return $Value.ToString('0.###############', [Globalization.CultureInfo]::InvariantCulture) + ' mm'
}

function Get-ModuleOrigin([int]$Index) {
    return @((500 * ($Index % $Columns)), (500 * [Math]::Floor($Index / $Columns)), 0)
}

function Get-Layout {
    $counts = @{}
    foreach ($kind in $Kinds.Keys) { $counts[$kind] = 0 }
    for ($index = 0; $index -lt $ModuleCount; $index++) {
        $id = Get-ModuleId $index
        $items = foreach ($role in $Roles.GetEnumerator()) {
            $kind, $x, $y, $z = $role.Value
            $variants = $PartsByKind[$kind]
            $part = $variants[$counts[$kind] % $variants.Count]
            $counts[$kind]++
            [ordered]@{ role = $role.Key; definition = $part; translation_mm = @($x, $y, $z) }
        }
        [ordered]@{ id = $id; file = "modules/$id.iam"; translation_mm = @(Get-ModuleOrigin $index); items = @($items) }
    }
}

function New-Plan {
    $consumers = [Collections.Generic.List[string]]::new()
    $used = [Collections.Generic.HashSet[string]]::new()
    $first = $null
    foreach ($module in (Get-Layout)) {
        if ($null -eq $first) { $first = $module }
        $hasBolt = $false
        foreach ($item in $module.items) {
            [void]$used.Add($item.definition.id)
            if ($item.definition.id -eq 'bolt:0000') { $hasBolt = $true }
        }
        if ($hasBolt) { $consumers.Add($module.id) }
    }
    if ($used.Count -ne $DefinitionCount) { throw 'Not all defined parts are referenced.' }
    $sled = $PartsByKind['sled'][0]
    [ordered]@{
        adapter = 'opus-inventor-assembly-v1'
        registered_task = if ($Size -eq 'large') { 'assembly-50k-first-exact-edit' } else { $null }
        spec_sha256 = if ($Size -eq 'large') { $FixtureHash } else { $null }
        size = $Size
        assembly = 'assembly.iam'
        modules = $ModuleCount
        occurrences = $ModuleCount * $Roles.Count
        unique_definitions = $used.Count
        grid_columns = $Columns
        module_file_pattern = 'modules/mNNNNN.iam'
        first_module = $first
        target = $sled
        expected_target_volume_mm3 = 32000 - 10 * [Math]::PI * [Math]::Pow($sled.bore_radius_mm, 2)
        shared_bolt = $PartsByKind['bolt'][0]
        shared_bolt_modules = $consumers.ToArray()
        timing_scope = 'Express open outside timer; native edit, update and exact target solid access inside timer. Bounds and mass validation follow.'
        topology = 'One grounded module assembly per uncoupled island; fixed leaves grounded relative to the module; sled has a native slide joint to its base.'
        express_evidence = 'Hidden Express, target absent or initialized-only with Document.Open=false, unchanged LoadedCount during the probe, and no exact API access before timing.'
    }
}

function Attach-Inventor {
    try {
        return [Runtime.InteropServices.Marshal]::GetActiveObject('Inventor.Application')
    } catch {
        if ($AllowComFactory) { return (New-Object -ComObject Inventor.Application) }
        throw 'No live Inventor running object found in this desktop session. Use the same activated COM route as the native plate adapter.'
    }
}

function Get-FixtureDocuments($App, [string]$Root) {
    $prefix = $Root.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    foreach ($document in $App.Documents) {
        if ([string]$document.FullFileName -and
            $document.FullFileName.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
            $document
        }
    }
}

function Close-FixtureDocuments($App, [string]$Root) {
    # The script rejects any pre-existing documents in this directory before opening the fixture.
    $documents = @(Get-FixtureDocuments $App $Root | Sort-Object -Property DocumentType -Descending)
    foreach ($document in $documents) {
        if ([bool]$document.Open) { Close-OwnedBuildDocument $document }
    }
}

function Close-OwnedBuildDocument($Document) {
    # Only documents created/opened by the build inside its fixture scope enter this helper.
    $Document.Close($true)
    if ([Runtime.InteropServices.Marshal]::IsComObject($Document)) {
        [void][Runtime.InteropServices.Marshal]::ReleaseComObject($Document)
    }
}

function Sync-FixtureResources($App, [string]$Root, [string]$Stage, [int]$Completed) {
    Close-FixtureDocuments $App $Root
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()
    $documents = $App.Documents
    $processes = @(Get-Process -Name Inventor -ErrorAction SilentlyContinue)
    $memory = if ($processes.Count -eq 1) {
        $process = $processes[0]
        ' Inventor PID {0}, private MiB {1:N0}, working MiB {2:N0}, handles {3}.' -f
            $process.Id, ($process.PrivateMemorySize64 / 1MB), ($process.WorkingSet64 / 1MB), $process.HandleCount
    } else { '' }
    Write-ProgressNote "Resource checkpoint $Stage $Completed, application documents $($documents.Count), loaded $($documents.LoadedCount).$memory"
}

function Register-NativeWork($App, [string]$Root, $Budget, [string]$Stage, [int]$Completed, [bool]$Wrote) {
    $Budget.documents_since_cleanup++
    if ($Wrote) { $Budget.writes++ }
    $reachedLimit = $MaxNativeWrites -gt 0 -and $Budget.writes -ge $MaxNativeWrites
    if ($reachedLimit -or $Budget.documents_since_cleanup -ge $NativeCleanupEvery) {
        Sync-FixtureResources $App $Root $Stage $Completed
        $Budget.documents_since_cleanup = 0
    }
    return $reachedLimit
}

function New-Matrix($Geometry, $Translation) {
    $matrix = $Geometry.CreateMatrix()
    $matrix.SetTranslation($Geometry.CreateVector($Translation[0] / 10, $Translation[1] / 10, $Translation[2] / 10))
    return $matrix
}

function Add-AxisLine($Sketch, $Geometry, [double]$X, [double]$Y, [double]$Z) {
    $start = $Sketch.ModelToSketchSpace($Geometry.CreatePoint($X, $Y, $Z))
    $end = $Sketch.ModelToSketchSpace($Geometry.CreatePoint(($X + 1), $Y, $Z))
    $line = $Sketch.SketchLines.AddByTwoPoints($start, $end)
    [void]$Sketch.GeometricConstraints.AddGround($line)
}

function New-Part($App, $Geometry, $Part, [string]$Template, [string]$Root, [bool]$UsePrototype = $false) {
    $doc = $App.Documents.Add($PartDocument, $Template, $false)
    $sourceError = $null
    try {
        $doc.UnitsOfMeasure.LengthUnits = $MillimeterLength
        $def = $doc.ComponentDefinition
        if ($UsePrototype) {
            if ($doc.ReferencedDocumentDescriptors.Count -ne 0) { throw 'A part template must create an independent document.' }
            $def.Parameters.UserParameters.Item('BoreRadius').Expression = Get-MillimeterExpression $Part.bore_radius_mm
        } else {
        $xy = $def.WorkPlanes.Item(3)
        $spec = $Kinds[$Part.kind]
        $length = $spec[0] / 10
        $depth = $spec[1] / 10
        $stock = $def.Sketches.Add($xy, $false)
        if ($Part.kind -eq 'bolt') {
            [void]$stock.SketchCircles.AddByCenterRadius($stock.ModelToSketchSpace($Geometry.CreatePoint(0, 0, 0)), 0.25)
            $cx = $cy = 0.0
        } else {
            [void]$stock.SketchLines.AddAsTwoPointRectangle(
                $stock.ModelToSketchSpace($Geometry.CreatePoint(0, 0, 0)),
                $stock.ModelToSketchSpace($Geometry.CreatePoint($length, $depth, 0)))
            $cx, $cy = ($length / 2), ($depth / 2)
        }
        $extrudes = $def.Features.ExtrudeFeatures
        $extrusion = $extrudes.CreateExtrudeDefinition($stock.Profiles.AddForSolid(), $Join)
        [void]$extrusion.SetDistanceExtent((Get-MillimeterExpression $spec[2]), $Positive)
        [void]$extrudes.Add($extrusion)

        $radius = $Part.bore_radius_mm / 10
        [void]$def.Parameters.UserParameters.AddByExpression(
            'BoreRadius', (Get-MillimeterExpression $Part.bore_radius_mm), 'mm')
        $hole = $def.Sketches.Add($xy, $false)
        $center = $hole.ModelToSketchSpace($Geometry.CreatePoint($cx, $cy, 0))
        $label = $hole.ModelToSketchSpace($Geometry.CreatePoint(($cx + 0.2), ($cy + 0.2), 0))
        $circle = $hole.SketchCircles.AddByCenterRadius($center, $radius)
        [void]$hole.GeometricConstraints.AddGround($circle.CenterSketchPoint)
        $dimension = $hole.DimensionConstraints.AddRadius($circle, $label, $false)
        $dimension.Parameter.Expression = 'BoreRadius'
        $cutDefinition = $extrudes.CreateExtrudeDefinition($hole.Profiles.AddForSolid(), $Cut)
        [void]$cutDefinition.SetThroughAllExtent($Positive)
        [void]$extrudes.Add($cutDefinition)

        if ($Part.kind -in @('base', 'sled')) {
            # The base anchor's nominal joint origin is (40,20,22) mm; the sled anchor is local zero.
            if ($Part.kind -eq 'base') {
                $plane = $def.WorkPlanes.AddByPlaneAndOffset($xy, '22 mm', $true)
                $axis = $def.Sketches.Add($plane, $false)
                Add-AxisLine $axis $Geometry 4 2 2.2
            } else {
                $axis = $def.Sketches.Add($xy, $false)
                Add-AxisLine $axis $Geometry 0 0 0
            }
            $axis.Name = 'OpusSlideAxis'
            $axis.Visible = $false
        }
        }
        if (-not $doc.Update2($false) -or $def.SurfaceBodies.Count -ne 1) {
            throw "Part did not produce one current body: $($Part.id)"
        }
        Assert-PartGeometry $def $Part
        $doc.SaveAs((Join-Path $Root $Part.file), $false)
        return [string]$doc.InternalName
    } catch {
        $sourceError = $_
        Write-ProgressNote "Native part $($Part.id) failed at line $($_.InvocationInfo.ScriptLineNumber) $($_.Exception.Message)"
        throw
    } finally {
        try { Close-OwnedBuildDocument $doc }
        catch {
            if ($null -eq $sourceError) { throw }
            Write-ProgressNote "Native part cleanup also failed: $($_.Exception.Message)"
        }
    }
}

function Get-AxisIntent($ModuleDef, $Occurrence) {
    $axis = $Occurrence.Definition.Sketches.Item('OpusSlideAxis').SketchLines.Item(1)
    # Windows PowerShell's COM binder needs a non-null initial value for output VARIANTs.
    [object]$proxy = $axis
    [void]$Occurrence.CreateGeometryProxy($axis, [ref]$proxy)
    if ($null -eq $proxy -or [Object]::ReferenceEquals($axis, $proxy)) { throw 'No native SketchLineProxy for slide origin.' }
    return $ModuleDef.CreateGeometryIntent($proxy, $StartPointIntent)
}

function Get-Translation($Occurrence) {
    $matrix = $Occurrence.Transformation
    for ($row = 1; $row -le 3; $row++) {
        for ($column = 1; $column -le 3; $column++) {
            $expected = if ($row -eq $column) { 1.0 } else { 0.0 }
            if ([Math]::Abs($matrix.Cell($row, $column) - $expected) -gt 1e-9) {
                throw "Unexpected rotation of $($Occurrence.Name); this fixture uses X-axis translation only."
            }
        }
    }
    $point = $matrix.Translation
    return @(([double]$point.X * 10), ([double]$point.Y * 10), ([double]$point.Z * 10))
}

function Assert-Vector($Actual, $Expected, [string]$Label) {
    for ($index = 0; $index -lt $Expected.Count; $index++) {
        if ([Math]::Abs($Actual[$index] - $Expected[$index]) -gt $Tolerance) {
            throw "$Label wanted [$Expected] but observed [$Actual]."
        }
    }
}

function Set-SlidePosition($Joint, [double]$SignedPositionMm) {
    $definition = $Joint.Definition.Copy()
    # With an inch template, a numeric VARIANT for 7 mm produced 0.275591 in = 7.0000114 mm.
    $definition.LinearPosition = Get-MillimeterExpression $SignedPositionMm
    $Joint.Definition = $definition
}

function Add-NativeSlider($Document, $ModuleDef, $Sled, $Base) {
    $originOne = Get-AxisIntent $ModuleDef $Sled
    $originTwo = Get-AxisIntent $ModuleDef $Base
    $definition = $ModuleDef.Joints.CreateAssemblyJointDefinition($SlideJoint, $originOne, $originTwo)
    $definition.LinearPosition = '5 mm'
    $joint = $ModuleDef.Joints.Add($definition)
    $joint.Name = 'OpusSlide'
    if (-not $Document.Update2($false)) { throw 'Update2(false) rejected the baseline.' }
    Assert-Vector @(Get-Translation $Sled) @(45, 20, 22) 'Native slide at 5 mm'
    $limitsError = ''
    try {
        $settings = $joint.Definition.Copy()
        $settings.LinearPosition = '5 mm'
        $settings.HasLinearPositionStartLimit = $true
        $settings.HasLinearPositionEndLimit = $true
        # These two integral bounds are in database centimetres.
        $settings.LinearPositionStartLimit = 0.0
        $settings.LinearPositionEndLimit = 10.0
        $joint.Definition = $settings
        if (-not $Document.Update2($false)) { throw 'Native solve rejected the joint limits.' }
        Assert-Vector @(Get-Translation $Sled) @(45, 20, 22) 'Native slide at 5 mm with limits'
        $stored = $joint.Definition
        if (-not ($stored.HasLinearPositionStartLimit -and $stored.HasLinearPositionEndLimit)) {
            throw 'Both native slide limits must be stored.'
        }
    } catch {
        $limitsError = "Limits at line $($_.InvocationInfo.ScriptLineNumber) $($_.Exception.Message)"
        if ($Size -eq 'large') { throw $limitsError }
        Write-ProgressNote $limitsError
        Set-SlidePosition $joint 5
        if (-not $Document.Update2($false)) { throw 'Native baseline restore failed.' }
        Assert-Vector @(Get-Translation $Sled) @(45, 20, 22) 'Restored native baseline'
    }
    return @{ sign = 1; limits_error = $limitsError }
}

function New-Module($App, $Geometry, $Module, [string]$Template, [string]$Root) {
    $doc = $App.Documents.Add($AssemblyDocument, $Template, $false)
    try {
        $doc.UnitsOfMeasure.LengthUnits = $MillimeterLength
        $def = $doc.ComponentDefinition
        $placed = @{}
        foreach ($item in $Module.items) {
            $matrix = New-Matrix $Geometry $item.translation_mm
            $occ = $def.Occurrences.Add((Join-Path $Root $item.definition.file), $matrix)
            $occ.Name = $item.role
            $occ.Grounded = $item.role -ne 'sled'
            $placed[$item.role] = $occ
        }
        $jointInfo = Add-NativeSlider $doc $def $placed['sled'] $placed['base']
        foreach ($item in $Module.items) {
            Assert-Vector @(Get-Translation $placed[$item.role]) $item.translation_mm "$($Module.id):$($item.role)"
        }
        $doc.SaveAs((Join-Path $Root $Module.file), $false)
        $jointInfo.identity = [string]$doc.InternalName
        return $jointInfo
    } finally { Close-OwnedBuildDocument $doc }
}

function Write-NewJson([string]$Path, $Data) {
    $pending = "$Path.$([Guid]::NewGuid().ToString('N')).tmp"
    [IO.File]::WriteAllText($pending, ($Data | ConvertTo-Json -Depth 5), [Text.UTF8Encoding]::new($false))
    [IO.File]::Move($pending, $Path)
}

function Get-ReceiptPath([string]$Root, [string]$Relative) {
    return Join-Path (Join-Path $Root 'state') ([IO.Path]::ChangeExtension($Relative, '.json'))
}

function Read-BuildReceipt([string]$Root, [string]$Relative) {
    $receipt = Get-ReceiptPath $Root $Relative
    if (-not (Test-Path -LiteralPath $receipt -PathType Leaf)) { return $null }
    $data = Get-Content -LiteralPath $receipt -Raw | ConvertFrom-Json
    $path = Join-Path $Root $Relative
    if ($data.file -cne $Relative -or -not (Test-Path -LiteralPath $path -PathType Leaf) -or
        $data.sha256 -cne (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash) {
        throw "Saved native file differs from its receipt: $Relative."
    }
    return $data
}

function Save-BuildReceipt([string]$Root, [string]$Relative, $Data) {
    $Data.file = $Relative
    $Data.sha256 = (Get-FileHash -LiteralPath (Join-Path $Root $Relative) -Algorithm SHA256).Hash
    Write-NewJson (Get-ReceiptPath $Root $Relative) $Data
}

function Assert-UniqueIdentity($Seen, [string]$Identity, [string]$Relative) {
    $guid = [Guid]::Empty
    if (-not [Guid]::TryParse($Identity, [ref]$guid) -or $guid -eq [Guid]::Empty -or -not $Seen.Add($guid)) {
        throw "Native document identity missing or repeated: $Relative."
    }
}

function Get-ModuleReceipt($App, [string]$Root, $Module) {
    $doc = $App.Documents.Open((Join-Path $Root $Module.file), $false)
    try {
        $def = $doc.ComponentDefinition
        if ($def.Occurrences.Count -ne $Roles.Count -or $def.Joints.Count -ne 1) {
            throw "Recovered module has unexpected structure: $($Module.id)."
        }
        foreach ($item in $Module.items) {
            $occ = $def.Occurrences.ItemByName($item.role)
            $path = $occ.ReferencedDocumentDescriptor.ReferencedFileDescriptor.FullFileName
            if ($path -ine (Join-Path $Root $item.definition.file) -or [bool]$occ.Grounded -ne ($item.role -ne 'sled')) {
                throw "Recovered module has a different link or grounding: $($Module.id):$($item.role)."
            }
            Assert-Vector @(Get-Translation $occ) $item.translation_mm "$($Module.id):$($item.role)"
        }
        $joint = $def.Joints.Item(1)
        $jointDef = $joint.Definition
        if ($jointDef.JointType -ne $SlideJoint -or $joint.OccurrenceOne.Name -ne 'sled' -or $joint.OccurrenceTwo.Name -ne 'base') {
            throw "Recovered module has a different native slider: $($Module.id)."
        }
        $limitError = if ($jointDef.HasLinearPositionStartLimit -and $jointDef.HasLinearPositionEndLimit) { '' } else { 'Native limits missing' }
        return @{ identity = [string]$doc.InternalName; sign = 1; limits_error = $limitError }
    } finally { Close-OwnedBuildDocument $doc }
}

function Assert-TopOccurrence($Occurrence, [string]$Root, $Module) {
    $path = $Occurrence.ReferencedDocumentDescriptor.ReferencedFileDescriptor.FullFileName
    if ($Occurrence.Name -cne $Module.id -or -not $Occurrence.Grounded -or $path -ine (Join-Path $Root $Module.file)) {
        throw "Wrong direct link, name or grounding in top assembly: $($Module.id)."
    }
    Assert-Vector @(Get-Translation $Occurrence) $Module.translation_mm $Module.id
}

function Get-TopAppendCount([int]$Completed, [int]$Total, [int]$UsedWrites) {
    $count = [Math]::Min([Math]::Max(1, $TopBatchSize), $Total - $Completed)
    if ($TopCheckpointEvery -gt 0) {
        $count = [Math]::Min($count, $TopCheckpointEvery - ($Completed % $TopCheckpointEvery))
    }
    if ($MaxNativeWrites -gt 0) {
        $count = [Math]::Min($count, $MaxNativeWrites - $UsedWrites)
    }
    if ($count -lt 1) { throw 'No native writes remain for the next top placement.' }
    return $count
}

function Add-TopModulesByPromotion($App, $Top, $Batch, $Geometry, [string]$Root, $Modules) {
    $definition = $Top.ComponentDefinition
    $occurrences = $definition.Occurrences
    $existing = $occurrences.Count
    $staging = $Batch.ComponentDefinition
    $anchors = $App.TransientObjects.CreateObjectCollection()
    foreach ($module in $Modules) {
        $matrix = New-Matrix $Geometry $module.translation_mm
        $occurrence = $staging.Occurrences.Add((Join-Path $Root $module.file), $matrix)
        $occurrence.Name = $module.id
        [void]$anchors.Add($occurrence)
    }
    $staging.SetOccurrencesProperty($anchors, 'Grounded', $true)
    if (-not $Batch.Update2($false)) { throw 'The temporary promotion assembly did not update.' }

    $wrapperName = 'OpusTemporaryPromotionBatch'
    $wrapper = $occurrences.AddByComponentDefinition($staging, $Geometry.CreateMatrix())
    $wrapper.Name = $wrapperName
    $wrapper.Grounded = $true
    $children = $wrapper.SubOccurrences
    if ($occurrences.Count -ne ($existing + 1) -or $children.Count -ne $Modules.Count) {
        throw 'The temporary promotion assembly has unexpected direct children.'
    }
    $first = $children.Item(1)
    $last = $children.Item($Modules.Count)
    if ($first.Name -cne $Modules[0].id -or $last.Name -cne $Modules[-1].id) {
        throw 'The native promotion range has different endpoints.'
    }
    $pane = $Top.BrowserPanes.Item('Model')
    $pane.Reorder($pane.GetBrowserNodeFromObject($wrapper), $true,
                  $pane.GetBrowserNodeFromObject($first), $pane.GetBrowserNodeFromObject($last))

    $expected = $existing + $Modules.Count
    $unanchored = $App.TransientObjects.CreateObjectCollection()
    foreach ($module in $Modules) {
        $occurrence = $occurrences.ItemByName($module.id)
        if (-not $occurrence.Grounded) { [void]$unanchored.Add($occurrence) }
    }
    if ($unanchored.Count -gt 0) { $definition.SetOccurrencesProperty($unanchored, 'Grounded', $true) }
    if ($occurrences.Count -eq ($expected + 1)) {
        $remaining = $occurrences.ItemByName($wrapperName)
        if ($remaining.SubOccurrences.Count -ne 0) { throw 'Promotion left native modules under the temporary occurrence.' }
        $remaining.Delete()
    }
    if (-not $Top.Update2($false) -or $Top.RequiresUpdate) { throw 'The promoted top assembly did not update.' }
    if ($occurrences.Count -ne $expected -or $Top.ReferencedDocumentDescriptors.Count -ne $expected) {
        throw 'The promoted top assembly has unexpected direct occurrences or source links.'
    }
    foreach ($module in $Modules) {
        Assert-TopOccurrence $occurrences.ItemByName($module.id) $Root $module
    }
}

function Build-Top($App, $Geometry, [string]$AssemblyTemplate, [string]$Root, $Layout, $Plan, $Budget) {
    $pending = Join-Path $Root 'assembly.in-progress.iam'
    $published = Join-Path $Root $Plan.assembly
    $path = if (Test-Path -LiteralPath $published -PathType Leaf) { $published } else { $pending }
    $saved = Test-Path -LiteralPath $path -PathType Leaf
    if ($saved -and -not $ResumeBuild) { throw 'An existing top assembly requires -ResumeBuild.' }
    $top = if ($saved) {
        $options = $App.TransientObjects.CreateNameValueMap()
        $options.Add('ExpressModeBehavior', 'OpenFull')
        $App.Documents.OpenWithOptions($path, $options, $VisibleBuild.IsPresent)
    } else {
        $App.Documents.Add($AssemblyDocument, $AssemblyTemplate, $VisibleBuild.IsPresent)
    }
    $paused = $false
    $completed = 0
    $batch = $null
    $buildError = $null
    try {
        if (-not $saved) { $top.UnitsOfMeasure.LengthUnits = $MillimeterLength }
        $occurrences = $top.ComponentDefinition.Occurrences
        $existing = $occurrences.Count
        if ($existing -gt $Layout.Count -or ($path -eq $published -and $existing -ne $Layout.Count)) {
            throw 'Unexpected module count in top assembly checkpoint.'
        }
        for ($index = 0; $index -lt $existing; $index++) {
            $module = $Layout[$index]
            Assert-TopOccurrence $occurrences.ItemByName($module.id) $Root $module
        }
        $completed = $existing
        $lastSaved = $existing
        while ($completed -lt $Layout.Count) {
            $count = Get-TopAppendCount $completed $Layout.Count $Budget.writes
            if ($count -gt 1) {
                $last = $completed + $count - 1
                Write-ProgressNote "Promote native top modules $($Layout[$completed].id) through $($Layout[$last].id)"
                $batch = $App.Documents.Add($AssemblyDocument, $AssemblyTemplate, $false)
                Add-TopModulesByPromotion $App $top $batch $Geometry $Root $Layout[$completed..$last]
                if ($batch.Open) { Close-OwnedBuildDocument $batch }
                $batch = $null
            } else {
                $module = $Layout[$completed]
                $matrix = New-Matrix $Geometry $module.translation_mm
                $occ = $occurrences.Add((Join-Path $Root $module.file), $matrix)
                $occ.Name = $module.id
                $occ.Grounded = $true
                Assert-TopOccurrence $occ $Root $module
            }
            $completed += $count
            $Budget.writes += $count
            if ($count -gt 1 -or $completed % 100 -eq 0 -or $completed -eq $Layout.Count) {
                Write-ProgressNote "Top inserted $completed/$($Layout.Count) modules"
            }
            $saveCheckpoint = $TopCheckpointEvery -gt 0 -and $completed % $TopCheckpointEvery -eq 0
            $paused = $MaxNativeWrites -gt 0 -and $Budget.writes -ge $MaxNativeWrites -and $completed -lt $Layout.Count
            if ($saveCheckpoint -or $paused -or ($completed -eq $Layout.Count -and $completed -gt $lastSaved)) {
                if (($count -eq 1 -or $top.RequiresUpdate) -and -not $top.Update2($false)) {
                    throw 'Top assembly Update2(false) failed.'
                }
                if ($saved) { $top.Save2($false) } else { $top.SaveAs($path, $false); $saved = $true }
                $lastSaved = $completed
                Write-ProgressNote "Saved top checkpoint $completed/$($Layout.Count)"
            }
            if ($paused) { break }
        }
        if (-not $saved -or $lastSaved -ne $completed -or $occurrences.Count -ne $completed) {
            throw 'The saved top assembly does not match the verified module count.'
        }
        $identity = [string]$top.InternalName
    } catch {
        $buildError = $_
        throw
    } finally {
        try { Close-OwnedBuildDocument $top }
        catch {
            if ($null -eq $buildError) { throw }
            Write-ProgressNote "Top assembly cleanup also failed: $($_.Exception.Message)"
        } finally {
            if ($null -ne $batch) {
                try { if ($batch.Open) { Close-OwnedBuildDocument $batch } }
                catch {
                    if ($null -eq $buildError) { throw }
                    Write-ProgressNote "Unsaved promotion assembly cleanup also failed: $($_.Exception.Message)"
                }
            }
        }
    }
    if (-not $paused -and $path -ne $published) { [IO.File]::Move($path, $published) }
    return @{ identity = $identity; paused = $paused; placements = $completed }
}

function Build-Fixture($App, [string]$Root, $Plan) {
    if ($ResumeBuild -and $ResumeParts) { throw 'Use only one resume mode.' }
    $state = Join-Path $Root 'state'
    $header = Join-Path $state 'build.json'
    $buildId = $App.SoftwareVersion.BuildIdentifier
    if ($ResumeBuild) {
        if (-not (Test-Path -LiteralPath $header -PathType Leaf)) { throw 'No staged build header found.' }
        $stored = Get-Content -LiteralPath $header -Raw | ConvertFrom-Json
        if ($stored.schema -ne $Plan.adapter -or $stored.size -ne $Size -or $stored.spec_sha256 -ne $Plan.spec_sha256 -or
            $stored.inventor_build -ne $buildId) {
            throw 'Staged build is bound to a different benchmark or Inventor build.'
        }
        $completed = Join-Path $Root 'fixture.json'
        if (Test-Path -LiteralPath $completed -PathType Leaf) {
            $metadata = Get-Content -LiteralPath $completed -Raw | ConvertFrom-Json
            if ($metadata.top_sha256 -cne (Get-FileHash -LiteralPath (Join-Path $Root $Plan.assembly) -Algorithm SHA256).Hash) {
                throw 'Completed top assembly changed after publication.'
            }
            return $metadata
        }
    } elseif ($ResumeParts) {
        if ((Test-Path -LiteralPath (Join-Path $Root $Plan.assembly)) -or
            @(Get-ChildItem -LiteralPath (Join-Path $Root 'modules') -Filter '*.iam' -File).Count -ne 0 -or
            @(Get-ChildItem -LiteralPath (Join-Path $Root 'parts') -Filter '*.ipt' -File).Count -ne $DefinitionCount) {
            throw 'Resume requires every part and no existing module or top-level assembly files.'
        }
        foreach ($part in $Parts) {
            if (-not (Test-Path -LiteralPath (Join-Path $Root $part.file) -PathType Leaf)) {
                throw "Resume is missing $($part.file)."
            }
        }
    } else {
        if (Test-Path -LiteralPath $Root) { throw 'Use a new fixture directory; existing files are never overwritten.' }
        [void](New-Item -ItemType Directory -Path (Join-Path $Root 'parts'))
        [void](New-Item -ItemType Directory -Path (Join-Path $Root 'modules'))
    }
    if (-not $ResumeBuild) {
        [void](New-Item -ItemType Directory -Path (Join-Path $state 'parts'))
        [void](New-Item -ItemType Directory -Path (Join-Path $state 'modules'))
        Write-NewJson $header @{ schema = $Plan.adapter; size = $Size; spec_sha256 = $Plan.spec_sha256; inventor_build = $buildId }
    }
    $layout = @(Get-Layout)
    $geometry = $App.TransientGeometry
    $partTemplate = $App.FileManager.GetTemplateFile($PartDocument)
    $assemblyTemplate = $App.FileManager.GetTemplateFile($AssemblyDocument)
    $budget = @{ writes = 0; documents_since_cleanup = 0 }
    $partIds = [Collections.Generic.HashSet[Guid]]::new()
    $prototypePaths = @{}
    if ($PrototypeFixture) {
        $prototypeRoot = [IO.Path]::GetFullPath($PrototypeFixture)
        foreach ($kind in $Kinds.Keys) {
            $prototypePath = Join-Path $prototypeRoot "parts/$kind-0000.ipt"
            if (-not (Test-Path -LiteralPath $prototypePath -PathType Leaf)) {
                throw "Native editable prototype missing: $kind."
            }
            $prototype = $App.Documents.Open($prototypePath, $false)
            try { Assert-UniqueIdentity $partIds ([string]$prototype.InternalName) "$kind prototype" }
            finally { Close-OwnedBuildDocument $prototype }
            $prototypePaths[$kind] = $prototypePath
        }
    }
    $partClock = [Diagnostics.Stopwatch]::StartNew()
    $index = 0
    foreach ($part in $Parts) {
        if ($Size -eq 'small' -or $index % 100 -eq 0) { Write-ProgressNote "Verify or build part $($part.id) [$index/$DefinitionCount]" }
        $receipt = Read-BuildReceipt $Root $part.file
        $worked = $null -eq $receipt
        $wrote = $false
        if ($null -eq $receipt) {
            $targetPath = Join-Path $Root $part.file
            if (Test-Path -LiteralPath $targetPath -PathType Leaf) {
                $document = $App.Documents.Open($targetPath, $false)
                try {
                    Assert-PartGeometry $document.ComponentDefinition $part
                    $identity = [string]$document.InternalName
                } finally { Close-OwnedBuildDocument $document }
            } else {
                $usePrototype = $prototypePaths.ContainsKey($part.kind)
                $template = if ($usePrototype) { $prototypePaths[$part.kind] } else { $partTemplate }
                $identity = New-Part $App $geometry $part $template $Root $usePrototype
                $wrote = $true
            }
            Assert-UniqueIdentity $partIds $identity $part.file
            Save-BuildReceipt $Root $part.file @{ identity = $identity }
        } else {
            Assert-UniqueIdentity $partIds $receipt.identity $part.file
        }
        $index++
        if ($worked -and (Register-NativeWork $App $Root $budget 'parts' $index $wrote)) {
            $partClock.Stop()
            Write-ProgressNote "Paused after durable part $index/$DefinitionCount and $($budget.writes) native writes"
            return [ordered]@{
                status = 'paused'; stage = 'parts'; verified_parts = $index
                native_writes = $budget.writes; part_build_ms = $partClock.Elapsed.TotalMilliseconds
            }
        }
    }
    $partClock.Stop()
    if ($budget.documents_since_cleanup -gt 0) {
        Sync-FixtureResources $App $Root 'parts' $index
        $budget.documents_since_cleanup = 0
    }
    if ($BuildThrough -eq 'parts') {
        return [ordered]@{
            status = 'staged'
            through = 'parts'
            native_part_definitions = $DefinitionCount
            part_build_ms = $partClock.Elapsed.TotalMilliseconds
            prototype_template_count = $prototypePaths.Count
        }
    }
    $targetJoint = $null
    $modulesWithLimits = 0
    $moduleIds = [Collections.Generic.HashSet[Guid]]::new()
    $index = 0
    $moduleClock = [Diagnostics.Stopwatch]::StartNew()
    foreach ($module in $layout) {
        if ($Size -eq 'small' -or $index % 100 -eq 0) { Write-ProgressNote "Verify or build module $($module.id) [$index/$ModuleCount]" }
        $jointInfo = Read-BuildReceipt $Root $module.file
        $worked = $null -eq $jointInfo
        $wrote = $false
        if ($null -eq $jointInfo) {
            $jointInfo = if (Test-Path -LiteralPath (Join-Path $Root $module.file) -PathType Leaf) {
                Get-ModuleReceipt $App $Root $module
            } else {
                $wrote = $true
                New-Module $App $geometry $module $assemblyTemplate $Root
            }
            Assert-UniqueIdentity $moduleIds $jointInfo.identity $module.file
            Save-BuildReceipt $Root $module.file $jointInfo
        } else {
            Assert-UniqueIdentity $moduleIds $jointInfo.identity $module.file
        }
        if ($Size -eq 'large' -and $jointInfo.limits_error) { throw "Registered limits missing in $($module.id)." }
        if (-not $jointInfo.limits_error) { $modulesWithLimits++ }
        if ($module.id -eq 'm00000') { $targetJoint = $jointInfo }
        $index++
        if ($worked -and (Register-NativeWork $App $Root $budget 'modules' $index $wrote)) {
            $moduleClock.Stop()
            Write-ProgressNote "Paused after durable module $index/$ModuleCount and $($budget.writes) native writes"
            return [ordered]@{
                status = 'paused'; stage = 'modules'; verified_parts = $DefinitionCount; verified_modules = $index
                native_writes = $budget.writes; module_build_ms = $moduleClock.Elapsed.TotalMilliseconds
            }
        }
    }
    $moduleClock.Stop()
    if ($budget.documents_since_cleanup -gt 0) {
        Sync-FixtureResources $App $Root 'modules' $index
        $budget.documents_since_cleanup = 0
    }
    if ($BuildThrough -eq 'modules') {
        return [ordered]@{
            status = 'staged'
            through = 'modules'
            native_part_definitions = $DefinitionCount
            native_modules = $ModuleCount
            modules_with_native_slide_limits = $modulesWithLimits
            part_build_ms = $partClock.Elapsed.TotalMilliseconds
            module_build_ms = $moduleClock.Elapsed.TotalMilliseconds
        }
    }
    Write-ProgressNote "Build top assembly with $ModuleCount grounded modules"
    $rootClock = [Diagnostics.Stopwatch]::StartNew()
    $topResult = Build-Top $App $geometry $assemblyTemplate $Root $layout $Plan $budget
    $rootClock.Stop()
    Sync-FixtureResources $App $Root 'top' $topResult.placements
    if ($topResult.paused) {
        Write-ProgressNote "Paused after durable top checkpoint $($topResult.placements)/$ModuleCount"
        return [ordered]@{
            status = 'paused'; stage = 'top'; verified_parts = $DefinitionCount; verified_modules = $ModuleCount
            top_placements = $topResult.placements; native_writes = $budget.writes
            top_batch_size = $TopBatchSize
            root_build_ms = $rootClock.Elapsed.TotalMilliseconds
        }
    }
    Assert-UniqueIdentity $moduleIds $topResult.identity $Plan.assembly
    Write-ProgressNote 'Published top assembly'
    $meta = [ordered]@{
        schema = $Plan.adapter
        size = $Size
        spec_sha256 = $Plan.spec_sha256
        slide_sign = $targetJoint.sign
        first_slide_limits_error = $targetJoint.limits_error
        modules_with_native_slide_limits = $modulesWithLimits
        fixture_purpose = if ($modulesWithLimits -eq $ModuleCount) { 'native_joint_fixture' } else { 'drawing_discovery' }
        inventor_build = $buildId
        express_enabled = [bool]$App.AssemblyOptions.EnableAssemblyExpress
        part_build_ms = $partClock.Elapsed.TotalMilliseconds
        module_build_ms = $moduleClock.Elapsed.TotalMilliseconds
        root_build_ms = $rootClock.Elapsed.TotalMilliseconds
        top_batch_size = $TopBatchSize
        top_sha256 = (Get-FileHash -LiteralPath (Join-Path $Root $Plan.assembly) -Algorithm SHA256).Hash
    }
    Write-NewJson (Join-Path $Root 'fixture.json') $meta
    return $meta
}

function Get-ExactSolid($Def) {
    if ($def.SurfaceBodies.Count -ne 1) { throw 'Expected one exact target solid.' }
    $body = $def.SurfaceBodies.Item(1)
    if (-not $body.IsSolid) { throw 'The target body is not a solid.' }
    return $body
}

function Get-ExactBody($Def, $WorldTranslation, $Body = $null) {
    if ($null -eq $Body) { $Body = Get-ExactSolid $Def }
    $box = $body.PreciseRangeBox
    $bounds = @($box.MinPoint.X, $box.MinPoint.Y, $box.MinPoint.Z, $box.MaxPoint.X, $box.MaxPoint.Y, $box.MaxPoint.Z)
    for ($index = 0; $index -lt 6; $index++) {
        $bounds[$index] = [double]$bounds[$index] * 10 + $WorldTranslation[$index % 3]
    }
    $mass = $def.MassProperties
    $mass.Accuracy = $VeryHighMassAccuracy
    $mass.CacheResultsOnCompute = $false
    return [ordered]@{ bounds_mm = $bounds; volume_mm3 = [double]$mass.Volume * 1000 }
}

function Assert-PartGeometry($Def, $Part) {
    $spec = $Kinds[$Part.kind]
    $height = $spec[2]
    $radius = [double]$Def.Parameters.UserParameters.Item('BoreRadius').Value * 10
    Assert-Vector @($radius) @($Part.bore_radius_mm) "$($Part.id) driving bore radius"
    $boreArea = [Math]::PI * [Math]::Pow($Part.bore_radius_mm, 2)
    if ($Part.kind -eq 'bolt') {
        $expectedBox = @(-2.5, -2.5, 0, 2.5, 2.5, $height)
        $stockArea = [Math]::PI * 2.5 * 2.5
    } else {
        $expectedBox = @(0, 0, 0, $spec[0], $spec[1], $height)
        $stockArea = $spec[0] * $spec[1]
    }
    $exact = Get-ExactBody $Def @(0, 0, 0)
    Assert-Vector $exact.bounds_mm $expectedBox "$($Part.id) exact stock bounds"
    $expectedVolume = ($stockArea - $boreArea) * $height
    if ([Math]::Abs($exact.volume_mm3 - $expectedVolume) -gt $VolumeTolerance) {
        throw "Exact $($Part.id) volume wanted $expectedVolume mm3 but observed $($exact.volume_mm3) mm3."
    }
}

function Measure-Layout($Top, [string]$Root) {
    # Full native geometry/identity audit outside the timed operation.
    $def = $Top.ComponentDefinition
    if ($def.Occurrences.Count -ne $ModuleCount) { throw 'Unexpected module count.' }
    $occurrenceCount = 0
    $changed = [Collections.Generic.List[string]]::new()
    $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($module in (Get-Layout)) {
        $moduleOcc = $def.Occurrences.ItemByName($module.id)
        Assert-Vector @(Get-Translation $moduleOcc) $module.translation_mm $module.id
        $moduleDef = $moduleOcc.Definition
        if ($moduleDef.Occurrences.Count -ne $Roles.Count) { throw "Unexpected leaf count in $($module.id)." }
        if ($moduleDef.Joints.Count -ne 1 -or $moduleDef.Joints.Item(1).Definition.JointType -ne $SlideJoint) {
            throw "No native slide joint in $($module.id)."
        }
        foreach ($item in $module.items) {
            $occ = $moduleDef.Occurrences.ItemByName($item.role)
            $actualPath = $occ.ReferencedDocumentDescriptor.ReferencedFileDescriptor.FullFileName
            $expectedPath = Join-Path $Root $item.definition.file
            if ([IO.Path]::GetFullPath($actualPath) -ne [IO.Path]::GetFullPath($expectedPath)) {
                throw "Different native part referenced by $($module.id):$($item.role)."
            }
            if ([bool]$occ.Grounded -ne ($item.role -ne 'sled')) { throw "Different kinematics in $($module.id):$($item.role)." }
            [void]$seen.Add($actualPath)
            $occurrenceCount++
            $position = @(Get-Translation $occ)
            if ($module.id -eq 'm00000' -and $item.role -eq 'sled') {
                Assert-Vector $position @(47, 20, 22) 'Edited first sled'
                $changed.Add('m00000:sled')
            } else {
                Assert-Vector $position $item.translation_mm "$($module.id):$($item.role)"
            }
        }
    }
    return @{ occurrences = $occurrenceCount; unique_definitions = $seen.Count; changed_occurrences = $changed.ToArray() }
}

function Assert-TopKinematicIsolation($Definition) {
    $constraints = [int]$Definition.Constraints.Count
    $joints = [int]$Definition.Joints.Count
    if ($constraints -ne 0 -or $joints -ne 0) {
        throw 'The top assembly has native joints or constraints between modules.'
    }
    return @{ constraints = $constraints; joints = $joints }
}

function Assert-RigidTopModule($Occurrence, [string]$Root, $Module) {
    if ($Occurrence.Flexible -or $Occurrence.Adaptive -or $Occurrence.Suppressed) {
        throw "The top occurrence is not a rigid active module: $($Module.id)."
    }
    Assert-TopOccurrence $Occurrence $Root $Module
}

function Measure-TopIsolation($Top, [string]$Root, $Before) {
    $definition = $Top.ComponentDefinition
    $after = Assert-TopKinematicIsolation $definition
    $occurrences = $definition.Occurrences
    if ($occurrences.Count -ne $ModuleCount -or $Top.ReferencedDocumentDescriptors.Count -ne $ModuleCount) {
        throw 'The top assembly does not contain the registered direct modules and source links.'
    }
    $moduleIdentities = [ordered]@{}
    $seenModules = [Collections.Generic.HashSet[Guid]]::new()
    $leafCount = 0
    foreach ($module in (Get-Layout)) {
        $occurrence = $occurrences.ItemByName($module.id)
        Assert-RigidTopModule $occurrence $Root $module
        $receipt = Read-BuildReceipt $Root $module.file
        if ($null -eq $receipt -or $receipt.limits_error -or $receipt.sign -ne 1) {
            throw "Missing verified native module receipt: $($module.id)."
        }
        Assert-UniqueIdentity $seenModules $receipt.identity $module.file
        $moduleIdentities[$module.file] = $receipt.identity
        $leafCount += $module.items.Count
    }
    $topIdentity = [string]$Top.InternalName
    Assert-UniqueIdentity $seenModules $topIdentity 'top assembly'
    $seenParts = [Collections.Generic.HashSet[Guid]]::new()
    foreach ($part in $Parts) {
        $receipt = Read-BuildReceipt $Root $part.file
        if ($null -eq $receipt) { throw "Missing verified native part receipt: $($part.id)." }
        Assert-UniqueIdentity $seenParts $receipt.identity $part.file
    }
    return [ordered]@{
        verified = $true
        module_count = $moduleIdentities.Count
        occurrence_count = $leafCount
        unique_definition_count = $seenParts.Count
        kinematic_isolation = $true
        top_identity = $topIdentity
        module_identities = $moduleIdentities
        top_constraints_before = $Before.constraints
        top_joints_before = $Before.joints
        top_constraints_after = $after.constraints
        top_joints_after = $after.joints
        evidence_scope = 'Actual native top links, rigid and grounded poses; verified module and part receipts bind saved topology.'
    }
}

function Get-OpenedFixtureModules($Documents, [string]$Root) {
    $expected = [int]$Documents.LoadedCount
    $modulePrefix = (Join-Path $Root 'modules') + [IO.Path]::DirectorySeparatorChar
    $loaded = 0
    $opened = [Collections.Generic.List[string]]::new()
    if ($expected -eq 0) { return }
    foreach ($document in $Documents) {
        # Open is a read-only status. Do not request another property on initialized-only documents.
        if (-not [bool]$document.Open) { continue }
        $loaded++
        if ($document.DocumentType -eq $AssemblyDocument) {
            $path = [string]$document.FullFileName
            if ($path.StartsWith($modulePrefix, [StringComparison]::OrdinalIgnoreCase)) {
                $opened.Add([IO.Path]::GetFileNameWithoutExtension($path))
            }
        }
        if ($loaded -eq $expected) { break }
    }
    if ($loaded -ne $expected -or [int]$Documents.LoadedCount -ne $expected) {
        throw 'Loaded document count changed during the read-only module status probe.'
    }
    return $opened.ToArray()
}

function Get-TargetIslandTransforms($Definition, [string]$Root, $Module, [bool]$Edited) {
    $occurrences = $Definition.Occurrences
    if ($occurrences.Count -ne $Module.items.Count -or $Definition.Constraints.Count -ne 0 -or
        $Definition.Joints.Count -ne 1) {
        throw 'The target island does not have the expected native structure.'
    }
    $joint = $Definition.Joints.Item(1)
    if ($joint.Definition.JointType -ne $SlideJoint -or $joint.OccurrenceOne.Name -cne 'sled' -or
        $joint.OccurrenceTwo.Name -cne 'base') {
        throw 'The target island does not have the expected native slider.'
    }
    $transforms = [ordered]@{}
    foreach ($item in $Module.items) {
        $id = "$($Module.id):$($item.role)"
        $occurrence = $occurrences.ItemByName($item.role)
        $path = $occurrence.ReferencedDocumentDescriptor.ReferencedFileDescriptor.FullFileName
        if ($occurrence.Name -cne $item.role -or $occurrence.Suppressed -or $occurrence.Adaptive -or
            [bool]$occurrence.Grounded -ne ($item.role -ne 'sled') -or
            $path -ine (Join-Path $Root $item.definition.file)) {
            throw "Native island link or grounding differs: $id."
        }
        $actual = @(Get-Translation $occurrence)
        $expected = if ($Edited -and $item.role -eq 'sled') { @(47, 20, 22) } else { $item.translation_mm }
        Assert-Vector $actual $expected $id
        $transforms[$id] = $actual
    }
    return $transforms
}

function Get-ChangedIslandOccurrences($Before, $After) {
    foreach ($id in $Before.Keys) {
        for ($axis = 0; $axis -lt 3; $axis++) {
            if ([Math]::Abs($Before[$id][$axis] - $After[$id][$axis]) -gt $Tolerance) {
                $id
                break
            }
        }
    }
}

function Get-TargetResidency($Documents, [string]$TargetPath) {
    $loadedBeforeLookup = [int]$Documents.LoadedCount
    $target = $null
    $found = $null
    $opened = $null
    $lookupError = $null
    $statusError = $null
    try {
        # Query Open before any target property that could materialize an initialized document.
        $target = $Documents.ItemByName($TargetPath)
        $found = $null -ne $target
    } catch {
        $lookupError = '{0:X8}' -f $_.Exception.GetBaseException().HResult
    }
    $loadedAfterLookup = [int]$Documents.LoadedCount
    if ($found) {
        try { $opened = [bool]$target.Open }
        catch { $statusError = '{0:X8}' -f $_.Exception.GetBaseException().HResult }
    }
    return [ordered]@{
        target_in_documents_lookup = $found
        target_open_property = $opened
        target_lookup_hresult = $lookupError
        target_open_property_hresult = $statusError
        application_documents_count = [int]$Documents.Count
        application_loaded_before_target_lookup = $loadedBeforeLookup
        application_loaded_after_target_lookup = $loadedAfterLookup
        application_loaded_after_target_open_property = [int]$Documents.LoadedCount
    }
}

function Measure-OneTrial($App, [string]$Root, $Plan, $Meta, [bool]$Audit, $Scope = $null, [bool]$TopProof = $false) {
    if (@(Get-FixtureDocuments $App $Root).Count -ne 0) { throw 'Fixture documents are already resident before the trial.' }
    $options = $App.TransientObjects.CreateNameValueMap()
    $options.Add('ExpressModeBehavior', 'OpenExpress')
    $opening = [Diagnostics.Stopwatch]::StartNew()
    $documents = $App.Documents
    $top = $documents.OpenWithOptions((Join-Path $Root $Plan.assembly), $options, $false)
    $opening.Stop()
    try {
        $express = [bool]$top.IsOpenExpress
        $targetPath = Join-Path $Root $Plan.target.file
        $hasView = $top.Views.Count -gt 0
        if ($null -ne $Scope) {
            $loadedBeforeScope = [int]$documents.LoadedCount
            $beforeKinematics = Assert-TopKinematicIsolation $top.ComponentDefinition
            $openedBefore = @(Get-OpenedFixtureModules $documents $Root)
            if ($openedBefore.Count -ne 0 -or [int]$documents.LoadedCount -ne $loadedBeforeScope) {
                throw 'The pre-edit metadata probe did not preserve the deferred island state.'
            }
        }
        $state = Get-TargetResidency $documents $targetPath
        $state.is_open_express = $express
        $state.has_view = $hasView
        $state.open_ms = $opening.Elapsed.TotalMilliseconds
        $deferred = $express -and -not $hasView -and
            ($state.target_in_documents_lookup -eq $false -or $state.target_open_property -eq $false) -and
            -not $state.target_lookup_hresult -and -not $state.target_open_property_hresult -and
            $state.application_loaded_before_target_lookup -eq $state.application_loaded_after_target_lookup -and
            $state.application_loaded_after_target_lookup -eq $state.application_loaded_after_target_open_property
        if (-not $deferred -and -not $AllowFullCalibration) {
            return [ordered]@{ status = 'blocked'; reason = 'The exact target did not start observably deferred.'; start = $state }
        }
        $promotionMs = $null
        $stage = 'resolve module'
        $clock = [Diagnostics.Stopwatch]::StartNew()
        try {
            if ($express -and $ExpressEdit -eq 'promote') {
                $top.IsOpenExpress = $false
                $promotionMs = $clock.Elapsed.TotalMilliseconds
            }
            $moduleOcc = $top.ComponentDefinition.Occurrences.ItemByName('m00000')
            $moduleDef = $moduleOcc.Definition
            $moduleDoc = $moduleDef.Document
            $sled = $moduleDef.Occurrences.ItemByName('sled')
            $joint = $moduleDef.Joints.Item(1)
            if ($joint.Definition.JointType -ne $SlideJoint -or $joint.OccurrenceOne.Name -ne 'sled' -or
                $joint.OccurrenceTwo.Name -ne 'base') { throw 'Native X slider is not bound to the intended leaves.' }
            $topBefore = @(Get-Translation $moduleOcc)
            Assert-Vector $topBefore @(0, 0, 0) 'First module origin'
            $before = @(Get-Translation $sled)
            Assert-Vector $before @(45, 20, 22) 'Pre-edit sled'
            $stage = 'native slider edit'
            Set-SlidePosition $joint ($Meta.slide_sign * 7)
            $stage = 'native update'
            if (-not $moduleDoc.Update2($false) -or -not $top.Update2($false) -or $top.RequiresUpdate) {
                throw 'Native update did not reach the committed exact assembly endpoint.'
            }
            $stage = 'exact solid access'
            $after = @(Get-Translation $sled)
            $targetDefinition = $sled.Definition
            $solid = Get-ExactSolid $targetDefinition
            $clock.Stop()
        } catch {
            if ($ExpressEdit -eq 'promote') { throw }
            return [ordered]@{
                status = 'blocked'
                reason = "Scoped native Express edit failed during $stage. $($_.Exception.Message)"
                line = $_.InvocationInfo.ScriptLineNumber
                route = $ExpressEdit
                start = $state
            }
        }
        $endingExpress = [bool]$top.IsOpenExpress
        if ($null -ne $Scope) {
            $openedAfter = @(Get-OpenedFixtureModules $documents $Root)
            $extraOpens = @($openedAfter | Where-Object { $_ -cne $Scope.module.id -and $_ -cnotin $openedBefore })
            if (-not $endingExpress -or $extraOpens.Count -ne 0 -or $Scope.module.id -cnotin $openedAfter) {
                throw 'The native edit did not remain scoped to the target module in Express.'
            }
        }
        $shape = Get-ExactBody $targetDefinition $after $solid
        Assert-Vector $after @(47, 20, 22) 'Post-edit sled'
        Assert-Vector $shape.bounds_mm @(47, 20, 22, 87, 100, 32) 'Exact world bounds'
        if ([Math]::Abs($shape.volume_mm3 - $Plan.expected_target_volume_mm3) -gt $VolumeTolerance) {
            throw 'Exact target volume differs from the analytic volume.'
        }
        $endingState = Get-TargetResidency $documents $targetPath
        $endingState.is_open_express = $endingExpress
        if ($endingState.target_open_property -ne $true) { throw 'The exact target IPT was not observed open after the native edit.' }
        $witness = [ordered]@{
            native_joint = $true
            before = [ordered]@{
                target_exact_state = if ($deferred) { 'deferred' } else { 'resident_or_unobserved' }
                offset_mm = $before[0] - 40
                translation_mm = $before
            }
            after = [ordered]@{
                offset_mm = $after[0] - 40
                translation_mm = $after
                world_bounds_mm = $shape.bounds_mm
                volume_mm3 = $shape.volume_mm3
            }
        }
        if ($null -ne $Scope) {
            $afterKinematics = Assert-TopKinematicIsolation $top.ComponentDefinition
            Assert-RigidTopModule $moduleOcc $Root $Scope.module
            if ($Scope.source_identity -and $moduleDoc.InternalName -ine $Scope.source_identity) {
                throw 'The edited island did not use the registered native module identity.'
            }
            $topAfter = @(Get-Translation $moduleOcc)
            Assert-Vector $topAfter $topBefore 'Target module world transform'
            $afterTransforms = Get-TargetIslandTransforms $moduleDef $Root $Scope.module $true
            if ($TopProof) { $witness.top_isolation = Measure-TopIsolation $top $Root $beforeKinematics }

            # Native baseline leaf bodies and metadata are only opened after the measured edit,
            # its results and the scoped open set have been captured. Always discard the edit.
            $top.Close($true)
            $top = $null
            Close-FixtureDocuments $App $Root
            if ($Scope.source_sha256 -cne (Get-FileHash -LiteralPath $Scope.module_path -Algorithm SHA256).Hash) {
                throw 'The saved baseline module no longer matches the verified fixture bytes.'
            }
            $baselineOptions = $App.TransientObjects.CreateNameValueMap()
            $baselineOptions.Add('ExpressModeBehavior', 'OpenFull')
            $baseline = $documents.OpenWithOptions($Scope.module_path, $baselineOptions, $false)
            try {
                if ($baseline.FullFileName -ine $Scope.module_path -or
                    ($Scope.source_identity -and $baseline.InternalName -ine $Scope.source_identity)) {
                    throw 'The reopened native baseline is not the original target module.'
                }
                $beforeTransforms = Get-TargetIslandTransforms $baseline.ComponentDefinition $Root $Scope.module $false
            } finally { $baseline.Close($true) }
            Assert-Vector $beforeTransforms['m00000:sled'] $before 'Original timed sled pose'
            $changed = @(Get-ChangedIslandOccurrences $beforeTransforms $afterTransforms)
            if ($changed.Count -ne 1 -or $changed[0] -cne 'm00000:sled') {
                throw 'The actual paired native transforms did not isolate the sled.'
            }
            $witness.after.changed_occurrences = $changed
            $witness.scoped_isolation = [ordered]@{
                verified = $true
                tracked_leaf_count = $beforeTransforms.Count
                changed_occurrences = $changed
                top_transform_unchanged = $true
                top_before_mm = $topBefore
                top_after_mm = $topAfter
                top_constraints_before = $beforeKinematics.constraints
                top_constraints_after = $afterKinematics.constraints
                top_joints_before = $beforeKinematics.joints
                top_joints_after = $afterKinematics.joints
                before_transforms = $beforeTransforms
                after_transforms = $afterTransforms
                identity_rotation_verified = $true
                baseline_source_sha256 = $Scope.source_sha256
                baseline_source_identity = $Scope.source_identity
                extra_module_opens = $extraOpens.Count
                opened_modules_before = $openedBefore
                opened_modules_after = $openedAfter
            }
        } elseif ($Audit) {
            $layout = Measure-Layout $top $Root
            $witness.modules = $ModuleCount
            $witness.occurrences = $layout.occurrences
            $witness.unique_definitions = $layout.unique_definitions
            $witness.after.changed_occurrences = $layout.changed_occurrences
        }
        return [ordered]@{
            status = if ($deferred -and $Size -eq 'large') { 'strict_candidate' } else { 'calibration' }
            elapsed_ms = $clock.Elapsed.TotalMilliseconds
            route = $ExpressEdit
            full_promotion_ms = $promotionMs
            start = $state
            end = $endingState
            evidence = $witness
        }
    } finally { if ($null -ne $top) { $top.Close($true) } }
}

function Test-Fixture($App, [string]$Root, $Plan) {
    $meta = Get-Content -LiteralPath (Join-Path $Root 'fixture.json') -Raw | ConvertFrom-Json
    if ($meta.schema -ne $Plan.adapter -or $meta.size -ne $Size -or $meta.spec_sha256 -ne $Plan.spec_sha256 -or
        $meta.slide_sign -notin @(1, -1)) { throw 'Fixture build metadata differs from this run specification.' }
    if ($Size -eq 'large' -and $meta.modules_with_native_slide_limits -ne $ModuleCount) {
        throw 'The formal fixture requires registered native limits on every slider.'
    }
    if ($AuditTopIsolation -and -not $ScopedAudit) { throw 'Top isolation requires -ScopedAudit.' }
    $scope = $null
    if ($ScopedAudit) {
        if ($ExpressEdit -ne 'selective' -or $AllowFullCalibration) { throw 'Scoped verification requires the deferred Express path.' }
        $module = Get-Layout | Select-Object -First 1
        $modulePath = Join-Path $Root $module.file
        $receiptPath = Get-ReceiptPath $Root $module.file
        $receipt = if (Test-Path -LiteralPath $receiptPath -PathType Leaf) {
            Get-Content -LiteralPath $receiptPath -Raw | ConvertFrom-Json
        }
        if ($Size -eq 'large' -and ($null -eq $receipt -or $receipt.file -cne $module.file -or
            -not $receipt.sha256 -or -not $receipt.identity -or $receipt.limits_error -or -not $meta.top_sha256)) {
            throw 'Scoped verification requires the verified native fixture and target module receipts.'
        }
        if ($meta.top_sha256 -and $meta.top_sha256 -cne (Get-FileHash -LiteralPath (Join-Path $Root $Plan.assembly) -Algorithm SHA256).Hash) {
            throw 'The published top assembly changed after fixture verification.'
        }
        $scope = @{
            module = $module
            module_path = $modulePath
            source_sha256 = if ($null -ne $receipt) { $receipt.sha256 } else { (Get-FileHash -LiteralPath $modulePath -Algorithm SHA256).Hash }
            source_identity = if ($null -ne $receipt) { $receipt.identity } else { $null }
        }
    }
    $trialsData = [Collections.Generic.List[object]]::new()
    $warmup = $null
    if (-not $SkipWarmup) {
        Write-ProgressNote 'Start untimed warmup trial'
        try { $warmup = Measure-OneTrial $App $Root $Plan $meta $false $scope }
        finally { Close-FixtureDocuments $App $Root }
    }
    if ($null -eq $warmup -or $warmup.status -ne 'blocked') {
        for ($trial = 0; $trial -lt $Trials; $trial++) {
            Write-ProgressNote "Start measured trial $($trial + 1)/$Trials"
            try { $result = Measure-OneTrial $App $Root $Plan $meta ($trial -eq 0) $scope ($AuditTopIsolation -and $trial -eq 0) }
            finally { Close-FixtureDocuments $App $Root }
            $result.trial = $trial
            $trialsData.Add($result)
            if ($result.status -eq 'blocked') { break }
        }
    }
    return [ordered]@{
        site = 'desktop_session'
        inventor_build = $App.SoftwareVersion.BuildIdentifier
        fixture = $Plan
        build = $meta
        stopwatch_frequency_hz = [Diagnostics.Stopwatch]::Frequency
        scope = if ($ScopedAudit) {
            'Hidden Express; native edit and exact target access timed; native before and after island audit outside timing. OS file cache retained.'
        } else {
            'Hidden COM document; native edit and exact target access timed; one untimed all-leaf audit. OS file cache retained.'
        }
        route = $ExpressEdit
        warmup = $warmup
        trials = $trialsData.ToArray()
    }
}

function Test-ExpressMetadata($App, [string]$Root, $Plan) {
    $options = $App.TransientObjects.CreateNameValueMap()
    $options.Add('ExpressModeBehavior', 'OpenExpress')
    $documents = $App.Documents
    $loadedBeforeOpen = [int]$documents.LoadedCount
    $top = $documents.OpenWithOptions((Join-Path $Root $Plan.assembly), $options, $false)
    try {
        $state = Get-TargetResidency $documents (Join-Path $Root $Plan.target.file)
        $state.fixture_size = $Size
        $state.inventor_build = $App.SoftwareVersion.BuildIdentifier
        $state.is_open_express = [bool]$top.IsOpenExpress
        $state.has_view = $top.Views.Count -gt 0
        $state.target = $Plan.target.file
        $state.application_loaded_before_open = $loadedBeforeOpen
        $state.scope = 'Read-only status, no exact geometry inspection, no promotion, no save, no timing qualification.'
        return $state
    } finally { $top.Close($true) }
}

$plan = New-Plan
try {
    if ($Action -ne 'plan') {
        if (-not $Fixture) { throw 'Specify -Fixture <directory> for native build or run.' }
        if ([Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') { throw 'Use powershell.exe -NoProfile -Sta.' }
        $root = [IO.Path]::GetFullPath($Fixture)
        $app = Attach-Inventor
        if (-not $app.Ready) { throw 'Inventor is not ready for user operations.' }
        Write-ProgressNote "Attached to Inventor build $($app.SoftwareVersion.BuildIdentifier) for $Action ($Size), client PID $PID"
        if (@(Get-FixtureDocuments $app $root).Count -ne 0) { throw 'Close already open documents for this fixture before starting.' }
        if ($Action -eq 'build') {
            $buildError = $null
            try { $resultData = [ordered]@{ plan = $plan; build = Build-Fixture $app $root $plan } }
            catch { $buildError = $_; throw }
            finally {
                try { Close-FixtureDocuments $app $root }
                catch {
                    if ($null -eq $buildError) { throw }
                    Write-ProgressNote "Fixture cleanup also failed: $($_.Exception.Message)"
                }
            }
        } elseif ($Action -eq 'probe-express') {
            try { $resultData = Test-ExpressMetadata $app $root $plan }
            finally { Close-FixtureDocuments $app $root }
        } else {
            $resultData = Test-Fixture $app $root $plan
        }
    } else {
        $resultData = $plan
    }
    Write-ProgressNote "Completed $Action"
} catch {
    Write-ProgressNote "Failure at line $($_.InvocationInfo.ScriptLineNumber) $($_.Exception.Message)"
    throw
}
$json = $resultData | ConvertTo-Json -Depth 14
if ($ReportFile) { [IO.File]::WriteAllText([IO.Path]::GetFullPath($ReportFile), $json, [Text.UTF8Encoding]::new($false)) }
$json

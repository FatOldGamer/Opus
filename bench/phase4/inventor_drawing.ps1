[CmdletBinding()]
param(
    [ValidateSet('build-discovery', 'build-top-pilot', 'build-top', 'inspect', 'update')]
    [string]$Action = 'inspect',
    [Parameter(Mandatory)] [string]$Drawing,
    [Parameter(Mandatory)] [string]$Plan,
    [string]$BoltPart,
    [string]$FixtureAssembly,
    [string]$Template,
    [string]$ReportFile,
    [string]$ProgressLog,
    [switch]$DiscoverySubset,
    [switch]$BaseOnly,
    [switch]$TopAssociation,
    [switch]$CurveAudit,
    [switch]$UsePreparedTop,
    [switch]$HiddenTopSource,
    [switch]$IncludeBaselineWitness,
    [System.Collections.IDictionary]$PairedBaselineCache,
    [string]$PinnedBaselineManifest,
    [ValidateSet('document', 'automatic', 'sheets')] [string]$UpdateRoute = 'document',
    [switch]$EmitActionClock,
    [int]$DiagnosticProcessId,
    [switch]$ObserveDrawingWaits,
    [string]$TraceControl,
    [switch]$FullDrawingBaseline,
    [string]$BaselineControl,
    [switch]$RequireRealtimeOff,
    [object]$BoundDrawingApplication,
    [ValidateRange(1000, 1800000)] [int]$TimeoutMs = 180000,
    [ValidateRange(0.0001, 0.02)] [double]$ChordTolerancePaperMm = 0.005
)

# Prepared-fixture adapter. Attach to an already running Inventor desktop
# instance. Only the build actions write new drawing fixtures.
# The plan is the drawing case from phase4/contracts.py, or protocol.json.
# The current fixture uses views of the module IAMs. This is a native pilot
# for the geometry and timing endpoint, not a full-top-IAM matched run.
# Prepare an A3 landscape sheet per registered module. Use native module IAM
# links, the view names and directions from the plan, and native sled dims and
# parts lists. Inspect can capture a subset of those sheets before a full build.
# Build-top keeps the original assembly file intact and links the new IDW to a
# new sibling drawing-source.iam, with its own saved design view representations.

$ErrorActionPreference = 'Stop'
$HiddenDrawingViewStyle = 32257  # kHiddenLineDrawingViewStyle; checked against installed interop.

function Resolve-File([string]$Path, [string]$Extension) {
    if ([string]::IsNullOrWhiteSpace($Path)) { throw "A prepared $Extension fixture is required." }
    $full = [IO.Path]::GetFullPath($Path)
    if ([IO.Path]::GetExtension($full) -ine $Extension -or -not [IO.File]::Exists($full)) {
        throw "A prepared $Extension fixture is required: $full"
    }
    return $full
}

function Get-PlanViews([string]$Path) {
    $data = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($null -ne $data.scenarios) { $data = $data.scenarios.'drawing-120-exact-batch'.input }
    if ($data.id -ne 'drawing-120-exact-batch' -or $null -eq $data.fixture.views) {
        throw 'Use the drawing-120-exact-batch contract as the plan.'
    }
    $views = [ordered]@{}
    foreach ($entry in $data.fixture.views.PSObject.Properties) { $views[$entry.Name] = $entry.Value }
    if ($views.Count -ne 120) { throw 'The registered drawing case has exactly 120 native view IDs.' }
    return $views
}

function Open-Inventor {
    try {
        $current = if ($null -ne $BoundDrawingApplication) { $BoundDrawingApplication }
                   else { [Runtime.InteropServices.Marshal]::GetActiveObject('Inventor.Application') }
    }
    catch { throw 'No open Inventor desktop COM instance is available to attach to.' }
    if ($null -eq $current -or -not $current.Ready) { throw 'Inventor is not ready.' }
    return $current
}

function Get-OpenedPaths($App) {
    $items = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $documents = $App.Documents
    $count = $documents.Count
    for ($i = 1; $i -le $count; $i++) {
        $name = $documents.Item($i).FullFileName
        if ($name) { [void]$items.Add([IO.Path]::GetFullPath($name)) }
    }
    return ,$items
}

function Get-OpenDocument($App, [string]$Path) {
    $documents = $App.Documents
    try { $candidate = $documents.ItemByName($Path) }
    catch {
        # The missing-path HRESULT is undocumented. Confirm against the actual
        # open collection instead of converting arbitrary COM errors to absence.
        $count = $documents.Count
        for ($i = 1; $i -le $count; $i++) {
            $entry = $documents.Item($i)
            if ($entry.Open -and $entry.FullFileName -ieq $Path) { return $entry }
        }
        return $null
    }
    if ($null -ne $candidate -and $candidate.Open -and $candidate.FullFileName -ieq $Path) { return $candidate }
    return $null
}

function Assert-Near([double]$Actual, [double]$Expected, [double]$Tolerance, [string]$Label) {
    if ([double]::IsNaN($Actual) -or [double]::IsInfinity($Actual) -or
        [Math]::Abs($Actual - $Expected) -gt $Tolerance) { throw "$Label expected $Expected, observed $Actual." }
}

function Set-NativeOperation([string]$Label) {
    $script:topPreparationStep = $Label
    if ($script:progressPath) {
        $timestamp = [DateTime]::UtcNow.ToString('o')
        [IO.File]::AppendAllText($script:progressPath, "$timestamp $Label`r`n")
    }
}

function Get-Views($Document, $PlanViews) {
    $views = [ordered]@{}
    for ($s = 1; $s -le $Document.Sheets.Count; $s++) {
        $sheet = $Document.Sheets.Item($s)
        Assert-Near $sheet.Width 42.0 0.00001 "sheet $s width (cm)"
        Assert-Near $sheet.Height 29.7 0.00001 "sheet $s height (cm)"
        for ($i = 1; $i -le $sheet.DrawingViews.Count; $i++) {
            $view = $sheet.DrawingViews.Item($i)
            $name = [string]$view.Name
            if (-not $PlanViews.Contains($name) -or $views.Contains($name)) { throw "Unexpected or duplicate native view '$name'." }
            if ($name.Substring(0, 3) -ne ('s{0:00}' -f $s)) { throw "View '$name' is on the wrong sheet." }
            $views[$name] = $view
        }
    }
    if ((-not $DiscoverySubset -and ($Document.Sheets.Count -ne 20 -or $views.Count -ne $PlanViews.Count)) -or
        $views.Count -eq 0) {
        throw 'The native drawing needs 20 saved A3 sheets with the 120 registered view IDs.'
    }
    if ($script:topPilot -and ($Document.Sheets.Count -ne 1 -or $views.Count -ne 6)) {
        throw 'The native top-assembly pilot needs one A3 sheet with all six views.'
    }
    return $views
}

function Get-Readiness($Document, $Views) {
    $unfinished = [Collections.Generic.List[string]]::new()
    foreach ($name in $Views.Keys) {
        $view = $Views[$name]
        if ($view.IsRasterView -or -not $view.IsUpdateComplete -or -not $view.UpToDate) { $unfinished.Add($name) }
    }
    return [ordered]@{ document_requires_update = [bool]$Document.RequiresUpdate; unfinished = @($unfinished.ToArray()) }
}

function Write-PairedAuditProgress([string]$Milestone) {
    if (-not $pairedAuditProgress) { return }
    try {
        [Console]::WriteLine("OPUS-NATIVE-AUDIT-PROGRESS $Milestone")
        [Console]::Out.Flush()
    } catch { $report.audit_progress_transport_error = $_.Exception.Message }
}

function Write-NativeActionClock([string]$Event, [double]$Milliseconds) {
    if (-not $EmitActionClock) { return }
    $value = $Milliseconds.ToString('R', [Globalization.CultureInfo]::InvariantCulture)
    try {
        [Console]::WriteLine("OPUS-NATIVE-ACTION $Event $value")
        [Console]::Out.Flush()
    } catch { $report.action_clock_transport_error = $_.Exception.Message }
}

function Wait-Exact($Document, $Views, [Diagnostics.Stopwatch]$Timer, [int]$LimitMs = $TimeoutMs) {
    while ($true) {
        $state = Get-Readiness $Document $Views
        if ($Timer.ElapsedMilliseconds -ge $LimitMs) {
            $Timer.Stop()
            throw [TimeoutException]::new("Native exact drawing did not meet $LimitMs ms; unfinished views: $($state.unfinished.Count).")
        }
        if (-not $state.document_requires_update -and $state.unfinished.Count -eq 0) { return $state }
        Start-Sleep -Milliseconds 15
    }
}

function Get-DesignViewName([string]$Module) { return "OpusDrawing_$Module" }

function Get-ModuleOffset($Expected) {
    if (-not $TopAssociation) { return @(0.0, 0.0, 0.0) }
    $number = [int]$Expected.module.Substring(1)
    return @((50.0 * ($number % 71)), (50.0 * [Math]::Floor($number / 71)), 0.0)
}

function Get-LinkedTopModule($Document, [string]$Module) {
    $occurrence = $Document.ComponentDefinition.Occurrences.ItemByName($Module)
    $path = Join-Path $prefix "modules\$Module.iam"
    if ($occurrence.ReferencedDocumentDescriptor.ReferencedDocument.FullFileName -ine $path) {
        throw "The top assembly is not linked to the expected module: $Module."
    }
    return $occurrence
}

function Write-TopLoadMilestone($App, [string]$Stage) {
    if (-not $HiddenTopSource) { return }
    $documents = $App.Documents
    $entry = [ordered]@{ stage = $Stage; document_count = [int]$documents.Count; loaded_count = [int]$documents.LoadedCount }
    $script:report.native_top_loaded_count_milestones.Add($entry)
    if ($script:progressPath) {
        $timestamp = [DateTime]::UtcNow.ToString('o')
        [IO.File]::AppendAllText($script:progressPath, "$timestamp $Stage : loaded=$($entry.loaded_count), documents=$($entry.document_count)`r`n")
    }
}

function Read-LargeDrawingInventory([string]$Root) {
    $canonical = Join-Path $Root 'assembly.iam'
    $metadata = Join-Path $Root 'fixture.json'
    $inventoryPath = Join-Path $Root 'state/drawing-inventory.json'
    $bindingPath = Join-Path $Root 'state/drawing-source-binding.json'
    $preparedPath = Join-Path $Root 'drawing-source.iam'
    $protocolPath = Join-Path $PSScriptRoot 'data/assembly/protocol.json'
    $protocol = Get-Content -LiteralPath $protocolPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $registered = $protocol.scenarios.'assembly-50k-first-exact-edit'
    $fixture = $registered.input.fixture
    $metadataHash = (Get-FileHash -LiteralPath $metadata -Algorithm SHA256).Hash
    $canonicalHash = (Get-FileHash -LiteralPath $canonical -Algorithm SHA256).Hash
    $inventoryHash = (Get-FileHash -LiteralPath $inventoryPath -Algorithm SHA256).Hash
    $seal = Get-Content -LiteralPath $inventoryPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($seal.schema -cne 'opus.phase4.drawing-inventory.v1' -or
        $seal.contract_sha256 -ceq '' -or $seal.contract_sha256 -cne $registered.manifest_sha256 -or
        $seal.canonical_top_sha256 -ine $canonicalHash -or $seal.fixture_metadata_sha256 -ine $metadataHash -or
        $seal.closure_sha256 -cnotmatch '^[0-9a-f]{64}$' -or $seal.module_count -ne $fixture.modules -or
        $seal.leaf_occurrence_count -ne $fixture.leaf_occurrences -or $seal.unique_definition_count -ne $fixture.unique_definitions) {
        throw 'The drawing inventory does not match the sealed native fixture and registered counts.'
    }
    $manifest = Get-Content -LiteralPath $metadata -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($manifest.size -cne 'large' -or $manifest.fixture_purpose -cne 'native_joint_fixture' -or
        $manifest.spec_sha256 -cne $seal.contract_sha256 -or $manifest.top_sha256 -ine $canonicalHash -or
        $manifest.modules_with_native_slide_limits -ne $seal.module_count) {
        throw 'The native fixture publication receipt is incomplete or mismatched.'
    }
    return @{
        seal = $seal; inventory_sha256 = $inventoryHash; binding_path = $bindingPath
        canonical_path = $canonical; prepared_path = $preparedPath; root = $Root
        metadata_path = $metadata; inventory_path = $inventoryPath
    }
}

function Assert-DrawingSourceBinding($Inventory, [string]$Path) {
    if ($Path -ine $Inventory.prepared_path) { throw 'Use the bound drawing-source.iam from the sealed fixture.' }
    $binding = Get-Content -LiteralPath $Inventory.binding_path -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($binding.schema -cne 'opus.phase4.drawing-source-binding.v1' -or
        $binding.inventory_sha256 -ine $Inventory.inventory_sha256 -or
        $binding.canonical_top_sha256 -ine $Inventory.seal.canonical_top_sha256 -or
        $binding.prepared_source_sha256 -ine (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash) {
        throw 'The prepared IAM is not bound to this sealed drawing corpus.'
    }
    return $binding
}

function Save-DrawingSourceBinding($Inventory, [string]$Path) {
    if ($Path -ine $Inventory.prepared_path -or
        (Get-FileHash -LiteralPath $Inventory.canonical_path -Algorithm SHA256).Hash -ine $Inventory.seal.canonical_top_sha256 -or
        (Get-FileHash -LiteralPath $Inventory.metadata_path -Algorithm SHA256).Hash -ine $Inventory.seal.fixture_metadata_sha256 -or
        (Get-FileHash -LiteralPath $Inventory.inventory_path -Algorithm SHA256).Hash -ine $Inventory.inventory_sha256) {
        throw 'The separate drawing source requires unchanged canonical IAM, publication metadata and inventory.'
    }
    $binding = [ordered]@{
        schema = 'opus.phase4.drawing-source-binding.v1'
        inventory_sha256 = $Inventory.inventory_sha256
        canonical_top_sha256 = $Inventory.seal.canonical_top_sha256
        prepared_source_sha256 = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
    }
    $pending = "$($Inventory.binding_path).$([Guid]::NewGuid().ToString('N')).tmp"
    [IO.File]::WriteAllText($pending, (ConvertTo-Json -InputObject $binding), [Text.UTF8Encoding]::new($false))
    try { [IO.File]::Move($pending, $Inventory.binding_path) }
    finally { if ([IO.File]::Exists($pending)) { [IO.File]::Delete($pending) } }
    return $binding
}

function Get-SealedTopInventory($Document, $Occurrences, $Inventory) {
    $seal = $Inventory.seal
    $count = $Occurrences.Count
    if ($count -ne $seal.module_count -or $Document.ReferencedDocumentDescriptors.Count -ne $count) {
        throw 'The actual native top assembly does not have all registered direct module links.'
    }
    $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    $moduleFolder = Join-Path $Inventory.root 'modules'
    for ($index = 1; $index -le $count; $index++) {
        $occurrence = $Occurrences.Item($index)
        $name = [string]$occurrence.Name
        if ($name -cnotmatch '^m[0-9]{5}$' -or [int]$name.Substring(1) -ge $count -or
            -not $seen.Add($name) -or $occurrence.Suppressed) {
            throw "Unexpected direct or suppressed native module occurrence: '$name'."
        }
        # File descriptors allow inspection of the saved top links without
        # touching the referenced documents or their exact geometry.
        $descriptor = $occurrence.ReferencedDocumentDescriptor.ReferencedFileDescriptor
        $expected = Join-Path $moduleFolder "$name.iam"
        if ($descriptor.ReferenceMissing -or $descriptor.FullFileName -ine $expected) {
            throw "Unexpected native module file link for '$name'."
        }
        if ($pairedAuditProgress -and $index % 500 -eq 0) {
            Write-PairedAuditProgress "warm direct links $index/$count"
        }
    }
    $script:sealedTopNames = $seen
    return [ordered]@{
        modules = $count; leaf_occurrences = $seal.leaf_occurrence_count
        recursive_documents = $count + $seal.unique_definition_count
        verified_native_direct_links = $count; closure_sha256 = $seal.closure_sha256
        inventory_sha256 = $Inventory.inventory_sha256; method = 'Native direct file descriptors and verified part/module receipts'
    }
}

function Get-TopInventory($Document, $App, [string]$Context) {
    Write-TopLoadMilestone $App "$Context before inventory"
    Set-NativeOperation 'read exact assembly open mode'
    if ($Document.IsOpenExpress) { throw 'The drawing source must be a full native assembly.' }
    $occurrences = $Document.ComponentDefinition.Occurrences
    if (-not $script:topPilot) {
        Set-NativeOperation 'verify native direct module links against sealed inventory'
        $inventory = Get-SealedTopInventory $Document $occurrences $script:largeDrawingInventory
        Write-TopLoadMilestone $App "$Context after native direct links"
        return $inventory
    }
    Set-NativeOperation 'read native leaf-occurrence inventory'
    $leafCount = $occurrences.AllLeafOccurrences().Count
    Write-TopLoadMilestone $App "$Context after leaf-occurrence inventory"
    Set-NativeOperation 'read recursive native document inventory'
    $inventory = [ordered]@{ modules = $occurrences.Count; leaf_occurrences = $leafCount;
                            recursive_documents = $Document.AllReferencedDocuments.Count }
    Write-TopLoadMilestone $App "$Context after recursive document inventory"
    if ($inventory.modules -ne 10 -or $inventory.leaf_occurrences -ne 100 -or $inventory.recursive_documents -ne 30) {
        throw 'The native drawing pilot must directly resolve 10 modules, 20 part definitions and 100 leaf occurrences.'
    }
    return $inventory
}

function Assert-DesignViewScope($Document, [string]$Representation, [string]$Module, $ExpectedLeaves, $Audit) {
    if ($Audit.representations.Contains($Representation)) { return }
    if ($null -eq $Audit.top_names -and $null -ne $script:sealedTopNames) { $Audit.top_names = $script:sealedTopNames }
    if ($null -eq $Audit.top_names) {
        $occurrences = $Document.ComponentDefinition.Occurrences
        $Audit.top_names = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
        $count = $occurrences.Count
        for ($i = 1; $i -le $count; $i++) {
            $name = [string]$occurrences.Item($i).Name
            if (-not $Audit.top_names.Add($name)) { throw "Duplicate top occurrence '$name'." }
        }
    }
    $diagnostic = $null
    if ($script:topPilot) {
        $diagnostic = [ordered]@{
            stage = 'read native design-view XML'
            representation = $Representation
            selected_module = $Module
            actual_top_modules = @($Audit.top_names | Sort-Object -CaseSensitive)
        }
        $script:report.native_scope_diagnostic = $diagnostic
    }
    $rep = $Document.ComponentDefinition.RepresentationsManager.DesignViewRepresentations.Item($Representation)
    $description = [string]$rep.DesignViewInfo
    $hash = [Security.Cryptography.SHA256]::Create()
    try { $digest = [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($description))).Replace('-', '') }
    finally { $hash.Dispose() }
    if ($null -ne $diagnostic) {
        $headLength = [Math]::Min(12288, $description.Length)
        $tailLength = [Math]::Min(4096, $description.Length - $headLength)
        $diagnostic.stage = 'parse native design-view XML'
        $diagnostic.xml_characters = $description.Length
        $diagnostic.native_xml_sha256 = $digest
        $diagnostic.xml_head = $description.Substring(0, $headLength)
        $diagnostic.xml_tail = if ($tailLength) { $description.Substring($description.Length - $tailLength) } else { '' }
        $diagnostic.excerpt_omitted_characters = $description.Length - $headLength - $tailLength
    }
    $xml = [Xml.XmlDocument]::new()
    $xml.XmlResolver = $null
    $xml.LoadXml($description)
    if ($null -ne $diagnostic) {
        $diagnostic.stage = 'find the saved representation in native design-view XML'
        $diagnostic.root_element = $xml.DocumentElement.Name
        $diagnostic.root_namespace = $xml.DocumentElement.NamespaceURI
        $diagnostic.design_view_names = @($xml.SelectNodes("//*[local-name()='DesignView']") |
            Select-Object -First 20 | ForEach-Object { $_.GetAttribute('name') })
    }
    $views = @($xml.SelectNodes('/DesignViewInfo/DesignView') | Where-Object { $_.GetAttribute('name') -ceq $Representation })
    if ($views.Count -ne 1) { throw "There is no uniquely named '$Representation' in the native design-view XML." }
    if ($null -ne $diagnostic) {
        $diagnostic.stage = 'verify explicit top-module visibility'
        $diagnostic.occurrence_entries = $views[0].SelectNodes('./Occurrence').Count
    }
    $flags = [Collections.Generic.Dictionary[string, string]]::new([StringComparer]::Ordinal)
    $selectedOverrides = [ordered]@{}
    foreach ($occurrence in $views[0].SelectNodes('./Occurrence')) {
        $path = $occurrence.SelectNodes('./Path/PathNode')
        if ($path.Count -eq 0 -or -not $Audit.top_names.Contains($path[0].InnerText)) {
            throw "Unrecognized native occurrence path in '$Representation'."
        }
        $name = $path[0].InnerText
        $flag = $occurrence.GetAttribute('visible').ToLowerInvariant()
        if ($path.Count -gt 1) {
            if ($name -ceq $Module) {
                $id = "$Module`:$($path[1].InnerText)"
                if ($path.Count -ne 2 -or $id -cnotin $ExpectedLeaves -or $selectedOverrides.Contains($id) -or $flag -cne 'true') {
                    throw "Invalid selected-leaf visibility override '$id' in '$Representation'."
                }
                $selectedOverrides[$id] = $flag
            }
            continue
        }
        if ($flags.ContainsKey($name) -or $flag -cnotin @('true', 'false')) {
            throw "Invalid native visibility entry for '$name' in '$Representation'."
        }
        $flags.Add($name, $flag)
    }
    $confirmedHidden = 0
    foreach ($name in $Audit.top_names) {
        if ($name -ceq $Module) {
            if ($flags.ContainsKey($name) -and $flags[$name] -cne 'true') {
                throw "Selected module '$Module' is hidden by '$Representation'."
            }
        } elseif (-not $flags.ContainsKey($name) -or $flags[$name] -cne 'false') {
            throw "Native design-view XML does not prove excluded sibling '$name' hidden in '$Representation'."
        } else { $confirmedHidden++ }
    }
    if ($null -ne $diagnostic) {
        $diagnostic.stage = 'verified explicit top-module visibility'
        $diagnostic.confirmed_hidden_siblings = $confirmedHidden
        $diagnostic.selected_leaf_overrides = $selectedOverrides
    }
    $Audit.representations[$Representation] = [ordered]@{
        module = $Module; confirmed_hidden_siblings = $confirmedHidden; native_xml_sha256 = $digest
        selected_leaf_overrides = $selectedOverrides
    }
}

function Get-InheritedModuleScope($Module, $ExpectedLeaves, $RepresentationProof) {
    if (-not $RepresentationProof.Contains('source_visible_leaves')) {
        # DesignViewInfo lists overrides. Unchanged selected leaves inherit
        # visibility from their linked native module's component occurrences.
        $native = $Module.ReferencedDocumentDescriptor.ReferencedDocument.ComponentDefinition.Occurrences
        $count = $native.Count
        $names = for ($i = 1; $i -le $count; $i++) {
            $leaf = $native.Item($i)
            $id = "$($Module.Name):$($leaf.Name)"
            if ($leaf.SubOccurrences.Count -ne 0 -or ($leaf.Visible -ne $true -and
                -not $RepresentationProof.selected_leaf_overrides.Contains($id))) {
                throw "The linked native source does not expose expected leaf '$id'."
            }
            $id
        }
        $actual = @($names | Sort-Object)
        if (($actual -join '|') -cne (($ExpectedLeaves | Sort-Object) -join '|')) {
            throw "Native module '$($Module.Name)' does not have exactly the registered leaf inputs."
        }
        $RepresentationProof.source_visible_leaves = $actual
    }
    return ,$RepresentationProof.source_visible_leaves
}

function Get-ModuleScope($View, $Expected, $ScopeAudit) {
    $document = $View.ReferencedDocumentDescriptor.ReferencedDocument
    $inputView = $View
    if ($null -ne $Expected.section) {
        # A native section can entirely remove occurrences on the cut side.
        # The parent proves the scope passed to the section before clipping.
        $inputView = $View.ParentView
        if ($null -eq $inputView -or
            $inputView.Name -cne "$($View.Name.Substring(0, 3))-top" -or
            $inputView.ReferencedDocumentDescriptor.ReferencedDocument.FullFileName -ine $document.FullFileName) {
            throw "Section '$($View.Name)' has the wrong native source view."
        }
    }
    if ($TopAssociation) {
        $modules = if ($script:topPilot) { 10 } else { 5000 }
        if ($document.FullFileName -ine $script:assemblyPath -or
            $document.IsOpenExpress -or $document.ComponentDefinition.Occurrences.Count -ne $modules -or
            -not $View.DesignViewAssociative -or $View.DesignViewRepresentation -cne (Get-DesignViewName $Expected.module) -or
            -not $inputView.DesignViewAssociative -or $inputView.DesignViewRepresentation -cne $View.DesignViewRepresentation) {
            throw "View '$($View.Name)' is missing its associative design view on the top assembly."
        }
        $module = Get-LinkedTopModule $document $Expected.module
        $representation = [string]$View.DesignViewRepresentation
        Assert-DesignViewScope $document $representation $Expected.module $Expected.scope $ScopeAudit
        return ,(Get-InheritedModuleScope $module $Expected.scope $ScopeAudit.representations[$representation])
    }
    $linked = [IO.Path]::GetFileNameWithoutExtension($document.FullFileName)
    if ($linked -ine $Expected.module) { throw "View '$($View.Name)' does not directly reference module '$($Expected.module)'." }
    $expectedFolder = Join-Path ([IO.Path]::GetDirectoryName($script:assemblyPath)) 'modules'
    $expectedPath = Join-Path $expectedFolder ("{0}.iam" -f $Expected.module)
    if ($document.FullFileName -ine $expectedPath) { throw "View '$($View.Name)' references a different project module." }
    $occurrences = $document.ComponentDefinition.Occurrences
    $scope = [Collections.Generic.List[string]]::new()
    $count = $occurrences.Count
    for ($i = 1; $i -le $count; $i++) {
        $occurrence = $occurrences.Item($i)
        if ($inputView.GetVisibility($occurrence)) { $scope.Add("$linked`:$($occurrence.Name)") }
    }
    $names = @($scope.ToArray() | Sort-Object)
    if (($names -join '|') -cne ((@($Expected.scope) | Sort-Object) -join '|')) { throw "View '$($View.Name)' has non-equivalent visibility scope." }
    return ,$names
}

function Get-CameraDirection($View) {
    $camera = $View.Camera
    if ($camera.Perspective) { throw "View '$($View.Name)' is not orthographic." }
    $eye, $aim = $camera.Eye, $camera.Target
    $dx = $aim.X - $eye.X; $dy = $aim.Y - $eye.Y; $dz = $aim.Z - $eye.Z
    $length = [Math]::Sqrt($dx*$dx + $dy*$dy + $dz*$dz)
    if ($length -le 0) { throw 'Native drawing camera is degenerate.' }
    return @(($dx/$length), ($dy/$length), ($dz/$length))
}

function Get-ProjectionBasis($View, $Expected, $Geo) {
    # Autodesk database coordinates are cm. Strict association uses world coordinates.
    $offset = Get-ModuleOffset $Expected
    $x, $y, $z = (10 + $offset[0]), (6 + $offset[1]), 1.6
    $center = $View.ModelToSheetSpace($Geo.CreatePoint($x, $y, $z))
    $rX = $Expected.direction[1] * $Expected.up[2] - $Expected.direction[2] * $Expected.up[1]
    $rY = $Expected.direction[2] * $Expected.up[0] - $Expected.direction[0] * $Expected.up[2]
    $rZ = $Expected.direction[0] * $Expected.up[1] - $Expected.direction[1] * $Expected.up[0]
    $horizontal = $View.ModelToSheetSpace($Geo.CreatePoint($x + $rX, $y + $rY, $z + $rZ))
    $vertical = $View.ModelToSheetSpace($Geo.CreatePoint($x + $Expected.up[0], $y + $Expected.up[1], $z + $Expected.up[2]))
    $h = @(($horizontal.X - $center.X), ($horizontal.Y - $center.Y))
    $v = @(($vertical.X - $center.X), ($vertical.Y - $center.Y))
    return @{ center = $center; h = $h; v = $v; right = @($rX, $rY, $rZ) }
}

function Get-Frame($View, $Expected, $Geo) {
    $direction = Get-CameraDirection $View
    for ($i = 0; $i -lt 3; $i++) {
        Assert-Near $direction[$i] $Expected.direction[$i] 0.000001 "$($View.Name) direction $i"
    }
    Assert-Near $View.Scale $Expected.scale 0.000001 "$($View.Name) scale"
    $styled = $View
    while ([int]$styled.ViewStyle -eq 32260 -and $null -ne $styled.ParentView) { $styled = $styled.ParentView }
    if ($View.DisplayTangentEdges -or [int]$styled.ViewStyle -ne $HiddenDrawingViewStyle) {
        throw "View '$($View.Name)' needs hidden lines on and tangent edges off."
    }
    $basis = Get-ProjectionBasis $View $Expected $Geo
    $h, $v = $basis.h, $basis.v
    $hh = $h[0]*$h[0] + $h[1]*$h[1]; $vv = $v[0]*$v[0] + $v[1]*$v[1]
    Assert-Near ([Math]::Sqrt($hh)) $View.Scale 0.000001 "$($View.Name) projected X scale"
    Assert-Near ([Math]::Sqrt($vv)) $View.Scale 0.000001 "$($View.Name) projected Y scale"
    Assert-Near ($h[0]*$v[0]+$h[1]*$v[1]) 0 0.000001 "$($View.Name) projection orthogonality"
    Assert-Near $h[0] $View.Scale 0.000001 "$($View.Name) projected right points to paper right"
    # Read the effective projection after any native in-plane view rotation.
    $actualUp = for ($i = 0; $i -lt 3; $i++) {
        $component = ($basis.right[$i]*$h[1] + $Expected.up[$i]*$v[1]) / $View.Scale
        Assert-Near $component $Expected.up[$i] 0.000001 "$($View.Name) effective up $i"
        $component
    }
    return @{ center = $basis.center; h = $h; v = $v; hh = $hh; vv = $vv; direction = $direction; up = @($actualUp) }
}

function Get-SectionWitness($View, $Expected) {
    if ($null -eq $Expected.section) { return $null }
    if (-not $View.FullSectionDepth -or $View.SliceAllParts) { throw "View '$($View.Name)' is not a full-depth section." }
    $sketch = $View.SectionLineSketch
    if ($sketch.SketchLines.Count -ne 1 -or $null -eq $View.ParentView) { throw 'A straight full section and parent view are required.' }
    $line = $sketch.SketchLines.Item(1)
    $axis = @($Expected.section.normal)
    $offset = Get-ModuleOffset $Expected
    $witness = @()
    foreach ($point in @($line.StartSketchPoint.Geometry, $line.EndSketchPoint.Geometry)) {
        $ray = $View.ParentView.SheetToModelSpace($sketch.SketchToSheetSpace($point))
        Assert-Near ($ray.Direction.X*$axis[0] + $ray.Direction.Y*$axis[1] + $ray.Direction.Z*$axis[2]) 0 0.000001 'cut-plane ray alignment'
        $root = $ray.RootPoint
        $witness += ,@((10*($root.X - $offset[0])), (10*($root.Y - $offset[1])), (10*$root.Z))
    }
    $target = $Expected.section.point[0]*$axis[0] + $Expected.section.point[1]*$axis[1] + $Expected.section.point[2]*$axis[2]
    foreach ($point in $witness) {
        Assert-Near ($point[0]*$axis[0] + $point[1]*$axis[1] + $point[2]*$axis[2]) $target 0.00001 'cut-plane native position (mm)'
    }
    return @{ point = $witness[0]; normal = $axis; cut_witnesses_mm = $witness }
}

function Get-CurveStrokes($Geometry, $Frame) {
    $evaluator = $Geometry.Evaluator
    [double]$first = 0; [double]$last = 0
    $evaluator.GetParamExtents([ref]$first, [ref]$last)
    [int]$count = 0; [double[]]$coordinates = @()
    $evaluator.GetStrokes($first, $last, $ChordTolerancePaperMm/10, [ref]$count, [ref]$coordinates)
    if ($count -lt 2 -or $coordinates.Count -ne $count*2) { throw 'Native curve evaluator did not return at least two sheet vertices.' }
    $points = [Collections.Generic.List[object]]::new()
    for ($i = 0; $i -lt $count*2; $i += 2) {
        $x = $coordinates[$i] - $Frame.center.X
        $y = $coordinates[$i+1] - $Frame.center.Y
        $mx = [Math]::Round(10*($x*$Frame.h[0] + $y*$Frame.h[1]) / $Frame.hh, 9)
        $my = [Math]::Round(10*($x*$Frame.v[0] + $y*$Frame.v[1]) / $Frame.vv, 9)
        $points.Add(@($mx, $my))
    }
    return ,$points.ToArray()
}

function Get-PolylineKey($Polyline) {
    $first = ConvertTo-Json -InputObject $Polyline -Depth 5 -Compress
    $reverse = @($Polyline.Clone()); [array]::Reverse($reverse)
    $second = ConvertTo-Json -InputObject $reverse -Depth 5 -Compress
    if ([StringComparer]::Ordinal.Compare($first, $second) -le 0) { return $first }
    return $second
}

function Test-LeafProjection($View, $Module, [string]$Leaf) {
    $native = $Module.ReferencedDocumentDescriptor.ReferencedDocument.ComponentDefinition.Occurrences.ItemByName($Leaf)
    [object]$proxy = $native
    [void]$Module.CreateGeometryProxy($native, [ref]$proxy)
    if ($null -eq $proxy -or [Object]::ReferenceEquals($native, $proxy)) {
        throw "Inventor could not create a top-context occurrence proxy for '$Leaf'."
    }
    $curves = $View.DrawingCurves($proxy)
    for ($i = 1; $null -ne $curves -and $i -le $curves.Count; $i++) {
        $segments = $curves.Item($i).Segments
        for ($j = 1; $j -le $segments.Count; $j++) {
            if ($segments.Item($j).Visible) { return $true }
        }
    }
    return $false
}

function Get-ViewEvidence($View, $Expected, $Geo, $ScopeAudit) {
    if ($script:topPilot) { $script:report.native_capture_view = $View.Name }
    $frame = Get-Frame $View $Expected $Geo
    $scope = Get-ModuleScope $View $Expected $ScopeAudit
    $section = Get-SectionWitness $View $Expected
    $layers = @{ visible = [ordered]@{}; hidden = [ordered]@{}; section = [ordered]@{} }
    $audit = if ($CurveAudit) {
        [ordered]@{
            view_style = [int]$View.ViewStyle
            tangent_edges = [bool]$View.DisplayTangentEdges
            interference_edges = [bool]$View.DisplayInterferenceEdges
            hidden_line_calculation_for_all_bodies = [bool]$View.HiddenLineCalculationForAllBodies
            sheet_origin_cm = @($frame.center.X, $frame.center.Y)
            sheet_x_projected_cm_per_model_cm = $frame.h
            sheet_y_projected_cm_per_model_cm = $frame.v
            native_view_rotation_rad = $View.Rotation
            segments = @{ visible_rendered = 0; hidden_rendered = 0; visible_suppressed = 0; hidden_suppressed = 0 }
            native_layers = [ordered]@{}
        }
    }
    $curves = $View.DrawingCurves()
    $owners = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    for ($i = 1; $i -le $curves.Count; $i++) {
        $curve = $curves.Item($i)
        $segments = $curve.Segments
        $checkSource = $TopAssociation
        for ($j = 1; $j -le $segments.Count; $j++) {
            $segment = $segments.Item($j)
            $shown = [bool]$segment.Visible
            if (-not $shown -and -not $CurveAudit) { continue }
            $kind = if ($segment.HiddenLine) { 'hidden' } else { 'visible' }
            if ($CurveAudit) {
                $visibility = if ($shown) { 'rendered' } else { 'suppressed' }
                $status = "${kind}_$visibility"
                $audit.segments[$status]++
                $layerName = [string]$segment.Layer.Name
                if (-not $audit.native_layers.Contains($layerName)) { $audit.native_layers[$layerName] = @{} }
                $audit.native_layers[$layerName][$status] += 1
            }
            if (-not $shown) { continue }
            if ($checkSource) {
                $path = $curve.ModelGeometry.ContainingOccurrence.OccurrencePath
                if ($path.Count -gt 1) {
                    $id = "$($path.Item(1).Name):$($path.Item(2).Name)"
                    if ($path.Count -ne 2 -or $id -cnotin $scope) {
                        throw "View '$($View.Name)' contains native projected geometry outside its scope: '$id'."
                    }
                    [void]$owners.Add($id)
                }
                $checkSource = $false
            }
            $polyline = Get-CurveStrokes $segment.Geometry $frame
            $layers[$kind][(Get-PolylineKey $polyline)] = $polyline
        }
    }
    if ($TopAssociation -and $View.Name.EndsWith('-top', [StringComparison]::Ordinal)) {
        # In this fixture all ten projected leaf footprints have a visible top
        # contour. Prove their presence independently of inherited visibility.
        $document = $View.ReferencedDocumentDescriptor.ReferencedDocument
        $module = Get-LinkedTopModule $document $Expected.module
        foreach ($id in $scope) {
            if ($owners.Contains($id)) { continue }
            if ($script:topPilot) { $script:report.native_leaf_projection_probe = $id }
            if (-not (Test-LeafProjection $View $module ($id.Split(':', 2)[1]))) {
                throw "View '$($View.Name)' has no visible native projected curve for '$id'."
            }
            [void]$owners.Add($id)
        }
    }
    if ($null -ne $section) {
        $regions = $View.HatchRegions
        for ($i = 1; $i -le $regions.Count; $i++) {
            $boundaries = $regions.Item($i).BoundaryGeometries
            for ($j = 1; $j -le $boundaries.Count; $j++) {
                $curve = $boundaries.Item($j)
                if ($null -ne $curve.Geometry) { $curve = $curve.Geometry }
                $polyline = Get-CurveStrokes $curve $frame
                $layers.section[(Get-PolylineKey $polyline)] = $polyline
            }
        }
        if ($layers.section.Count -eq 0) { throw "No native cut-boundary evidence was returned for '$($View.Name)'." }
    }
    # A projected whole stroke with the same canonical coordinates belongs to
    # the stronger layer. Distinct segmentations are kept for external audit.
    foreach ($key in $layers.section.Keys) { $layers.visible.Remove($key); $layers.hidden.Remove($key) }
    foreach ($key in $layers.visible.Keys) { $layers.hidden.Remove($key) }
    $evidence = [ordered]@{ direction = $frame.direction; up = $frame.up; scale = $View.Scale; scope = $scope;
                           status = 'exact'; section = $section; polylines = @{ visible = @($layers.visible.Values);
                           hidden = @($layers.hidden.Values); section = @($layers.section.Values) } }
    if ($TopAssociation) { $evidence.native_projected_occurrences = @($owners | Sort-Object) }
    if ($CurveAudit) {
        $audit.native_curves = $curves.Count
        $audit.exported_strokes = @{ visible = $layers.visible.Count; hidden = $layers.hidden.Count; section = $layers.section.Count }
        $evidence.native_curve_audit = $audit
    }
    return $evidence
}

function Assert-NativeBomFilter($Parts, [string]$Name) {
    $filter = $Parts.FilterSettings
    $audit = [ordered]@{ expected_representation = $Name; enabled = [bool]$filter.Enabled; count = $filter.Count }
    if ($script:topPilot) { $script:report.native_bom_filter_diagnostic = $audit }
    if (-not $audit.enabled -or $audit.count -ne 1) { throw 'The native parts list needs one active drawing-level filter.' }
    $item = $filter.Item(1)
    $audit.filter_type = [int]$item.FilterItemType
    if ($audit.filter_type -ne 125953) { throw 'The drawing-level filter must be the assembly design-view filter.' }
    # PartsListFilterItem.Enabled only applies to items inherited from a style.
    $options = $item.Options
    $keys = @(for ($i = 1; $i -le $options.Count; $i++) { [string]$options.Name($i) })
    $audit.option_keys = $keys
    if ('AssemblyViewRepresentation' -cnotin $keys -or 'LimitQTYToVisibleComponentsOnly' -cnotin $keys) {
        throw 'The native design-view filter is missing its representation or visible-only quantity option.'
    }
    $representation = $options.Item('AssemblyViewRepresentation')
    $qtyOption = $options.Item('LimitQTYToVisibleComponentsOnly')
    $audit.representation_value_type = if ($null -ne $representation) { $representation.GetType().FullName }
    $audit.representation = if ($representation -is [string]) { $representation } else { [string]$representation.Name }
    $audit.visible_only_option_type = if ($null -ne $qtyOption) { $qtyOption.GetType().FullName }
    if ($qtyOption -is [ValueType] -or $qtyOption -is [string]) { $audit.visible_only_option = $qtyOption }
    if ($audit.representation -cne $Name -or $qtyOption -isnot [bool] -or -not $qtyOption) {
        throw "The native parts list is not quantity-filtered to '$Name'. Read back DVR '$($audit.representation)' and Adjust QTY '$($audit.visible_only_option)'."
    }
}

function Get-NativeBom($Sheet, $Parts, [string]$AuditStage, [int]$AuditSheet) {
    $items = [ordered]@{}
    $drawingView = $Sheet.DrawingViews.Item(1)
    $name = [string]$drawingView.DesignViewRepresentation
    $document = $drawingView.ReferencedDocumentDescriptor.ReferencedDocument
    if ($Parts.ReferencedDocumentDescriptor.ReferencedDocument.FullFileName -ine $document.FullFileName -or $Parts.Level -ne 46594) {
        throw "Sheet '$($Sheet.Name)' has no parts-only BOM linked to its top assembly."
    }
    Assert-NativeBomFilter $Parts $name
    $qtyColumn = 0
    for ($i = 1; $i -le $Parts.PartsListColumns.Count; $i++) {
        if ($Parts.PartsListColumns.Item($i).PropertyType -eq 45575) { $qtyColumn = $i; break }
    }
    if (-not $qtyColumn) { throw 'The native parts list template needs the QTY column.' }
    $partRows = $Parts.PartsListRows
    $rowCount = $partRows.Count
    for ($i = 1; $i -le $rowCount; $i++) {
        if ($AuditStage -and $i -gt 1 -and ($i-1) % 500 -eq 0) {
            Write-PairedAuditProgress "$AuditStage BOM sheet $AuditSheet rows $($i-1)/$rowCount"
        }
        $row = $partRows.Item($i)
        if (-not $row.Visible) { continue }
        [int]$qty = 0
        $rows = $row.ReferencedRows
        $quantity = $row.Item($qtyColumn)
        if ($rows.Count -ne 1 -or $quantity.Static -ne $false -or
            -not [int]::TryParse([string]$quantity.Value, [ref]$qty) -or $qty -le 0) {
            throw 'A visible native BOM row needs one source definition and a live positive integer visible quantity.'
        }
        $definitions = $rows.Item(1).BOMRow.ComponentDefinitions
        if ($definitions.Count -ne 1) { throw 'The native BOM must keep each benchmark definition separate.' }
        $id = [IO.Path]::GetFullPath($definitions.Item(1).Document.FullFileName)
        if ($items.Contains($id)) { throw "Duplicate native BOM definition: $id." }
        $items[$id] = $qty
    }
    $module = Get-LinkedTopModule $document ($name.Substring('OpusDrawing_'.Length))
    $expected = @{}
    foreach ($leaf in $module.SubOccurrences) {
        $path = [IO.Path]::GetFullPath($leaf.ReferencedDocumentDescriptor.ReferencedDocument.FullFileName)
        $expected[$path] += 1
    }
    if ($expected.Count -ne $items.Count) { throw 'The filtered BOM does not match the native module definitions.' }
    foreach ($id in $expected.Keys) {
        if ($items[$id] -ne $expected[$id]) { throw "Filtered quantity for '$id' is incorrect." }
    }
    return $items
}

function Get-DefinitionId([string]$Path) {
    $name = [IO.Path]::GetFileNameWithoutExtension($Path)
    if ($name -cnotmatch '^([a-z]+)-([0-9]{4})$') { throw "Unexpected native fixture definition '$name'." }
    return "$($Matches[1]):$($Matches[2])"
}

function Get-NativeBomQuantitiesByDefinition([Collections.IDictionary]$BomBySheet) {
    $bySheet = [ordered]@{}
    foreach ($sheet in $BomBySheet.Keys) {
        $rows = $BomBySheet[$sheet]
        $quantities = [ordered]@{}
        foreach ($path in ($rows.Keys | Sort-Object)) {
            $definition = Get-DefinitionId $path
            if ($quantities.Contains($definition)) {
                throw "Sheet '$sheet' has multiple native BOM paths for definition '$definition'."
            }
            $quantities[$definition] = $rows[$path]
        }
        $bySheet[$sheet] = $quantities
    }
    return ,$bySheet
}

function Test-NativeDrawingSheetValuesEqual([Collections.IDictionary]$Before, [Collections.IDictionary]$After) {
    if ($Before.Count -ne $After.Count) { return $false }
    foreach ($sheet in $Before.Keys) {
        if (-not $After.Contains($sheet)) { return $false }
        $oldRows = $Before[$sheet]
        $newRows = $After[$sheet]
        if ($oldRows.Count -ne $newRows.Count) { return $false }
        foreach ($key in $oldRows.Keys) {
            if (-not $newRows.Contains($key) -or $oldRows[$key] -cne $newRows[$key]) {
                return $false
            }
        }
    }
    return $true
}

function Get-Annotations($Document, [bool]$ReadBomWitness = $true, [string]$AuditStage) {
    $dimensions, $bom, $balloons = [ordered]@{}, [ordered]@{}, [ordered]@{}
    for ($i = 1; $i -le $Document.Sheets.Count; $i++) {
        $sheet = $Document.Sheets.Item($i)
        $id = 's{0:00}' -f $i
        $dims = $sheet.DrawingDimensions.GeneralDimensions
        $dimensionCount = [int]$dims.Count
        if ($dimensionCount -ne 1) { throw "Sheet $id needs the single native sled witness; exposed native dimensions: $dimensionCount." }
        $dimension = $dims.Item(1)
        if (-not $dimension.Attached) { throw "Sheet $id dimension is not attached to native geometry." }
        $model = 10 * $dimension.ModelValue
        Assert-Near $model 45 0.000001 "$id measured sled witness (mm)"
        $dimensions["$id-sled-x"] = $model
        if ($sheet.PartsLists.Count -ne 1) { throw "Sheet $id needs a native parts list." }
        $parts = $sheet.PartsLists.Item(1)
        if ($TopAssociation) {
            if ($parts.PartsListRows.Count -eq 0) { throw "Sheet $id has no native parts-list rows." }
            if ($sheet.Balloons.Count -ne 1) { throw "Sheet $id needs one native sled balloon." }
            $balloon = $sheet.Balloons.Item(1)
            if (-not $balloon.Attached -or $balloon.ParentView.Name -cne "$id-top" -or $balloon.BalloonValueSets.Count -ne 1) {
                throw "Sheet $id does not have a single attached native balloon of its top view."
            }
            $value = $balloon.BalloonValueSets.Item(1)
            if ($value.Static -or $value.OverrideValue -or -not $value.Value) {
                throw "Sheet $id balloon needs a live item number from the parts list."
            }
            $balloons[$id] = @{ item_number = [string]$value.Value }
            if ($ReadBomWitness) { $bom[$id] = Get-NativeBom $sheet $parts $AuditStage $i }
            if ($ReadBomWitness) {
                $top = $balloon.ParentView
                $assembly = $top.ReferencedDocumentDescriptor.ReferencedDocument
                $module = Get-LinkedTopModule $assembly ($top.DesignViewRepresentation.Substring('OpusDrawing_'.Length))
                $sled = $module.SubOccurrences | Where-Object Name -ceq 'sled'
                $source = $sled.ReferencedDocumentDescriptor.ReferencedDocument.FullFileName
                $definitions = $value.ReferencedRow.BOMRow.ComponentDefinitions
                if ($definitions.Count -ne 1 -or $definitions.Item(1).Document.FullFileName -ine $source -or
                    -not $bom[$id].Contains($source)) {
                    throw "Sheet $id balloon does not reference the native sled BOM item."
                }
                $balloons[$id].occurrence = "$($module.Name):sled"
                $balloons[$id].definition = Get-DefinitionId $source
                if ($AuditStage) { Write-PairedAuditProgress "$AuditStage annotations sheet $i complete" }
            }
            continue
        }
        $rows = [Collections.Generic.List[object]]::new()
        for ($r = 1; $r -le $parts.PartsListRows.Count; $r++) {
            $row = $parts.PartsListRows.Item($r)
            if (-not $row.Visible) { continue }
            $cells = for ($c = 1; $c -le $parts.PartsListColumns.Count; $c++) { [string]$row.Item($c).Value }
            $rows.Add(@($cells))
        }
        if ($rows.Count -eq 0) { throw "Sheet $id has no visible BOM rows." }
        $bom[$id] = $rows.ToArray()
    }
    return @{ dimensions = $dimensions; bom = $bom; balloons = $balloons }
}

function Capture-Drawing($Document, $Views, $PlanViews, $Geometry, [string]$AuditStage) {
    $native = [ordered]@{}
    $scopeAudit = @{ top_names = $null; representations = [ordered]@{} }
    $ready = Get-Readiness $Document $Views
    if ($ready.document_requires_update -or $ready.unfinished.Count -ne 0) { throw 'Cannot capture a stale or raster drawing.' }
    if ($AuditStage) { Write-PairedAuditProgress "$AuditStage view capture start" }
    foreach ($name in $Views.Keys) {
        $native[$name] = Get-ViewEvidence $Views[$name] $PlanViews[$name] $Geometry $scopeAudit
        if ($AuditStage) { Write-PairedAuditProgress "$AuditStage views $($native.Count)/$($Views.Count)" }
    }
    if ($AuditStage) { Write-PairedAuditProgress "$AuditStage annotation audit start" }
    $annotations = Get-Annotations $Document $true $AuditStage
    $result = [ordered]@{ dimensions_mm = $annotations.dimensions; bom_cells = $annotations.bom; views = $native }
    if ($TopAssociation) {
        $result.native_design_view_scopes = $scopeAudit.representations
        $result.balloons = $annotations.balloons
        $result.bom_quantities = Get-NativeBomQuantitiesByDefinition $annotations.bom
    }
    return $result
}

function Get-BaselineWitnessHash($Witness) {
    $json = ConvertTo-Json -InputObject $Witness -Depth 30 -Compress
    $hash = [Security.Cryptography.SHA256]::Create()
    try {
        return [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($json))).Replace('-', '').ToLowerInvariant()
    } finally { $hash.Dispose() }
}

function Get-PairedTopInventoryReport($WarmInventory, [bool]$Reused, [int]$LiveLinks, [string[]]$SelectedModules) {
    $result = [ordered]@{}
    foreach ($name in $WarmInventory.Keys) { $result[$name] = $WarmInventory[$name] }
    $result.verification_reused = $Reused
    $result.live_selected_native_direct_links = $LiveLinks
    $result.native_direct_descriptor_count = $WarmInventory.modules
    if ($Reused) { $result.live_selected_module_ids = $SelectedModules }
    $result.warm_native_direct_witness_sha256 = Get-BaselineWitnessHash $WarmInventory
    return $result
}

function Get-PairedDirectTopInventory($Document, $Views, $PlanViews, $Inventory, $WarmInventory) {
    $seal = $Inventory.seal
    $count = [int]$seal.module_count
    if ($WarmInventory -isnot [Collections.IDictionary] -or $count -ne 5000 -or
        $WarmInventory.modules -ne $count -or $WarmInventory.verified_native_direct_links -ne $count -or
        $WarmInventory.leaf_occurrences -ne $seal.leaf_occurrence_count -or
        $WarmInventory.recursive_documents -ne $count + $seal.unique_definition_count -or
        $WarmInventory.closure_sha256 -cne $seal.closure_sha256 -or
        $WarmInventory.inventory_sha256 -cne $Inventory.inventory_sha256) {
        throw 'The qualified warm baseline is missing the full verified native direct-top inventory.'
    }
    if ($Document.IsOpenExpress) {
        throw 'A paired measure requires the actual native top assembly to be open in full mode.'
    }
    $occurrences = $Document.ComponentDefinition.Occurrences
    if ($occurrences.Count -ne $count -or $Document.ReferencedDocumentDescriptors.Count -ne $count) {
        throw 'The open native top assembly no longer has the verified occurrence and direct-descriptor counts.'
    }
    if (-not $Document.Open) { throw 'The native root has no open full document for the paired measure.' }

    $selected = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    $moduleFolder = Join-Path $Inventory.root 'modules'
    foreach ($viewName in $Views.Keys) {
        $module = [string]$PlanViews[$viewName].module
        if ($module -cnotmatch '^m[0-9]{5}$' -or [int]$module.Substring(1) -ge $count) {
            throw "The selected native module for '$viewName' is outside the sealed topology."
        }
        if (-not $selected.Add($module)) { continue }
        $occurrence = $occurrences.ItemByName($module)
        if ($null -eq $occurrence -or $occurrence.Name -cne $module -or $occurrence.Suppressed) {
            throw "The selected native module '$module' was not found uniquely and unsuppressed."
        }
        $descriptor = $occurrence.ReferencedDocumentDescriptor.ReferencedFileDescriptor
        if ($null -eq $descriptor -or $descriptor.ReferenceMissing -or
            $descriptor.FullFileName -ine (Join-Path $moduleFolder "$module.iam")) {
            throw "Unexpected native module file link for paired selection '$module'."
        }
    }
    if ($selected.Count -ne 20) { throw 'A paired measure needs all 20 registered native drawing modules.' }

    # Warm checked 5,000 distinct in-range names, which establishes the exact
    # name set for the pinned source. Edited design-view XML still gets parsed.
    $script:sealedTopNames = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    for ($i = 0; $i -lt $count; $i++) { [void]$script:sealedTopNames.Add(('m{0:00000}' -f $i)) }
    return Get-PairedTopInventoryReport $WarmInventory $true $selected.Count @($selected | Sort-Object -CaseSensitive)
}

function Assert-PairedBaselineReadiness($Document, $Views, $PlanViews, $Geometry, $Witness) {
    if ($Witness.views.Count -ne 120 -or $Witness.native_design_view_scopes.Count -ne 20 -or
        $Witness.dimensions_mm.Count -ne 20 -or $Witness.balloons.Count -ne 20 -or $Witness.bom_quantities.Count -ne 20) {
        throw 'The paired baseline witness is incomplete.'
    }
    # Reuse the qualified immutable DVR mask. Re-read the linked source leaf
    # defaults into a local map, and always recheck each actual view association.
    $representations = [ordered]@{}
    foreach ($name in $Witness.native_design_view_scopes.Keys) {
        $proof = $Witness.native_design_view_scopes[$name]
        if ($proof.confirmed_hidden_siblings -ne 4999 -or $proof.native_xml_sha256 -in @('', $null)) {
            throw "Incomplete native baseline scope proof for '$name'."
        }
        $representations[$name] = [ordered]@{
            module = $proof.module; selected_leaf_overrides = $proof.selected_leaf_overrides
        }
    }
    $scopeAudit = @{ top_names = $script:sealedTopNames; representations = $representations }
    $checkedViews = 0
    foreach ($name in $Views.Keys) {
        $expected = $PlanViews[$name]
        $view = $Views[$name]
        $saved = $Witness.views[$name]
        $repName = Get-DesignViewName $expected.module
        if ($saved.status -cne 'exact' -or -not $representations.Contains($repName) -or
            $representations[$repName].module -cne $expected.module) {
            throw "The qualified baseline has no exact witness for '$name'."
        }
        $scope = Get-ModuleScope $view $expected $scopeAudit
        if (($scope -join '|') -cne ($saved.scope -join '|')) { throw "The actual baseline scope changed for '$name'." }
        $frame = Get-Frame $view $expected $Geometry
        for ($i = 0; $i -lt 3; $i++) {
            Assert-Near $frame.direction[$i] $saved.direction[$i] 0.000001 "$name paired baseline direction"
            Assert-Near $frame.up[$i] $saved.up[$i] 0.000001 "$name paired baseline up"
        }
        Assert-Near $view.Scale $saved.scale 0.000001 "$name paired baseline scale"
        [void](Get-SectionWitness $view $expected)
        $checkedViews++
        Write-PairedAuditProgress "baseline checks $checkedViews/$($Views.Count)"
    }
    # A hidden reopen can leave native dimension collections unmaterialized
    # even though the saved view reports exact. Resolve the affected old view
    # before the source edit, using its native geometry and sealed scope.
    $materialized = [Collections.Generic.List[object]]::new()
    $report.baseline_annotation_materialization = $materialized
    for ($i = 1; $i -le 20; $i++) {
        $sheet = $Document.Sheets.Item($i)
        $count = [int]$sheet.DrawingDimensions.GeneralDimensions.Count
        if ($count -ne 0) { continue }
        $name = ('s{0:00}-top' -f $i)
        [void](Get-ViewEvidence $Views[$name] $PlanViews[$name] $Geometry $scopeAudit)
        $after = [int]$sheet.DrawingDimensions.GeneralDimensions.Count
        $materialized.Add([ordered]@{ view = $name; dimensions_before = $count; dimensions_after = $after })
        Write-PairedAuditProgress "baseline annotation materialization sheet $i complete"
    }
    $annotations = Get-Annotations $Document $false
    for ($i = 1; $i -le 20; $i++) {
        $id = 's{0:00}' -f $i
        $dimension = "$id-sled-x"
        Assert-Near $annotations.dimensions[$dimension] $Witness.dimensions_mm[$dimension] 0.000001 "$id paired baseline dimension"
        if ($annotations.balloons[$id].item_number -cne $Witness.balloons[$id].item_number) {
            throw "The actual baseline balloon item changed on '$id'."
        }
        $sheet = $Document.Sheets.Item($i)
        Assert-NativeBomFilter $sheet.PartsLists.Item(1) (Get-DesignViewName $PlanViews["$id-top"].module)
        Write-PairedAuditProgress "baseline annotation check sheet $i complete"
    }
}

function Confirm-ResolvedBaseline($Document, $Views) {
    $prior = Get-Readiness $Document $Views
    $setup = [ordered]@{ before = $prior; resolved_view_count = 0; refreshed = $false; elapsed_ms = 0.0 }
    $report.baseline_after_source_resolution = $setup
    if (-not $prior.document_requires_update -and -not $prior.unfinished.Count) { return }

    # Native geometry/annotation reads can initialize saved views lazily.
    # Resolve the unchanged drawing here, before changing the bolt dimension.
    Set-NativeOperation 'settle the unchanged saved drawing before editing the source'
    Write-PairedAuditProgress 'unchanged baseline stabilization start'
    $clock = [Diagnostics.Stopwatch]::StartNew()
    try {
        foreach ($name in $prior.unfinished) {
            $curves = $Views[$name].DrawingCurves()
            if ($null -ne $curves) { [void]$curves.Count }
            $setup.resolved_view_count++
            Write-PairedAuditProgress "unchanged baseline resolved $($setup.resolved_view_count)/$($prior.unfinished.Count)"
        }
        $state = Get-Readiness $Document $Views
        if ($state.document_requires_update -or $state.unfinished.Count) {
            $setup.refreshed = $true
            if (-not $Document.Update2($false)) { throw 'Could not settle the unchanged native drawing.' }
            try { $state = Wait-Exact $Document $Views $clock 900000 }
            catch [TimeoutException] { throw 'The unchanged drawing did not finish initializing before the source edit.' }
        }
        $setup.after = $state
        Write-PairedAuditProgress 'unchanged baseline stabilization complete'
    } finally {
        $clock.Stop()
        $setup.elapsed_ms = $clock.Elapsed.TotalMilliseconds
    }
}

function Open-PairedSource($App, [string]$Path) {
    $document = $App.Documents.Open($Path, $false)
    if ($null -eq $document -or -not $document.Open -or $document.FullFileName -ine $Path) {
        throw "The paired source did not open at the registered path: '$Path'."
    }
    return $document
}

function Get-LinkedModules($Views, [int]$ExpectedCount) {
    $modules = [ordered]@{}
    foreach ($view in $Views.Values) {
        $document = $view.ReferencedDocumentDescriptor.ReferencedDocument
        if ($TopAssociation) {
            $name = ([string]$view.DesignViewRepresentation).Substring('OpusDrawing_'.Length)
            $document = (Get-LinkedTopModule $document $name).ReferencedDocumentDescriptor.ReferencedDocument
        }
        $modules[$document.FullFileName] = $document
    }
    if ($modules.Count -ne $ExpectedCount) { throw "Expected $ExpectedCount distinct native module IAM links." }
    return $modules
}

function Test-LinkedBolt($Modules, [string]$NativeBolt) {
    foreach ($module in $Modules.Values) {
        $references = $module.ReferencedDocuments
        $found = $false
        $count = $references.Count
        for ($i = 1; $i -le $count; $i++) {
            if ($references.Item($i).FullFileName -ieq $NativeBolt) { $found = $true; break }
        }
        if (-not $found) { throw "Module '$([IO.Path]::GetFileName($module.FullFileName))' is not linked to the common bolt definition." }
    }
}

function Read-BoltVolume($Bolt) {
    return ([double]$Bolt.ComponentDefinition.MassProperties.Volume) * 1000.0
}

function Get-AddedFixtureDocuments($App, $Existing, [string]$Prefix, [string]$DrawingPath) {
    $owned = [Collections.Generic.List[string]]::new()
    $documents = $App.Documents
    $count = $documents.Count
    for ($i = $count; $i -ge 1; $i--) {
        $item = $documents.Item($i)
        if (-not $item.Open) { continue }
        $path = $item.FullFileName
        if ($path -and -not $Existing.Contains($path) -and
            ($path -ieq $DrawingPath -or $path.StartsWith($Prefix, [StringComparison]::OrdinalIgnoreCase))) {
            $owned.Add($path)
        }
    }
    return ,$owned.ToArray()
}

function Add-BaseView($App, $Sheet, $Module, $Expected, [string]$Id, [double]$X, [double]$Y) {
    $geo = $App.TransientGeometry
    $camera = $App.TransientObjects.CreateCamera()
    $camera.SceneObject = $Module.ComponentDefinition
    $offset = Get-ModuleOffset $Expected
    $camera.Target = $geo.CreatePoint((10 + $offset[0]), (6 + $offset[1]), 1.6)
    $camera.Eye = $geo.CreatePoint((10 + $offset[0] - 50*$Expected.direction[0]), (6 + $offset[1] - 50*$Expected.direction[1]),
                                   (1.6 - 50*$Expected.direction[2]))
    $camera.UpVector = $geo.CreateUnitVector($Expected.up[0], $Expected.up[1], $Expected.up[2])
    $camera.Perspective = $false
    if ($TopAssociation) {
        $options = $App.TransientObjects.CreateNameValueMap()
        $options.Add('DesignViewRepresentation', (Get-DesignViewName $Expected.module))
        $options.Add('DesignViewAssociative', $true)
        $view = $Sheet.DrawingViews.AddBaseView($Module, $geo.CreatePoint2d($X, $Y), [double]$Expected.scale,
                                               10763, $HiddenDrawingViewStyle, '', $camera, $options)
    } else {
        $view = $Sheet.DrawingViews.AddBaseView($Module, $geo.CreatePoint2d($X, $Y), [double]$Expected.scale,
                                               10763, $HiddenDrawingViewStyle, '', $camera)
    }
    $view.Name = $Id
    $view.DisplayTangentEdges = $false
    $view.ShowLabel = $false
    return $view
}

function Find-DrawingIntent($Sheet, $View, $Expected, [string]$Role = '') {
    $curves = $View.DrawingCurves()
    for ($i = 1; $i -le $curves.Count; $i++) {
        $curve = $curves.Item($i)
        if ($Role -and $curve.ModelGeometry.ContainingOccurrence.Name -cne $Role) { continue }
        for ($j = 1; $j -le $curve.Segments.Count; $j++) {
            $segment = $curve.Segments.Item($j)
            if (-not $segment.Visible -or $segment.HiddenLine) { continue }
            foreach ($point in @($segment.StartPoint, $segment.EndPoint)) {
                if ($null -eq $point) { continue }
                $dx = $point.X - $Expected.X; $dy = $point.Y - $Expected.Y
                if ($dx*$dx + $dy*$dy -le 1e-10) { return $Sheet.CreateGeometryIntent($curve, $point) }
            }
        }
    }
    throw 'Could not associate the required native dimension with a projected real edge endpoint.'
}

function Add-DiscoverySection($Document, $Sheet, $Top, $App, $Expected) {
    $geo = $App.TransientGeometry
    $left = $Top.ModelToSheetSpace($geo.CreatePoint(-1, 6, 0))
    $right = $Top.ModelToSheetSpace($geo.CreatePoint(21, 6, 0))
    $reason = $null
    foreach ($position in @((22.0, 21.4), (22.0, 10.0))) {
        foreach ($reverse in @($false, $true)) {
            $sketch = $Top.Sketches.Add()
            $view = $null
            $sketch.Edit()
            try {
                $a = $sketch.SheetToSketchSpace($left)
                $b = $sketch.SheetToSketchSpace($right)
                if ($reverse) { [void]$sketch.SketchLines.AddByTwoPoints($b, $a) }
                else { [void]$sketch.SketchLines.AddByTwoPoints($a, $b) }
            } finally { $sketch.ExitEdit() }
            try {
                $view = $Sheet.DrawingViews.AddSectionView($Top, $sketch, $geo.CreatePoint2d($position[0], $position[1]),
                                                          $HiddenDrawingViewStyle, .5, $false, 's01-section-y', $true, $true)
                $view.Name = 's01-section-y'
                $view.DisplayTangentEdges = $false
                $view.ShowLabel = $false
                $view.DisplayHatching = $true
                if (-not $Document.Update2($false)) { throw 'Section update failed.' }
                [void](Get-Frame $view $Expected $geo)
                [void](Get-SectionWitness $view $Expected)
                return $view
            } catch {
                $reason = $_.Exception.Message
                if ($null -ne $view) { try { $view.Delete() } catch {} }
                try { $sketch.Delete() } catch {}
            }
        }
    }
    throw "Could not verify the saved native section direction and cut: $reason"
}

function Populate-Discovery($App, $Document, $Module, $PlanViews) {
    if ($Document.Sheets.Count -ne 1) { throw 'Use a template with one empty native drawing sheet.' }
    $sheet = $Document.Sheets.Item(1)
    if ($sheet.DrawingViews.Count -or $sheet.PartsLists.Count -or $sheet.DrawingDimensions.GeneralDimensions.Count) {
        throw 'The template sheet already contains geometry or annotations.'
    }
    $sheet.Size = 9996       # kA3DrawingSheetSize
    $sheet.Orientation = 10242  # kLandscapePageOrientation
    $geo = $App.TransientGeometry
    $views = [ordered]@{}
    $layout = [ordered]@{ 's01-front' = (6.8,21.4); 's01-top' = (6.8,14.0);
                          's01-right' = (20.7,14.0); 's01-rear' = (34.7,21.4) }
    foreach ($id in $layout.Keys) {
        $position = $layout[$id]
        $views[$id] = Add-BaseView $App $sheet $Module $PlanViews[$id] $id $position[0] $position[1]
    }
    if (-not $Document.Update2($false)) { throw 'Base view update failed.' }
    [void](Wait-Exact $Document $views ([Diagnostics.Stopwatch]::StartNew()))
    $top = $views['s01-top']
    if (-not $BaseOnly) {
        $views['s01-section-y'] = Add-DiscoverySection $Document $sheet $top $App $PlanViews['s01-section-y']
        [void](Wait-Exact $Document $views ([Diagnostics.Stopwatch]::StartNew()))
    }
    $origin = $top.ModelToSheetSpace($geo.CreatePoint(0, 0, 1.2))
    $sled = $top.ModelToSheetSpace($geo.CreatePoint(4.5, 2, 3.2))
    $first = Find-DrawingIntent $sheet $top $origin
    $second = Find-DrawingIntent $sheet $top $sled
    [void]$sheet.DrawingDimensions.GeneralDimensions.AddLinear($geo.CreatePoint2d(4.5, 9.4), $first, $second, 60162)
    [void]$sheet.PartsLists.Add($top, $geo.CreatePoint2d(23, 9.4))
    if (-not $Document.Update2($false)) { throw 'Dimension or parts list update failed.' }
    [void](Wait-Exact $Document $views ([Diagnostics.Stopwatch]::StartNew()))
    return $views
}

function Add-TopSection($Document, $Sheet, $Top, $App, $Expected, [string]$Id, $Position) {
    $geo = $App.TransientGeometry
    $offset = Get-ModuleOffset $Expected
    $x, $y = $offset[0], $offset[1]
    if ($Expected.section.normal[0] -eq 1) {
        $points = @($geo.CreatePoint(($x+10), ($y-1), 0), $geo.CreatePoint(($x+10), ($y+13), 0))
    } else {
        $points = @($geo.CreatePoint(($x-1), ($y+6), 0), $geo.CreatePoint(($x+21), ($y+6), 0))
    }
    $a = $Top.ModelToSheetSpace($points[0]); $b = $Top.ModelToSheetSpace($points[1])
    $cx = ($a.X + $b.X)/2; $cy = ($a.Y + $b.Y)/2
    $dx = $b.X - $a.X; $dy = $b.Y - $a.Y
    $reasons = [Collections.Generic.List[string]]::new()
    foreach ($side in @(1, -1)) {
        $sketch = $Top.Sketches.Add()
        $view = $null
        $sketch.Edit()
        try { [void]$sketch.SketchLines.AddByTwoPoints($sketch.SheetToSketchSpace($a), $sketch.SheetToSketchSpace($b)) }
        finally { $sketch.ExitEdit() }
        try {
            $placement = $geo.CreatePoint2d(($cx - $side*$dy), ($cy + $side*$dx))
            $view = $Sheet.DrawingViews.AddSectionView($Top, $sketch, $placement, $HiddenDrawingViewStyle,
                                                      [double]$Expected.scale, $false, $Id, $true, $true)
            $view.Name = $Id
            $view.DisplayTangentEdges = $false
            $view.DisplayHatching = $true
            if (-not $view.DesignViewAssociative -or $view.DesignViewRepresentation -cne $Top.DesignViewRepresentation) {
                $view.SetDesignViewRepresentation($Top.DesignViewRepresentation, $true)
            }
            $view.Aligned = $false
            $view.Position = $geo.CreatePoint2d($Position[0], $Position[1])
            if (-not $Document.Update2($false)) { throw 'Native section update failed.' }
            $direction = Get-CameraDirection $view
            $dot = $direction[0]*$Expected.direction[0] + $direction[1]*$Expected.direction[1] +
                   $direction[2]*$Expected.direction[2]
            if ($dot -lt -0.999999) {
                $view.ReverseDirection()
                if (-not $Document.Update2($false)) { throw 'Native section reversal failed.' }
            }
            $basis = Get-ProjectionBasis $view $Expected $geo
            $angle = [Math]::Atan2($basis.h[1], $basis.h[0])
            if ([Math]::Abs($angle) -gt 0.000001) {
                $view.Rotation = $view.Rotation - $angle
                if (-not $Document.Update2($false)) { throw 'Native section view rotation failed.' }
            }
            [void](Get-Frame $view $Expected $geo)
            [void](Get-SectionWitness $view $Expected)
            return $view
        } catch {
            $reasons.Add("side ${side}: $($_.Exception.Message)")
            if ($null -ne $view) { try { $view.Delete() } catch {} }
            try { $sketch.Delete() } catch {}
        }
    }
    throw "Could not verify native section '$Id': $($reasons -join ' | ')"
}

function Prepare-TopAssembly($App, $PlanViews, [string]$Source, [string]$Destination, [int]$SheetCount) {
    if (-not $UsePreparedTop -and [IO.File]::Exists($Destination)) { throw "Use a fresh native fixture copy; '$Destination' already exists." }
    $options = $App.TransientObjects.CreateNameValueMap()
    $options.Add('ExpressModeBehavior', 'OpenFull')
    Write-TopLoadMilestone $App 'before opening source'
    Set-NativeOperation 'open native top assembly with OpenFull'
    $document = $App.Documents.OpenWithOptions($Source, $options, (-not $UsePreparedTop -and -not $HiddenTopSource))
    Write-TopLoadMilestone $App 'after opening source'
    if ($HiddenTopSource) {
        if ($document.IsOpenExpress -or $document.Views.Count -ne 0) { throw 'Expected a hidden full native source.' }
    } else { [void](Get-TopInventory $document $App 'source') }
    Set-NativeOperation 'read native design view manager'
    $definition = $document.ComponentDefinition
    $manager = $definition.RepresentationsManager
    $modules = @(for ($sheet = 1; $sheet -le $SheetCount; $sheet++) { $PlanViews[('s{0:00}-top' -f $sheet)] })
    $firstModule = $modules[0].module
    foreach ($expected in $modules) {
        Set-NativeOperation "resolve native top occurrence $($expected.module)"
        $occurrence = Get-LinkedTopModule $document $expected.module
        $translation = $occurrence.Transformation.Translation
        $offset = Get-ModuleOffset $expected
        Assert-Near $translation.X $offset[0] 0.0000001 'top module X placement (cm)'
        Assert-Near $translation.Y $offset[1] 0.0000001 'top module Y placement (cm)'
        Assert-Near $translation.Z 0 0.0000001 'top module Z placement (cm)'
        $repName = Get-DesignViewName $expected.module
        if ($UsePreparedTop) {
            Set-NativeOperation "read saved native design view $repName"
            $existing = $manager.DesignViewRepresentations.Item($repName)
            if ($existing.Name -cne $repName) { throw "Missing expected design view '$repName'." }
            continue
        }
        $initialScope = $HiddenTopSource -and $expected.module -ceq $firstModule
        if ($initialScope) { Write-TopLoadMilestone $App 'before initial visibility changes' }
        Set-NativeOperation "add native design view $repName"
        $representation = $manager.DesignViewRepresentations.Add($repName, $false)
        Set-NativeOperation "activate native design view $repName"
        $representation.Activate()
        Set-NativeOperation "hide all components of native design view $repName"
        $representation.HideAll()
        if ($initialScope) { Write-TopLoadMilestone $App 'after initial HideAll' }
        $visible = $App.TransientObjects.CreateObjectCollection()
        $visible.Add($occurrence)
        Set-NativeOperation "show native top occurrence $($expected.module) only"
        $representation.SetVisibilityOfOccurrences($visible, $true)
        if ($initialScope) {
            Write-TopLoadMilestone $App 'after selecting the initial module'
            [void](Get-TopInventory $document $App 'scoped source')
        }
    }
    if ($UsePreparedTop) {
        if (-not $definition.BOM.PartsOnlyViewEnabled) { throw 'A prepared top source needs its saved parts-only BOM view enabled.' }
        return $document
    }
    if ($HiddenTopSource) {
        Set-NativeOperation 'add dedicated one-module default for the hidden drawing source'
        $default = $manager.DesignViewRepresentations.Add('OpusDrawing_ScopedOpen', $false)
        $default.Activate()
        $default.HideAll()
        $visible = $App.TransientObjects.CreateObjectCollection()
        $visible.Add((Get-LinkedTopModule $document $firstModule))
        $default.SetVisibilityOfOccurrences($visible, $true)
        Write-TopLoadMilestone $App 'after selecting the saved one-module default'
    } else {
        # The separate source needs its own default, with no stale handle to a
        # representation in the original document context.
        Set-NativeOperation 'add all-modules design view for the dedicated drawing source'
        $allModules = $manager.DesignViewRepresentations.Add('OpusDrawing_AllModules', $false)
        Set-NativeOperation 'activate all-modules design view'
        $allModules.Activate()
        Set-NativeOperation 'show all modules in the default drawing-source design view'
        $allModules.ShowAll()
    }
    Set-NativeOperation 'enable native parts-only BOM'
    $definition.BOM.PartsOnlyViewEnabled = $true
    Write-TopLoadMilestone $App 'after enabling the parts-only BOM'
    Set-NativeOperation 'refresh native top assembly'
    if (-not $document.Update2($false)) { throw 'The top assembly could not update after creating its design views.' }
    Write-TopLoadMilestone $App 'after updating the source'
    Set-NativeOperation 'save native top drawing source'
    $document.SaveAs($Destination, $false)
    if ($null -ne $script:largeDrawingInventory) {
        if ($document.FullFileName -ine $Destination) { throw 'Inventor did not adopt the separate native drawing-source path.' }
        [void](Get-TopInventory $document $App 'saved drawing source')
        $script:report.native_inventory_binding = Save-DrawingSourceBinding $script:largeDrawingInventory $Destination
    }
    if ($HiddenTopSource) {
        $script:report.native_saved_default_design_view = [string]$manager.ActiveDesignViewRepresentation.Name
        if ($script:report.native_saved_default_design_view -cne 'OpusDrawing_ScopedOpen') {
            throw 'The native drawing source did not retain the saved sparse default view.'
        }
    }
    Write-TopLoadMilestone $App 'after saving the dedicated source'
    return $document
}

function Populate-TopDrawing($App, $Document, $TopAssembly, $PlanViews, [int]$SheetCount) {
    if ($Document.Sheets.Count -ne 1) { throw 'Use a template with one empty native drawing sheet.' }
    $geo = $App.TransientGeometry
    $layout = [ordered]@{ front = (6.8,23.2); top = (6.8,14.0); right = (20.7,14.0); rear = (34.7,23.2) }
    for ($number = 1; $number -le $SheetCount; $number++) {
        $label = 's{0:00}' -f $number
        Set-NativeOperation "prepare A3 sheet $label"
        $sheet = if ($number -eq 1) { $Document.Sheets.Item(1) } else { $Document.Sheets.Add(9996, 10242, $label) }
        if ($sheet.DrawingViews.Count -or $sheet.PartsLists.Count -or $sheet.DrawingDimensions.GeneralDimensions.Count) {
            throw 'The template sheet already contains geometry or annotations.'
        }
        $sheet.Size = 9996
        $sheet.Orientation = 10242
        $sheet.Activate()
        $views = [ordered]@{}
        foreach ($kind in $layout.Keys) {
            $id = "$label-$kind"; $position = $layout[$kind]
            Set-NativeOperation "add associative base view $id"
            $views[$id] = Add-BaseView $App $sheet $TopAssembly $PlanViews[$id] $id $position[0] $position[1]
        }
        if (-not $Document.Update2($false)) { throw 'Native base view update failed.' }
        [void](Wait-Exact $Document $views ([Diagnostics.Stopwatch]::StartNew()))
        $top = $views["$label-top"]
        Set-NativeOperation "add exact y section for $label"
        $views["$label-section-y"] = Add-TopSection $Document $sheet $top $App $PlanViews["$label-section-y"] "$label-section-y" @(20.7, 23.2)
        Set-NativeOperation "add exact x section for $label"
        $views["$label-section-x"] = Add-TopSection $Document $sheet $top $App $PlanViews["$label-section-x"] "$label-section-x" @(34.7, 14.0)
        Set-NativeOperation "attach sled and base dimension intents for $label"
        $offset = Get-ModuleOffset $PlanViews["$label-top"]
        $origin = $top.ModelToSheetSpace($geo.CreatePoint($offset[0], $offset[1], 1.2))
        $sled = $top.ModelToSheetSpace($geo.CreatePoint(($offset[0]+4.5), ($offset[1]+2), 3.2))
        $first = Find-DrawingIntent $sheet $top $origin 'base'
        $second = Find-DrawingIntent $sheet $top $sled 'sled'
        [void]$sheet.DrawingDimensions.GeneralDimensions.AddLinear($geo.CreatePoint2d(4.5, 9.4), $first, $second, 60162)
        Set-NativeOperation "add native filtered parts-only BOM for $label"
        $parts = $sheet.PartsLists.Add($top, $geo.CreatePoint2d(40, 9.4), 46594)
        $settings = $parts.FilterSettings
        $options = $App.TransientObjects.CreateNameValueMap()
        $representation = $TopAssembly.ComponentDefinition.RepresentationsManager.DesignViewRepresentations.Item($top.DesignViewRepresentation)
        $options.Add('AssemblyViewRepresentation', $representation)
        $options.Add('LimitQTYToVisibleComponentsOnly', $true)
        [void]$settings.Add(125953, $options)
        $settings.Enabled = $true
        Set-NativeOperation "attach native sled balloon for $label"
        $leader = $App.TransientObjects.CreateObjectCollection()
        $leader.Add($geo.CreatePoint2d(11.8, 18.3))
        $leader.Add($second)
        [void]$sheet.Balloons.Add($leader)
        Set-NativeOperation "refresh $label with exact annotations"
        if (-not $Document.Update2($false)) { throw "Native annotations update failed on '$label'." }
        [void](Wait-Exact $Document $views ([Diagnostics.Stopwatch]::StartNew()))
    }
}

$report = [ordered]@{
    schema = 'opus.phase4.inventor_drawing_pilot.v1'
    scenario = 'drawing-120-exact-batch'
    action = $Action
    status = 'blocked'
    stage = 'arguments and native fixture paths'
    scope_mode = 'direct native module IAM links; not views linked to the top-level assembly'
    strict_paired_eligible = $false
    native_top_scope_verified = $false
    native_saved_baseline_verified = $false
    native_update_verified = $false
    native_pilot_update_verified = $false
    cross_engine_parity_verified = $null
    timing_scope = 'Deferred IDW refresh to all 120 native views up-to-date, complete and non-raster, plus retrieval of attached dimensions and native BOM data. Native source update occurs before timing. Projection vector witness extraction occurs after timing.'
    deadline_scope = 'Cooperative readiness deadline; a synchronous Inventor COM call cannot be interrupted by this adapter.'
    chord_tolerance_paper_mm = $ChordTolerancePaperMm
}
$app = $null; $idw = $null; $initial = $null; $drawingPath = $null; $prefix = $null; $exit = 0
$originalAssembly = $null; $originalAssemblyHash = $null; $origDrawing = $null; $origBolt = $null
$script:topPreparationStep = $null
$script:progressPath = $null
$script:largeDrawingInventory = $null
$script:sealedTopNames = $null
$pinnedBaseline = $null
$useBaselineWitness = $false
$reachedUpdatedReadiness = $false
$timer = $null; $sourceTimer = $null
$pairedMode = $null -ne $PairedBaselineCache
$pairedAuditProgress = $false
$reusePairedBaseline = $false
$pairedPins = $null
$baselineHash = $null
try {
    if ([Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') { throw 'Use Windows PowerShell with -Sta for the attached Inventor COM session.' }
    $buildTop = $Action -in @('build-top', 'build-top-pilot')
    $build = $Action -eq 'build-discovery' -or $buildTop
    if ($buildTop) { $TopAssociation = $true }
    if ($Action -eq 'build-top-pilot') { $DiscoverySubset = $true }
    $script:topPilot = $TopAssociation -and $DiscoverySubset
    $topSheetCount = if ($script:topPilot) { 1 } else { 20 }
    $pilotUpdate = $Action -eq 'update' -and $script:topPilot
    if ($PinnedBaselineManifest -and ($Action -ne 'update' -or -not $TopAssociation -or $DiscoverySubset -or $CurveAudit)) {
        throw 'A pinned baseline applies to the full registered native drawing update.'
    }
    if ($UpdateRoute -ne 'document' -and ($Action -ne 'update' -or -not $TopAssociation)) {
        throw 'The update route applies to a top-associated native drawing update.'
    }
    if ($EmitActionClock -and $Action -ne 'update') { throw 'The action clock applies only to drawing updates.' }
    if ($TraceControl -and (-not $ObserveDrawingWaits -or -not $TopAssociation -or $TimeoutMs -ne 180000 -or
        -not [IO.Directory]::Exists($TraceControl))) {
        throw 'ETW requires the observed native drawing path with the registered 180 s action limit and a new control directory.'
    }
    if ($FullDrawingBaseline) {
        if (-not $TopAssociation -or $Action -ne 'update' -or -not $BoundDrawingApplication -or
            $TimeoutMs -ne 1800000 -or $UpdateRoute -notin @('document','sheets') -or
            -not [IO.Directory]::Exists($BaselineControl) -or $TraceControl -or $ObserveDrawingWaits) {
            throw 'The full drawing baseline needs a dedicated application, one route and the 1800 s ceiling.'
        }
        . (Join-Path $PSScriptRoot 'inventor_baseline_gate.ps1')
        . (Join-Path $PSScriptRoot 'inventor_baseline_readiness.ps1')
    } elseif ($BaselineControl -or $RequireRealtimeOff -or $null -ne $BoundDrawingApplication) {
        throw 'Baseline options are only available for the full drawing baseline.'
    }
    if ($ObserveDrawingWaits) {
        if ($Action -ne 'update' -or $DiagnosticProcessId -le 0) {
            throw 'Wait observation requires a drawing update and the admitted Inventor process.'
        }
        if (-not ('Opus.InventorWaitSampler' -as [type])) {
            Add-Type -Path (Join-Path $PSScriptRoot 'inventor_wait_sampler.cs') -ErrorAction Stop
        }
        if (-not ('OpusInventor.WaitChain' -as [type])) {
            Add-Type -Path (Join-Path $PSScriptRoot 'inventor_wait_chain.cs') -ErrorAction Stop
        }
    }
    if ($Action -eq 'update') { $report.update_route = $UpdateRoute }
    if ($pairedMode) {
        if ($Action -ne 'update' -or -not $TopAssociation -or $DiscoverySubset -or $CurveAudit) {
            throw 'A paired baseline cache applies only to the full registered 120-view native update.'
        }
        $reusePairedBaseline = -not $IncludeBaselineWitness
        if ($PinnedBaselineManifest -and $reusePairedBaseline) { throw 'A pinned baseline can seed only the warm request.' }
        if ($reusePairedBaseline) {
            if ($PairedBaselineCache.Count -ne 3 -or $PairedBaselineCache['witness'] -isnot [Collections.IDictionary] -or
                $PairedBaselineCache['pins'] -isnot [Collections.IDictionary] -or
                $PairedBaselineCache['sha256'] -cnotmatch '^[0-9a-f]{64}$') {
                throw 'A paired measure requires the complete native witness from a successful paired warm.'
            }
        } elseif ($PairedBaselineCache.Count -ne 0 -or $PairedBaselineCache.IsReadOnly -or $PairedBaselineCache.IsFixedSize) {
            throw 'A paired warm requires an empty writable baseline cache.'
        }
        $pairedAuditProgress = $true
        Write-PairedAuditProgress 'request admitted'
    }
    if ($HiddenTopSource) {
        if (-not $buildTop -or $UsePreparedTop) { throw '-HiddenTopSource applies to a fresh top drawing-source build.' }
        $report.native_top_loaded_count_milestones = [Collections.Generic.List[object]]::new()
        $report.native_top_preparation_mode = 'hidden OpenFull with a one-module saved default'
    }
    if ($ProgressLog) {
        if (-not $buildTop -and $Action -ne 'update') { throw '-ProgressLog applies to drawing builds and updates.' }
        $progressTarget = [IO.Path]::GetFullPath($ProgressLog)
        if ([IO.Path]::GetExtension($progressTarget) -ine '.log') { throw 'Use a new .log progress path.' }
        $log = [IO.File]::Open($progressTarget, [IO.FileMode]::CreateNew)
        $log.Dispose()
        $script:progressPath = $progressTarget
        Set-NativeOperation "start native drawing $Action"
    }
    if ($UsePreparedTop -and -not $buildTop) { throw '-UsePreparedTop applies to top-associated drawing builds only.' }
    if ($IncludeBaselineWitness -and $Action -ne 'update') { throw '-IncludeBaselineWitness applies to drawing updates only.' }
    if ($BaseOnly -and $Action -ne 'build-discovery') { throw '-BaseOnly is only available when building a discovery sheet.' }
    if ($TopAssociation -and ($Action -eq 'build-discovery' -or ($Action -eq 'build-top' -and $DiscoverySubset))) {
        throw 'Use build-top-pilot for one top-associated sheet, or build-top for all registered views.'
    }
    if ($build) {
        $drawingPath = [IO.Path]::GetFullPath($Drawing)
        if ([IO.Path]::GetExtension($drawingPath) -ine '.idw' -or [IO.File]::Exists($drawingPath) -or
            -not [IO.Directory]::Exists([IO.Path]::GetDirectoryName($drawingPath))) {
            throw 'Build needs a new .idw path in an existing directory.'
        }
        if (-not $buildTop) { $DiscoverySubset = $true }
    } else { $drawingPath = Resolve-File $Drawing '.idw' }
    $script:assemblyPath = Resolve-File $FixtureAssembly '.iam'
    $originalAssembly = $script:assemblyPath
    $originalAssemblyHash = (Get-FileHash -LiteralPath $originalAssembly -Algorithm SHA256).Hash
    $prefix = [IO.Path]::GetDirectoryName($script:assemblyPath).TrimEnd('\') + '\'
    if ($TopAssociation -and -not $script:topPilot) {
        $root = [IO.Path]::GetDirectoryName($script:assemblyPath)
        $script:largeDrawingInventory = Read-LargeDrawingInventory $root
        if ($buildTop -and -not $UsePreparedTop) {
            if ($originalAssembly -ine $script:largeDrawingInventory.canonical_path -or
                [IO.File]::Exists($script:largeDrawingInventory.binding_path)) {
                throw 'Fresh source preparation requires the sealed canonical IAM and no existing drawing-source binding.'
            }
        } else {
            $report.native_inventory_binding = Assert-DrawingSourceBinding $script:largeDrawingInventory $originalAssembly
        }
    }
    if ($TopAssociation) {
        $report.scope_mode = if ($script:topPilot) { 'small native top assembly; one construction pilot sheet' }
            else { 'one full native top assembly with saved, associative module design views and native parts-list filters' }
        $report.scope_audit = 'Each capture proves excluded siblings through native design-view XML, checks inherited native leaf visibility and association, requires positive projection of all selected leaves in each top view, and rejects attributable curves from other source occurrences.'
        $report.timing_scope = 'Deferred IDW refresh until all 120 native views are up-to-date, complete and non-raster, with attached dimensions, balloon item numbers and native parts-list row collections available. Source update, projection extraction and row-by-row BOM verification are outside timing.'
        $report.original_native_top_sha256 = $originalAssemblyHash
    }
    if ($Action -ne 'update') { $report.timing_scope = 'Untimed native drawing construction or inspection.' }
    if ($pilotUpdate) {
        $report.scenario = 'drawing-small-top-diagnostic'
        $report.diagnostic_only = $true
        $report.timing_scope = 'Untimed six-view pilot with a cooperative readiness deadline.'
    }
    $planPath = Resolve-File $Plan '.json'
    $wanted = Get-PlanViews $planPath
    $source = $null
    if ($Action -eq 'update') {
        if ($DiscoverySubset -and -not $pilotUpdate) { throw 'A subset update requires -TopAssociation on the six-view top pilot.' }
        $source = Resolve-File $BoltPart '.ipt'
        if ($source -ine (Join-Path $prefix 'parts\bolt-0000.ipt')) { throw 'Use the dedicated fixture bolt-0000.ipt in parts.' }
    }
    $origDrawing = if (-not $build) { (Get-FileHash -LiteralPath $drawingPath -Algorithm SHA256).Hash } else { $null }
    $origBolt = if ($source) { (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash } else { $null }
    $report.native_drawing_sha256 = $origDrawing
    $report.native_shared_part_sha256 = $origBolt
    $report.stage = 'attach-only COM and native fixture ownership'
    $app = Open-Inventor
    $report.runtime = [ordered]@{ display_version = $app.SoftwareVersion.DisplayVersion;
        build = $app.SoftwareVersion.BuildIdentifier; product_edition = $app.SoftwareVersion.ProductEdition;
        drawing_open_visible = $build; api = 'Inventor.Application native desktop COM' }
    if ($pairedMode -or $PinnedBaselineManifest) {
        $pairedPins = [ordered]@{
            drawing_path = $drawingPath; drawing_sha256 = $origDrawing
            shared_part_path = $source; shared_part_sha256 = $origBolt
            prepared_source_path = $originalAssembly; prepared_source_sha256 = $originalAssemblyHash
            plan_sha256 = (Get-FileHash -LiteralPath $planPath -Algorithm SHA256).Hash
            inventory_sha256 = $script:largeDrawingInventory.inventory_sha256
            closure_sha256 = $script:largeDrawingInventory.seal.closure_sha256
            fixture_metadata_sha256 = $script:largeDrawingInventory.seal.fixture_metadata_sha256
            canonical_top_sha256 = $script:largeDrawingInventory.seal.canonical_top_sha256
            source_binding_sha256 = (Get-FileHash -LiteralPath $script:largeDrawingInventory.binding_path -Algorithm SHA256).Hash
            chord_tolerance_paper_mm = $ChordTolerancePaperMm
            build = $report.runtime.build; display_version = $report.runtime.display_version
            product_edition = $report.runtime.product_edition
        }
        if ($reusePairedBaseline) {
            $baselineHash = Get-BaselineWitnessHash $PairedBaselineCache['witness']
            if ($baselineHash -cne $PairedBaselineCache['sha256'] -or
                (ConvertTo-Json -InputObject $pairedPins -Compress) -cne
                (ConvertTo-Json -InputObject $PairedBaselineCache['pins'] -Compress)) {
                throw 'The paired baseline witness or its registered source identity changed since warm.'
            }
        }
    }
    if ($PinnedBaselineManifest) {
        Set-NativeOperation 'validate pinned baseline against the fixture and two geometry proofs'
        . (Join-Path $PSScriptRoot 'drawing_qualification_baseline.ps1')
        $manifestPath = Resolve-File $PinnedBaselineManifest '.json'
        $baselineManifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($baselineManifest.schema -cne 'opus.phase4.drawing-qualification-baseline.v1') {
            throw 'Unexpected pinned baseline manifest schema.'
        }
        $manifestRoot = [IO.Path]::GetDirectoryName($manifestPath)
        $artifactPins = [ordered]@{}
        foreach ($role in 'native_receipt', 'build_receipt', 'parity_proof') {
            $artifactPins[$role] = [string]$baselineManifest.artifact_sha256.$role
        }
        $sourcePins = [ordered]@{
            drawing = $origDrawing; plan = $pairedPins.plan_sha256; bolt = $origBolt; assembly = $originalAssemblyHash
            fixture = $pairedPins.fixture_metadata_sha256; canonical_assembly = $pairedPins.canonical_top_sha256
            drawing_inventory = $pairedPins.inventory_sha256; drawing_source_binding = $pairedPins.source_binding_sha256
        }
        $registeredContract = (Get-Content -LiteralPath $planPath -Raw -Encoding UTF8 | ConvertFrom-Json).scenarios.'drawing-120-exact-batch'.manifest_sha256
        $pinnedBaseline = Read-PinnedDrawingQualificationBaseline `
            -NativeReceipt (Join-Path $manifestRoot $baselineManifest.native_receipt) `
            -BuildReceipt (Join-Path $manifestRoot $baselineManifest.build_receipt) `
            -ParityProof (Join-Path $manifestRoot $baselineManifest.parity_proof) `
            -ArtifactSha256 $artifactPins -SourceSha256 $sourcePins -ClosureSha256 $pairedPins.closure_sha256 `
            -Runtime $report.runtime -ContractSha256 $registeredContract -ChordTolerancePaperMm $ChordTolerancePaperMm
        $report.pinned_baseline_manifest_sha256 = (Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash.ToLowerInvariant()
        $baselineHash = Get-BaselineWitnessHash $pinnedBaseline
    }
    $useBaselineWitness = $reusePairedBaseline -or $null -ne $pinnedBaseline
    $initial = Get-OpenedPaths $app
    if ($initial.Contains($drawingPath) -or @($initial | Where-Object { $_.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) }).Count) {
        throw 'The dedicated drawing or project fixture is already open. The adapter will not modify live documents.'
    }
    $report.stage = 'load exact prior native drawing'
    Set-NativeOperation 'open the registered exact native drawing'
    Write-PairedAuditProgress 'prior drawing open start'
    if ($build) {
        $file = if ($Template) { Resolve-File $Template '.idw' } else { Resolve-File ($app.FileManager.GetTemplateFile(12292)) '.idw' }
        if ($buildTop) {
            $report.stage = "prepare top-assembly copy with $topSheetCount native design views"
            $topName = if ($script:topPilot) { [IO.Path]::GetFileNameWithoutExtension($drawingPath) + '-source.iam' } else { 'drawing-source.iam' }
            $nativeTop = if ($UsePreparedTop) { $originalAssembly } else { Join-Path $prefix $topName }
            $assembly = Prepare-TopAssembly $app $wanted $originalAssembly $nativeTop $topSheetCount
            $script:assemblyPath = $nativeTop
            $report.native_drawing_source = $script:assemblyPath
            $report.native_drawing_source_sha256 = (Get-FileHash -LiteralPath $nativeTop -Algorithm SHA256).Hash
            $report.stage = "build $topSheetCount native top-assembly drawing sheets"
        } else {
            $report.stage = 'build one native discovery sheet'
            $modulePath = Resolve-File (Join-Path $prefix 'modules\m00000.iam') '.iam'
            $assembly = $app.Documents.Open($modulePath, $false)
        }
        $idw = $app.Documents.Add(12292, $file, $true)
        $idw.DrawingSettings.DeferUpdates = $false
        if ($buildTop) { Populate-TopDrawing $app $idw $assembly $wanted $topSheetCount }
        else { [void](Populate-Discovery $app $idw $assembly $wanted) }
    } else { $idw = $app.Documents.Open($drawingPath, $false) }
    Write-PairedAuditProgress 'prior drawing open complete'
    if ($idw.DrawingSettings.DeferUpdates) { throw 'The saved baseline must open with drawing updates enabled.' }
    $views = Get-Views $idw $wanted
    if ($TopAssociation) {
        $referencedTop = $views['s01-front'].ReferencedDocumentDescriptor.ReferencedDocument
        if ($referencedTop.FullFileName -ine $script:assemblyPath) { throw 'The IDW did not resolve the supplied top IAM file.' }
        if ($useBaselineWitness) {
            Set-NativeOperation 'verify current native root counts and selected direct module links'
            $rootWitness = if ($null -ne $pinnedBaseline) { $pinnedBaseline.direct_top_inventory }
                else { $PairedBaselineCache['witness']['direct_top_inventory'] }
            $report.native_top_inventory = Get-PairedDirectTopInventory $referencedTop $views $wanted `
                $script:largeDrawingInventory $rootWitness
        } else {
            $report.native_top_inventory = Get-TopInventory $referencedTop $app 'drawing source'
            if ($pairedMode) {
                $warmTopInventory = $report.native_top_inventory
                $report.native_top_inventory = Get-PairedTopInventoryReport $warmTopInventory $false $warmTopInventory.verified_native_direct_links
            }
        }
    }
    Write-PairedAuditProgress 'native top inventory complete'
    $report.sheet_count = [int]$idw.Sheets.Count
    $report.view_count = $views.Count
    $prior = Get-Readiness $idw $views
    $report.saved_prior_readiness = $prior
    if ($prior.document_requires_update -or $prior.unfinished.Count) { throw 'The prepared IDW is not already exact for the registered baseline.' }
    $geo = $app.TransientGeometry
    $report.stage = 'native exact baseline evidence'
    Write-PairedAuditProgress 'baseline audit start'
    $report.baseline_witness_origin = if ($null -ne $pinnedBaseline) { 'pinned' } elseif ($reusePairedBaseline) { 'session' } else { 'capture' }
    if ($useBaselineWitness) {
        Set-NativeOperation 'verify live native baseline frames, associations and annotation readiness'
        $before = if ($null -ne $pinnedBaseline) { $pinnedBaseline } else { $PairedBaselineCache['witness'] }
        Assert-PairedBaselineReadiness $idw $views $wanted $geo $before
    } else {
        Set-NativeOperation 'capture native views, dimensions, BOM and balloon witnesses'
        $before = Capture-Drawing $idw $views $wanted $geo $(if ($pairedAuditProgress) { 'baseline' })
        if ($pairedMode) {
            $before.direct_top_inventory = $warmTopInventory
            $baselineHash = Get-BaselineWitnessHash $before
        }
    }
    Write-PairedAuditProgress 'baseline audit complete'
    $report.native_top_scope_verified = [bool]($TopAssociation -and -not $script:topPilot)
    $report.native_saved_baseline_verified = [bool](-not $build)
    if (($IncludeBaselineWitness -and $null -eq $pinnedBaseline) -or $pilotUpdate) { $report.baseline = $before }
    if ($Action -eq 'inspect' -or $build) {
        $report.baseline = $before
        if ($build) {
            if ([IO.File]::Exists($drawingPath)) { throw 'The intended output path was occupied while building the drawing.' }
            $idw.SaveAs($drawingPath, $false)
            $report.native_drawing_sha256 = (Get-FileHash -LiteralPath $drawingPath -Algorithm SHA256).Hash
            if (-not $buildTop) { $report.discovery_views = @($views.Keys) }
        }
    } else {
        $report.stage = 'native source update with IDW deferred'
        try { $report.active_sheet_before_update = [string]$idw.ActiveSheet.Name }
        catch { $report.active_sheet_probe_error = $_.Exception.Message }
        Set-NativeOperation 'prepare edited model with the drawing deferred'
        Write-PairedAuditProgress 'source preparation start'
        $modules = Get-LinkedModules $views $topSheetCount
        if ($useBaselineWitness) {
            $explicitSources = [Collections.Generic.List[string]]::new()
            foreach ($path in @($modules.Keys)) {
                if (-not $modules[$path].Open) {
                    $modules[$path] = Open-PairedSource $app $path
                    $explicitSources.Add($path.Substring($prefix.Length))
                }
            }
        }
        Test-LinkedBolt $modules $source
        $bolt = Get-OpenDocument $app $source
        if ($useBaselineWitness -and $null -eq $bolt) {
            $bolt = Open-PairedSource $app $source
            $explicitSources.Add($source.Substring($prefix.Length))
        }
        if ($null -eq $bolt -or -not $bolt.IsModifiable) { throw 'The linked native bolt must be loaded and modifiable in the dedicated fixture.' }
        $parameter = $bolt.ComponentDefinition.Parameters.Item('BoreRadius')
        $expectedStartRadius = if ($pilotUpdate) { 0.5 } else { 0.4004 }
        $expectedEndRadius = if ($pilotUpdate) { 0.58 } else { 0.4804 }
        $startRadius = 10 * $parameter.Value
        $startVolume = Read-BoltVolume $bolt
        Assert-Near $startRadius $expectedStartRadius 0.000001 'original bore radius (mm)'
        Assert-Near $startVolume (6*[Math]::PI*(2.5*2.5 - $startRadius*$startRadius)) 0.00001 'original bolt volume (mm³)'
        if ($useBaselineWitness) {
            $report.paired_baseline_explicitly_opened_sources = @($explicitSources.ToArray())
            Confirm-ResolvedBaseline $idw $views
        }
        $idw.DrawingSettings.DeferUpdates = $true
        $sourceTimer = [Diagnostics.Stopwatch]::StartNew()
        $parameter.Expression = if ($pilotUpdate) { '0.58 mm' } else { '0.4804 mm' }
        $expressionEnd = $sourceTimer.Elapsed.TotalMilliseconds
        if (-not $bolt.Update2($false)) { throw 'Bolt source update failed.' }
        $partEnd = $sourceTimer.Elapsed.TotalMilliseconds
        foreach ($module in $modules.Values) {
            if (-not $module.Open -or -not $module.Update2($false)) { throw 'One open native module could not update against the altered bolt.' }
        }
        $modulesEnd = $sourceTimer.Elapsed.TotalMilliseconds
        if ($TopAssociation) {
            $top = Get-OpenDocument $app $script:assemblyPath
            if ($null -eq $top -or -not $top.Update2($false)) { throw 'The native top assembly could not update against the altered bolt.' }
        }
        $sourceTimer.Stop()
        if (-not $pilotUpdate) {
            $report.source_update_ms = $sourceTimer.Elapsed.TotalMilliseconds
            $report.source_update_phases_ms = [ordered]@{
                parameter_expression = $expressionEnd
                part_update = $partEnd - $expressionEnd
                modules_update = $modulesEnd - $partEnd
                top_update = $report.source_update_ms - $modulesEnd
            }
        }
        $staleTimer = [Diagnostics.Stopwatch]::StartNew()
        $stale = Get-Readiness $idw $views
        $report.deferred_readiness_ms = $staleTimer.Elapsed.TotalMilliseconds
        $report.deferred_readiness = $stale
        $deferredStale = [bool]($stale.document_requires_update -or $stale.unfinished.Count)
        if ($pilotUpdate) { $report.observed_deferred_staleness = $deferredStale }
        elseif (-not $deferredStale) {
            throw 'The altered source did not expose a stale drawing. No native refresh timing can be established.'
        }

        $report.stage = if ($pilotUpdate) { 'diagnostic native exact view readiness' } else { 'timed native exact view readiness' }
        Write-PairedAuditProgress 'source preparation complete'
        . (Join-Path $PSScriptRoot 'drawing_update_action.ps1')
        Set-NativeOperation "start bounded exact update ($UpdateRoute)"
        $inventorProcess = $null
        if ($DiagnosticProcessId -gt 0) {
            try { $inventorProcess = [Diagnostics.Process]::GetProcessById($DiagnosticProcessId) }
            catch { $report.process_cpu_probe_error = $_.Exception.Message }
        }
        $waitObserverArgs = @{}
        if ($ObserveDrawingWaits) {
            if ($null -eq $inventorProcess) { throw 'The admitted Inventor process is required for wait observation.' }
            $waitObserverArgs.ObserveWaits = $true
            $waitObserverArgs.InventorWindowThreadId = [OpusInventor.WaitChain]::GetWindowThreadId(
                [long]$app.MainFrameHWND, $DiagnosticProcessId)
        }
        if ($TraceControl) {
            . (Join-Path $PSScriptRoot 'inventor_etw_window.ps1')
            $waitObserverArgs.TraceControl = $TraceControl
            $waitObserverArgs.TraceState = Wait-InventorTraceArm $TraceControl $DiagnosticProcessId $waitObserverArgs.InventorWindowThreadId
        }
        if ($FullDrawingBaseline) {
            $report.defender_at_action_start = if ($RequireRealtimeOff) {
                Wait-InventorBaselineDefenderOff $BaselineControl $DiagnosticProcessId -OpusReceiptTimeoutMs $TimeoutMs
            } else { Read-InventorBaselineDefender }
            Write-InventorBaselineReceipt $BaselineControl 'action-start.json' ([ordered]@{
                pid = $DiagnosticProcessId; route = $UpdateRoute; safety_ceiling_ms = $TimeoutMs
                utc = [DateTime]::UtcNow.ToString('o'); defender = $report.defender_at_action_start
            })
        }
        $timer = [Diagnostics.Stopwatch]::new()
        Write-NativeActionClock 'action_started' $TimeoutMs
        try {
            $exact = Invoke-NativeExactDrawingAction -Document $idw -Views $views -TimeoutMs $TimeoutMs `
                -Route $UpdateRoute -ReadBomWitness (-not $TopAssociation) -Report $report -Timer $timer `
                -InventorProcess $inventorProcess @waitObserverArgs
        } finally {
            $timer.Stop()
            if ($FullDrawingBaseline) { $actionReturnUtc = [DateTime]::UtcNow.ToString('o') }
            Write-NativeActionClock 'action_finished' $timer.Elapsed.TotalMilliseconds
            if ($null -ne $inventorProcess) { $inventorProcess.Dispose() }
            if ($FullDrawingBaseline) {
                $report.defender_at_native_return = Read-InventorBaselineDefender
                Write-InventorBaselineReceipt $BaselineControl 'action-return.json' ([ordered]@{
                    pid = $DiagnosticProcessId; route = $UpdateRoute; elapsed_ms = $timer.Elapsed.TotalMilliseconds
                    utc = $actionReturnUtc; defender = $report.defender_at_native_return
                })
                Write-PairedAuditProgress 'read-only completeness start'
                $snapshotOffset = $timer.Elapsed.TotalMilliseconds
                $report.post_action_completeness = [ordered]@{
                    native_return_elapsed_ms = $snapshotOffset
                    after_ceiling = $snapshotOffset -ge $TimeoutMs
                    state_at_ceiling_available = $false
                    basis = 'first safe read-only snapshot after the native action returns'
                    snapshot = Get-NativeDrawingCutoffSnapshot -Document $idw -Views $views
                }
                Write-InventorBaselineReceipt $BaselineControl 'completeness.json' $report.post_action_completeness
                Write-PairedAuditProgress 'read-only completeness complete'
            }
            if ($TraceControl) {
                Write-InventorTraceReceipt $TraceControl 'action-returned.json' ([ordered]@{
                    nonce = $waitObserverArgs.TraceState.nonce; end_qpc = [Diagnostics.Stopwatch]::GetTimestamp()
                    elapsed_ms = $timer.Elapsed.TotalMilliseconds
                })
            }
        }
        $report.exact_readiness = $exact.readiness
        $annotations = $exact.annotations
        Write-PairedAuditProgress 'exact stopwatch stopped'
        if ($timer.ElapsedMilliseconds -ge $TimeoutMs) {
            throw [TimeoutException]::new("Native exact drawing and annotations did not meet $TimeoutMs ms.")
        }
        $reachedUpdatedReadiness = $true
        if (-not $pilotUpdate) { $report.duration_ms = $timer.Elapsed.TotalMilliseconds }

        $report.stage = 'native exact result equivalence evidence'
        Set-NativeOperation 'capture edited exact vector layers and annotations'
        $after = Capture-Drawing $idw $views $wanted $geo $(if ($pairedAuditProgress) { 'edited' })
        $auditBom = if ($TopAssociation) { $annotations.bom } else { $after.bom_cells }
        $auditBalloons = [ordered]@{}
        if ($TopAssociation) {
            foreach ($sheet in $after.balloons.Keys) { $auditBalloons[$sheet] = @{ item_number = $after.balloons[$sheet].item_number } }
        }
        if ((ConvertTo-Json -InputObject $annotations -Depth 10 -Compress) -cne
            (ConvertTo-Json -InputObject @{ dimensions = $after.dimensions_mm; bom = $auditBom;
                                           balloons = $auditBalloons } -Depth 10 -Compress)) {
            throw 'The native annotation state changed after timed readiness.'
        }
        $endRadius = 10 * $parameter.Value
        $endVolume = Read-BoltVolume $bolt
        Assert-Near $endRadius $expectedEndRadius 0.000001 'edited bore radius (mm)'
        Assert-Near $endVolume (6*[Math]::PI*(2.5*2.5 - $endRadius*$endRadius)) 0.00001 'edited bolt volume (mm³)'
        $changed = foreach ($name in $views.Keys) {
            if ((ConvertTo-Json -InputObject $before.views[$name].polylines -Depth 15 -Compress) -cne
                (ConvertTo-Json -InputObject $after.views[$name].polylines -Depth 15 -Compress)) { $name }
        }
        if (-not @($changed).Count) { throw 'No native projection changed after the controlled bolt bore edit.' }
        if ($pilotUpdate -and 's01-top' -cnotin @($changed)) {
            throw 'The small bolt edit did not change the registered native top-view projection.'
        }
        if ($TopAssociation) {
            $beforeQuantities = Get-NativeBomQuantitiesByDefinition $before.bom_cells
            $bomEqual = Test-NativeDrawingSheetValuesEqual $beforeQuantities $after.bom_quantities
            if (-not $bomEqual) {
                $report.native_bom_mismatch = @{ before = $beforeQuantities; after = $after.bom_quantities }
            }
        } else {
            $bomEqual = (ConvertTo-Json -InputObject $before.bom_cells -Depth 10 -Compress) -ceq
                        (ConvertTo-Json -InputObject $after.bom_cells -Depth 10 -Compress)
        }
        if (-not $bomEqual) { throw 'The bolt bore edit changed native BOM contents.' }
        if ($TopAssociation) {
            $balloonsEqual = Test-NativeDrawingSheetValuesEqual $before.balloons $after.balloons
            if (-not $balloonsEqual) {
                $report.native_balloon_mismatch = @{ before = $before.balloons; after = $after.balloons }
                throw 'The bolt bore edit changed a native balloon association or item.'
            }
        }
        $report.evidence = [ordered]@{ native_associative = $true;
            before = @{ bore_radius_mm = $startRadius; bolt_volume_mm3 = $startVolume };
            after = @{ bore_radius_mm = $endRadius; bolt_volume_mm3 = $endVolume };
            dimensions_mm = $after.dimensions_mm; bom_unchanged = $bomEqual; changed_views = @($changed);
            views = $after.views }
        if ($TopAssociation) {
            $report.evidence.occurrences = $report.native_top_inventory.leaf_occurrences
            $report.evidence.unique_definitions = $report.native_top_inventory.recursive_documents - $report.native_top_inventory.modules
            $report.evidence.native_bom_by_sheet = $after.bom_cells
            $report.evidence.bom_quantities = $after.bom_quantities
            $report.evidence.native_balloons = $after.balloons
            $report.evidence.balloons_unchanged = $balloonsEqual
            $report.evidence.native_design_view_scopes = $after.native_design_view_scopes
        }
        if ($pilotUpdate) { $report.native_pilot_update_verified = $true }
        else { $report.native_update_verified = $true }
        if ($IncludeBaselineWitness -and $null -ne $pinnedBaseline) { $report.baseline = $before }
        Write-PairedAuditProgress 'edited audit complete'
    }
    $report.status = 'ok'
    $report.stage = 'complete'
} catch [TimeoutException] {
    $report.status = 'timeout'; $report.deadline_ms = $TimeoutMs; $report.error = $_.Exception.Message; $exit = 2
    if ($null -ne $timer -and -not $timer.IsRunning) { $report.action_elapsed_at_timeout_ms = $timer.Elapsed.TotalMilliseconds }
} catch {
    if ($reachedUpdatedReadiness) { $report.status = 'non_equivalent' }
    $report.error = $_.Exception.Message
    $report.hresult = '0x{0:X8}' -f $_.Exception.HResult
    $report.native_operation = $script:topPreparationStep
    $report.script_line = $_.InvocationInfo.ScriptLineNumber
    $report.script_stack = $_.ScriptStackTrace
    $exit = 2
} finally {
    try { Set-NativeOperation 'release owned native documents and verify fixture hashes' }
    catch { $report.progress_log_warning = $_.Exception.Message }
    if ($pairedAuditProgress) {
        if ($null -ne $timer -and $timer.IsRunning) { $timer.Stop() }
        if ($null -ne $sourceTimer -and $sourceTimer.IsRunning) { $sourceTimer.Stop() }
        Write-PairedAuditProgress 'native cleanup start'
    }
    if ($null -ne $idw) {
        try { if ($idw.Open) { $idw.Close($true) } } catch { $report.close_warning = $_.Exception.Message }
    }
    if ($null -ne $app -and $null -ne $initial -and $null -ne $prefix) {
        # Close only newly opened fixture documents. Part updates were never saved.
        try {
            $owned = Get-AddedFixtureDocuments $app $initial $prefix $drawingPath
            $owned | Sort-Object @{ Expression = { if ([IO.Path]::GetExtension($_) -ieq '.iam') { 0 } else { 1 } } }, Length |
                ForEach-Object {
                    try {
                        $open = Get-OpenDocument $app $_
                        if ($null -ne $open) { $open.Close($true) }
                    } catch { $report.close_warning = $_.Exception.Message }
                }
        } catch { $report.close_warning = $_.Exception.Message }
    }
    if ($origDrawing -and (Get-FileHash -LiteralPath $drawingPath -Algorithm SHA256).Hash -ne $origDrawing -or
        $origBolt -and (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash -ne $origBolt -or
        $originalAssemblyHash -and (Get-FileHash -LiteralPath $originalAssembly -Algorithm SHA256).Hash -ne $originalAssemblyHash) {
        $report.status = 'failed'; $report.error = 'A protected native drawing, assembly, or bolt fixture changed.'; $exit = 2
        $report.native_update_verified = $false
        $report.native_pilot_update_verified = $false
        $report.native_saved_baseline_verified = $false
    }
    Write-PairedAuditProgress 'native cleanup complete'
}

if ($pairedMode -and $report.status -ceq 'ok') {
    if ($report.Contains('close_warning')) {
        $report.status = 'failed'; $report.error = 'Could not complete native document cleanup for the paired baseline or measure.'
        $report.native_update_verified = $false; $exit = 2
    } else {
        $report.baseline_witness_sha256 = $baselineHash
        $report.baseline_witness_reused = $useBaselineWitness
    }
}
$json = $report | ConvertTo-Json -Depth 30
if ($ReportFile) {
    $target = [IO.Path]::GetFullPath($ReportFile)
    if ([IO.Path]::GetExtension($target) -ine '.json') { throw 'Use a new .json report path.' }
    $stream = [IO.File]::Open($target, [IO.FileMode]::CreateNew)
    try {
        $bytes = [Text.UTF8Encoding]::new($false).GetBytes($json + "`r`n")
        $stream.Write($bytes, 0, $bytes.Length)
    } finally { $stream.Dispose() }
}
if ($pairedMode -and -not $reusePairedBaseline -and $report.status -ceq 'ok') {
    $PairedBaselineCache['witness'] = $before
    $PairedBaselineCache['sha256'] = $baselineHash
    $PairedBaselineCache['pins'] = $pairedPins
}
Write-Output $json
exit $exit

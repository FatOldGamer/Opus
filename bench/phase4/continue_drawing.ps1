[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string]$MetricIdwTemplate,
    [string]$RunDirectory = 'phase4/drawing-series',
    [string]$Fixture = 'phase4/live-fixtures/assembly-large',
    [string]$PilotSource = 'phase4/live-fixtures/assembly-small-v2/drawing-top-pilot-r2-source.iam',
    [string]$OpusSource = 'phase2/.fixtures/large.opusasm',
    [string]$OpusPilotSource = 'phase2/.fixtures/small.opusasm',
    [string]$Plan = 'phase4/data/drawing/protocol.json',
    [ValidateSet('pilot', 'build', 'pairs')] [string]$Through = 'pairs',
    [ValidateRange(1, 1000)] [int]$Trials = 60,
    [ValidateRange(1, 86400)] [int]$RequestTimeoutSeconds = 900,
    [switch]$Describe
)

# Run only during an exclusive Inventor desktop slot. The native adapters
# attach to an existing session, and each attempt retains its own receipts.
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repo

function Absolute-Path([string]$Path) {
    if ([IO.Path]::IsPathRooted($Path)) { return [IO.Path]::GetFullPath($Path) }
    return [IO.Path]::GetFullPath((Join-Path $repo $Path))
}

function Existing-File([string]$Path) {
    $absolute = Absolute-Path $Path
    if (-not [IO.File]::Exists($absolute)) { throw "Missing required file: $absolute" }
    return $absolute
}

function Digest([string]$Path) {
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
}

function Read-Receipt([string]$Path) {
    if (-not [IO.File]::Exists($Path)) { return $null }
    try { return Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json }
    catch { return $null }
}

function Write-Receipt([string]$Path, $Record) {
    $json = ConvertTo-Json -InputObject $Record -Depth 10
    $file = [IO.File]::Open($Path, [IO.FileMode]::CreateNew)
    try {
        $bytes = [Text.UTF8Encoding]::new($false).GetBytes($json + "`n")
        $file.Write($bytes, 0, $bytes.Length)
    } finally { $file.Dispose() }
}

function Find-Attempts([string]$Kind) {
    if (-not [IO.Directory]::Exists($out)) { return }
    Get-ChildItem -LiteralPath $out -Directory -Filter "$Kind-*" | Where-Object {
        $_.Name -cmatch ("^{0}-[0-9]{{6}}$" -f $Kind)
    } | Sort-Object Name -Descending
}

function New-Attempt([string]$Kind) {
    $latest = Find-Attempts $Kind | Select-Object -First 1
    $next = if ($null -eq $latest) { 1 } else { [int]($latest.Name.Split('-')[-1]) + 1 }
    $path = Join-Path $out ('{0}-{1:000000}' -f $Kind, $next)
    return [IO.Directory]::CreateDirectory($path).FullName
}

function Write-Stage([string]$Name, [string]$Status, [string]$Artifact, [int]$Code = 0) {
    $entry = [ordered]@{
        utc = [DateTime]::UtcNow.ToString('o'); stage = $Name; status = $Status
        artifact = $Artifact; exit_code = $Code
    }
    $line = ConvertTo-Json -InputObject $entry -Compress
    [IO.File]::AppendAllText((Join-Path $out 'drawing-stages.jsonl'), $line + "`n", [Text.UTF8Encoding]::new($false))
    Write-Host $line
}

function Run-Stage([string]$Name, [string]$Artifact, [string]$Executable, [string[]]$Arguments, [switch]$Quiet) {
    Write-Stage $Name 'running' $Artifact
    if ($Quiet) { & $Executable @Arguments | Out-Null }
    else { & $Executable @Arguments | Out-Host }
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        Write-Stage $Name 'failed' $Artifact $code
        throw "Drawing stage '$Name' failed with exit $code. See '$Artifact'."
    }
    Write-Stage $Name 'completed' $Artifact
}

function Test-PilotReceipt([string]$Path) {
    $receipt = Read-Receipt (Join-Path $Path 'accepted.json')
    if ($null -eq $receipt -or $receipt.schema -cne 'opus.phase4.drawing-pilot-receipt.v1' -or
        $receipt.pilot_source_sha256 -ine $pilotFingerprint -or $receipt.opus_source_sha256 -ine $opusPilotFingerprint -or
        $receipt.plan_sha256 -ine $planFingerprint -or $receipt.template_sha256 -ine $templateFingerprint -or
        $receipt.native_adapter_sha256 -ine $adapterFingerprint -or $receipt.opus_drawing_sha256 -ine $opusDrawingFingerprint -or
        $receipt.pilot_verifier_sha256 -ine $verifierFingerprint) { return $false }
    foreach ($entry in @{ 'pilot.idw' = $receipt.idw_sha256; 'pilot-inspect.json' = $receipt.inspect_sha256;
                          'pilot-proof.json' = $receipt.proof_sha256 }.GetEnumerator()) {
        $file = Join-Path $Path $entry.Key
        if (-not [IO.File]::Exists($file) -or (Digest $file) -ine $entry.Value) { return $false }
    }
    return $true
}

function Test-PilotProof($Witness, $Proof) {
    $expected = @('s01-front','s01-rear','s01-right','s01-section-x','s01-section-y','s01-top')
    return ($Witness.status -eq 'ok' -and $Witness.native_saved_baseline_verified -eq $true -and
            $Witness.sheet_count -eq 1 -and $Witness.view_count -eq 6 -and
            $Witness.native_scope_diagnostic.confirmed_hidden_siblings -eq 9 -and
            $Witness.baseline.views.'s01-top'.native_projected_occurrences.Count -eq 10 -and
            @($Witness.baseline.bom_quantities.s01.PSObject.Properties).Count -gt 0 -and
            $Witness.baseline.balloons.s01.occurrence -ceq 'm00000:sled' -and
            $Proof.equivalent -eq $true -and $Proof.checked_layers -eq 18 -and
            ((@($Proof.verified_views | Sort-Object) -join '|') -ceq ($expected -join '|')))
}

function Test-SealedAssembly($Record) {
    return ($Record.size -ceq 'large' -and $Record.spec_sha256 -ceq $assemblySpec -and
            [IO.File]::Exists($canonicalTop) -and (Digest $canonicalTop) -ieq $Record.top_sha256)
}

function Get-LargeDrawingInventory {
    # Reuse the paired runner's authoritative offline native receipt verifier.
    $program = @'
import json
import sys
from pathlib import Path
from phase4 import contracts
from phase4.paired_native import _assembly_closure, _native_source_paths, _file_sha256

fixture = Path(sys.argv[1])
fixture_spec = contracts.manifest(contracts.ASSEMBLY)['fixture']
source_paths = _native_source_paths(contracts.ASSEMBLY, fixture, None, None)
closure = _assembly_closure(fixture, {role: _file_sha256(path) for role, path in source_paths.items()})
modules = sum(path.startswith('modules/') for path in closure['files'])
definitions = sum(path.startswith('parts/') for path in closure['files'])
print(json.dumps({
    'schema': 'opus.phase4.drawing-inventory.v1',
    'contract_sha256': closure['contract_sha256'],
    'canonical_top_sha256': closure['top_sha256'],
    'fixture_metadata_sha256': closure['fixture_metadata_sha256'],
    'closure_sha256': closure['closure_sha256'],
    'module_count': modules,
    'leaf_occurrence_count': modules * len(fixture_spec['roles']),
    'unique_definition_count': definitions,
}, sort_keys=True))
'@
    Write-Stage 'sealed_drawing_inventory' 'running' $drawingInventory
    $json = & $python -c $program $fixtureRoot
    if ($LASTEXITCODE -ne 0) {
        Write-Stage 'sealed_drawing_inventory' 'failed' $drawingInventory $LASTEXITCODE
        throw 'The native part/module receipt closure was rejected.'
    }
    $verified = $json | ConvertFrom-Json
    if ($verified.canonical_top_sha256 -ine $canonicalFingerprint -or
        $verified.fixture_metadata_sha256 -ine $fixtureManifestFingerprint) {
        throw 'The sealed native fixture changed during drawing inventory admission.'
    }
    if ([IO.File]::Exists($drawingInventory)) {
        $saved = Read-Receipt $drawingInventory
        foreach ($field in $verified.PSObject.Properties) {
            if ($saved.($field.Name) -cne $field.Value) {
                throw 'The existing drawing inventory is stale or incomplete. Preserve it for review.'
            }
        }
        Write-Stage 'sealed_drawing_inventory' 'reused' $drawingInventory
    } else {
        Write-Receipt $drawingInventory $verified
        Write-Stage 'sealed_drawing_inventory' 'completed' $drawingInventory
    }
    return Digest $drawingInventory
}

function Test-PreparedDrawingSource {
    $binding = Read-Receipt $drawingBinding
    return ($binding.schema -ceq 'opus.phase4.drawing-source-binding.v1' -and
            $binding.canonical_top_sha256 -ieq $canonicalFingerprint -and
            $binding.inventory_sha256 -ieq $drawingInventoryFingerprint -and
            [IO.File]::Exists($drawingSource) -and $binding.prepared_source_sha256 -ieq (Digest $drawingSource))
}

function Get-VerifiedDrawing {
    foreach ($attempt in (Find-Attempts 'build')) {
        $path = Join-Path $attempt.FullName 'assembly-drawing.idw'
        $report = Read-Receipt (Join-Path $attempt.FullName 'drawing-build.json')
        $identity = Read-Receipt (Join-Path $attempt.FullName 'inputs.json')
        if ($report.status -eq 'ok' -and $report.native_top_scope_verified -eq $true -and
            $report.sheet_count -eq 20 -and $report.view_count -eq 120 -and
            $identity.canonical_top_sha256 -ieq $canonicalFingerprint -and
            $identity.fixture_manifest_sha256 -ieq $fixtureManifestFingerprint -and
            $identity.drawing_inventory_sha256 -ieq $drawingInventoryFingerprint -and
            $identity.plan_sha256 -ieq $planFingerprint -and $identity.template_sha256 -ieq $templateFingerprint -and
            $identity.native_adapter_sha256 -ieq $adapterFingerprint -and
            $report.native_drawing_source -ieq $drawingSource -and
            $report.native_drawing_source_sha256 -ieq $drawingSourceFingerprint -and
            $report.native_inventory_binding.inventory_sha256 -ieq $drawingInventoryFingerprint -and
            $report.native_inventory_binding.canonical_top_sha256 -ieq $canonicalFingerprint -and
            $report.native_top_inventory.verified_native_direct_links -eq 5000 -and
            [IO.File]::Exists($path) -and (Digest $path) -ieq $report.native_drawing_sha256) { return $path }
    }
    return $null
}

function Test-RecordedSources($Recorded, $Expected) {
    $names = @($Recorded.PSObject.Properties.Name | Sort-Object -CaseSensitive)
    $required = @($Expected.Keys | Sort-Object -CaseSensitive)
    if (($names -join '|') -cne ($required -join '|')) { return $false }
    foreach ($role in $required) {
        if ($Recorded.$role -ine $Expected[$role]) { return $false }
    }
    return $true
}

function Test-DrawingPairBindings($Protocol, $Qualification, $Rows, $Expected, $NativeSources) {
    $different = @($Expected.Keys | Where-Object { $Protocol.fingerprints.$_ -ine $Expected[$_] })
    if ($different.Count) { return $false }
    if (-not (Test-RecordedSources $Protocol.fingerprints.inventor_sources_by_role $NativeSources)) { return $false }

    $warmNative = $Qualification.rows.inventor
    $warmOpus = $Qualification.rows.opus
    $instance = $warmNative.native_process_instance
    if ($instance -isnot [string] -or $instance -cnotmatch '^[0-9a-f]{64}$' -or
        $warmNative.block -ne 0 -or $warmOpus.block -ne 0) {
        return $false
    }
    foreach ($row in @($warmNative, $warmOpus) + @($Rows)) {
        if ($row.scenario -cne 'drawing-120-exact-batch' -or $row.status -cne 'ok' -or $row.correctness -ne $true) {
            return $false
        }
        switch -CaseSensitive ($row.app) {
            'inventor' {
                if ($row.fixture_sha256 -ine $NativeSources.drawing -or $row.native_process_instance -cne $instance -or
                    -not (Test-RecordedSources $row.source_sha256 $NativeSources)) { return $false }
            }
            'opus' {
                if ($row.fixture_sha256 -ine $Expected.opus_source) { return $false }
            }
            default { return $false }
        }
    }
    return $warmNative.app -ceq 'inventor' -and $warmOpus.app -ceq 'opus'
}

function Find-VerifiedPairs([string]$Drawing) {
    $inventory = Read-Receipt $drawingInventory
    $expected = @{
        opus_source = Digest $opus; inventor_native = Digest $Drawing; inventor_fixture_manifest = $fixtureManifestFingerprint
        drawing_source = $drawingSourceFingerprint; bolt = Digest (Join-Path $fixtureRoot 'parts/bolt-0000.ipt')
        drawing_plan = $planFingerprint
        canonical_assembly = $canonicalFingerprint; drawing_inventory = $drawingInventoryFingerprint
        drawing_source_binding = Digest $drawingBinding; inventor_closure = $inventory.closure_sha256
    }
    $nativeSources = @{
        assembly = $expected.drawing_source; bolt = $expected.bolt; drawing = $expected.inventor_native
        fixture = $expected.inventor_fixture_manifest; plan = $expected.drawing_plan
        canonical_assembly = $expected.canonical_assembly; drawing_inventory = $expected.drawing_inventory
        drawing_source_binding = $expected.drawing_source_binding
    }
    foreach ($attempt in (Find-Attempts 'pairs')) {
        $summary = Read-Receipt (Join-Path $attempt.FullName 'summary.json')
        $protocol = Read-Receipt (Join-Path $attempt.FullName 'protocol.json')
        $qualification = Read-Receipt (Join-Path $attempt.FullName 'qualification.json')
        $raw = Join-Path $attempt.FullName 'results.jsonl'
        if ($summary.qualification_passed -ne $true -or $summary.run_id -ne $protocol.run_id -or
            $summary.drawing_closure_integrity.ok -ne $true -or
            $summary.drawing_closure_integrity.admitted_sha256 -ine $expected.inventor_closure -or
            $summary.drawing_closure_integrity.final_sha256 -ine $expected.inventor_closure -or
            $protocol.scheduled_trials -ne $Trials -or $qualification.ok -ne $true -or
            $qualification.baseline.equivalent -ne $true -or $qualification.edited.equivalent -ne $true -or
            -not [IO.File]::Exists($raw)) { continue }
        try { $rows = @(Get-Content -LiteralPath $raw -Encoding UTF8 | ForEach-Object { ConvertFrom-Json -InputObject $_ }) }
        catch { continue }
        $groups = @($rows | Group-Object block)
        if ($rows.Count -ne 2*$Trials -or $groups.Count -ne $Trials -or
            -not (Test-DrawingPairBindings $protocol $qualification $rows $expected $nativeSources)) { continue }
        $invalid = @($rows | Where-Object { $_.run_id -ne $summary.run_id -or $_.block -lt 1 -or $_.block -gt $Trials })
        if ($invalid.Count) { continue }
        $badBlock = @($groups | Where-Object { $_.Count -ne 2 -or
            ((@($_.Group.app | Sort-Object) -join '|') -cne 'inventor|opus') -or
            ((@($_.Group.order | Sort-Object) -join '|') -cne '0|1') })
        if (-not $badBlock.Count) { return $attempt.FullName }
    }
    return $null
}

$out = Absolute-Path $RunDirectory
$fixtureRoot = Absolute-Path $Fixture
$drawingSource = Join-Path $fixtureRoot 'drawing-source.iam'
$drawingInventory = Join-Path $fixtureRoot 'state/drawing-inventory.json'
$drawingBinding = Join-Path $fixtureRoot 'state/drawing-source-binding.json'
$canonicalTop = Join-Path $fixtureRoot 'assembly.iam'
$fixtureManifest = Join-Path $fixtureRoot 'fixture.json'
$adapter = Join-Path $PSScriptRoot 'inventor_drawing.ps1'
$pilotVerifier = Join-Path $PSScriptRoot 'verify_hidden_lines.py'
$windowShell = Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe'
$python = Join-Path $repo '.venv/Scripts/python.exe'
$template = Existing-File $MetricIdwTemplate
if ([IO.Path]::GetExtension($template) -ine '.idw') { throw 'Supply the registered metric IDW template.' }
$planPath = Existing-File $Plan
$assemblyProtocol = Read-Receipt (Existing-File 'phase4/data/assembly/protocol.json')
$assemblySpec = $assemblyProtocol.scenarios.'assembly-50k-first-exact-edit'.manifest_sha256
if ($assemblySpec -cnotmatch '^[0-9a-f]{64}$') { throw 'The registered assembly manifest hash is unavailable.' }
$pilotTop = Existing-File $PilotSource
$opusPilot = Existing-File $OpusPilotSource
$pilotFingerprint = Digest $pilotTop
$opusPilotFingerprint = Digest $opusPilot
$planFingerprint = Digest $planPath
$templateFingerprint = Digest $template
$adapterFingerprint = Digest $adapter
$opusDrawingFingerprint = Digest (Join-Path $repo 'phase3/drawing.py')
$verifierFingerprint = Digest $pilotVerifier
$pilotAccepted = Find-Attempts 'pilot' | Where-Object { Test-PilotReceipt $_.FullName } | Select-Object -First 1
$fixtureRecord = Read-Receipt $fixtureManifest
if ($Describe) {
    [ordered]@{
        output = $out; through = $Through; trials = $Trials
        accepted_pilot = $pilotAccepted.FullName; fixture_sealed = Test-SealedAssembly $fixtureRecord
        prepared_top_exists = [IO.File]::Exists($drawingSource)
    } | ConvertTo-Json
    exit 0
}

[void][IO.Directory]::CreateDirectory($out)
$lease = [IO.File]::Open((Join-Path $out 'drawing-controller.lock'), [IO.FileMode]::OpenOrCreate,
                        [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
try {
    # Recheck after taking the run-directory lease.
    $pilotAccepted = Find-Attempts 'pilot' | Where-Object { Test-PilotReceipt $_.FullName } | Select-Object -First 1
    if ($null -eq $pilotAccepted) {
        $attempt = New-Attempt 'pilot'
        $pilotIdw = Join-Path $attempt 'pilot.idw'
        $build = Join-Path $attempt 'pilot-build.json'
        $inspection = Join-Path $attempt 'pilot-inspect.json'
        $proof = Join-Path $attempt 'pilot-proof.json'
        Run-Stage 'pilot_build' $build $windowShell @(
            '-NoProfile', '-NonInteractive', '-Sta', '-File', $adapter, '-Action', 'build-top-pilot',
            '-UsePreparedTop', '-FixtureAssembly', $pilotTop, '-Drawing', $pilotIdw,
            '-Plan', $planPath, '-Template', $template, '-ReportFile', $build,
            '-ProgressLog', (Join-Path $attempt 'pilot-build.log')
        ) -Quiet
        Run-Stage 'pilot_reopen' $inspection $windowShell @(
            '-NoProfile', '-NonInteractive', '-Sta', '-File', $adapter, '-Action', 'inspect',
            '-TopAssociation', '-DiscoverySubset', '-FixtureAssembly', $pilotTop,
            '-Drawing', $pilotIdw, '-Plan', $planPath, '-ReportFile', $inspection
        ) -Quiet
        Run-Stage 'pilot_parity' $proof $python @(
            '-m', 'phase4.verify_hidden_lines', '--source', $opusPilot, '--native', $inspection, '--output', $proof
        )
        $nativeWitness = Read-Receipt $inspection
        $parityProof = Read-Receipt $proof
        $idwFingerprint = Digest $pilotIdw
        if (-not (Test-PilotProof $nativeWitness $parityProof) -or $nativeWitness.native_drawing_sha256 -ine $idwFingerprint -or
            (Digest $pilotTop) -ine $pilotFingerprint) {
            Write-Stage 'pilot_qualification' 'failed' $inspection 2
            throw 'The pilot did not prove all six saved native views, 18 vector layers and actual scope/annotations.'
        }
        $accepted = Join-Path $attempt 'accepted.json'
        Write-Receipt $accepted ([ordered]@{
            schema = 'opus.phase4.drawing-pilot-receipt.v1'; pilot_source_sha256 = $pilotFingerprint
            opus_source_sha256 = $opusPilotFingerprint; plan_sha256 = $planFingerprint
            template_sha256 = $templateFingerprint; native_adapter_sha256 = $adapterFingerprint
            opus_drawing_sha256 = $opusDrawingFingerprint; pilot_verifier_sha256 = $verifierFingerprint
            idw_sha256 = $idwFingerprint; inspect_sha256 = Digest $inspection; proof_sha256 = Digest $proof
        })
        Write-Stage 'pilot_qualification' 'completed' $accepted
    } else { Write-Stage 'pilot_qualification' 'reused' $pilotAccepted.FullName }
    if ($Through -eq 'pilot') { exit 0 }

    $fixtureRecord = Read-Receipt $fixtureManifest
    if (-not (Test-SealedAssembly $fixtureRecord)) {
        Write-Stage 'large_assembly_fixture' 'blocked' $fixtureManifest 2
        throw 'A sealed full native assembly fixture must exist before building 120 views.'
    }
    $canonicalFingerprint = Digest $canonicalTop
    $fixtureManifestFingerprint = Digest $fixtureManifest
    $drawingInventoryFingerprint = Get-LargeDrawingInventory
    if (([IO.File]::Exists($drawingSource) -or [IO.File]::Exists($drawingBinding)) -and -not (Test-PreparedDrawingSource)) {
        Write-Stage 'prepared_drawing_source_binding' 'blocked' $drawingBinding 2
        throw 'An existing drawing source or binding failed the sealed derivation check. Preserve both for review.'
    }
    $drawingSourceFingerprint = if ([IO.File]::Exists($drawingSource)) { Digest $drawingSource }
    $drawing = Get-VerifiedDrawing
    if (-not $drawing) {
        $attempt = New-Attempt 'build'
        $drawing = Join-Path $attempt 'assembly-drawing.idw'
        $reportPath = Join-Path $attempt 'drawing-build.json'
        Write-Receipt (Join-Path $attempt 'inputs.json') ([ordered]@{
            canonical_top_sha256 = $canonicalFingerprint; fixture_manifest_sha256 = $fixtureManifestFingerprint
            drawing_inventory_sha256 = $drawingInventoryFingerprint
            plan_sha256 = $planFingerprint; template_sha256 = $templateFingerprint
            native_adapter_sha256 = $adapterFingerprint
        })
        $arguments = @('-NoProfile', '-NonInteractive', '-Sta', '-File', $adapter, '-Action', 'build-top',
                       '-Drawing', $drawing, '-Plan', $planPath, '-Template', $template,
                       '-ReportFile', $reportPath, '-ProgressLog', (Join-Path $attempt 'drawing-build.log'))
        if ($drawingSourceFingerprint) {
            $arguments += @('-UsePreparedTop', '-FixtureAssembly', $drawingSource)
            Write-Stage 'prepared_drawing_source' 'validating' $drawingSource
        } else { $arguments += @('-HiddenTopSource', '-FixtureAssembly', $canonicalTop) }
        Run-Stage 'drawing_build' $reportPath $windowShell $arguments -Quiet
        $drawingSourceFingerprint = Digest $drawingSource
        if (-not (Test-PreparedDrawingSource) -or -not (Get-VerifiedDrawing) -or
            (Digest $canonicalTop) -ine $canonicalFingerprint) {
            Write-Stage 'drawing_build_receipt' 'failed' $reportPath 2
            throw 'The full native drawing receipt or sealed canonical source failed validation.'
        }
        Write-Stage 'drawing_build_receipt' 'completed' $reportPath
    } else { Write-Stage 'drawing_build_receipt' 'reused' $drawing }
    if ($Through -eq 'build') { exit 0 }

    $opus = Existing-File $OpusSource
    $acceptedPairs = Find-VerifiedPairs $drawing
    if ($acceptedPairs) { Write-Stage 'drawing_pairs' 'reused' $acceptedPairs; exit 0 }
    $pairAttempt = New-Attempt 'pairs'
    Run-Stage 'drawing_pairs' $pairAttempt $python @(
        '-u', '-m', 'phase4.paired_native', '--task', 'drawing-120-exact-batch',
        '--source', $opus, '--fixture', $fixtureRoot, '--plan', $planPath, '--drawing', $drawing,
        '--output', $pairAttempt, '--trials', [string]$Trials, '--request-timeout', [string]$RequestTimeoutSeconds
    )
    if ((Find-VerifiedPairs $drawing) -ine $pairAttempt) {
        Write-Stage 'drawing_pairs_receipt' 'failed' $pairAttempt 2
        throw 'The paired runner did not leave a complete, equivalent paired receipt.'
    }
    Write-Stage 'drawing_pairs_receipt' 'completed' (Join-Path $pairAttempt 'summary.json')
} finally {
    $lease.Dispose()
}

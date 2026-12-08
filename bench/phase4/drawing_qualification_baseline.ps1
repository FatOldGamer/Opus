function Get-PinnedDrawingSha256([byte[]]$Bytes) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($Bytes)).Replace('-', '').ToLowerInvariant() }
    finally { $sha.Dispose() }
}

function Read-PinnedDrawingArtifact([string]$Path, [string]$Sha256) {
    if ($Sha256 -notmatch '^[0-9a-f]{64}$') { throw "Missing expected SHA-256 for '$Path'." }
    $bytes = [IO.File]::ReadAllBytes([IO.Path]::GetFullPath($Path))
    if ((Get-PinnedDrawingSha256 $bytes) -ine $Sha256) { throw "Unexpected drawing evidence SHA-256 for '$Path'." }
    $payload = [Text.UTF8Encoding]::new($false, $true).GetString($bytes).TrimStart([char]0xFEFF)
    return ConvertFrom-Json -InputObject $payload
}

function ConvertTo-OrderedDrawingWitness($Value) {
    if ($Value -is [PSCustomObject]) {
        $ordered = [ordered]@{}
        foreach ($property in $Value.PSObject.Properties) {
            $ordered[$property.Name] = ConvertTo-OrderedDrawingWitness $property.Value
        }
        return ,$ordered
    }
    # Projection arrays contain only numeric arrays and ordered scalar lists.
    return ,$Value
}

function Assert-PinnedDrawingInventoryBinding($Binding, [Collections.IDictionary]$SourceSha256) {
    if ($Binding.schema -cne 'opus.phase4.drawing-source-binding.v1' -or
        $Binding.inventory_sha256 -ine $SourceSha256['drawing_inventory'] -or
        $Binding.canonical_top_sha256 -ine $SourceSha256['canonical_assembly'] -or
        $Binding.prepared_source_sha256 -ine $SourceSha256['assembly']) {
        throw 'The drawing evidence has an unrelated prepared native assembly binding.'
    }
}

function Read-PinnedDrawingQualificationBaseline {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$NativeReceipt,
        [Parameter(Mandatory)] [string]$BuildReceipt,
        [Parameter(Mandatory)] [string]$ParityProof,
        [Parameter(Mandatory)] [Collections.IDictionary]$ArtifactSha256,
        [Parameter(Mandatory)] [Collections.IDictionary]$SourceSha256,
        [Parameter(Mandatory)] [string]$ClosureSha256,
        [Parameter(Mandatory)] [Collections.IDictionary]$Runtime,
        [Parameter(Mandatory)] [string]$ContractSha256,
        [Parameter(Mandatory)] [double]$ChordTolerancePaperMm
    )

    $roles = @('drawing', 'plan', 'bolt', 'assembly', 'fixture', 'canonical_assembly', 'drawing_inventory', 'drawing_source_binding')
    if ($SourceSha256.Count -ne $roles.Count -or $ClosureSha256 -notmatch '^[0-9a-f]{64}$' -or
        $ContractSha256 -notmatch '^[0-9a-f]{64}$') {
        throw 'The current drawing corpus, closure and contract must all be pinned.'
    }
    $envelope = Read-PinnedDrawingArtifact $NativeReceipt $ArtifactSha256['native_receipt']
    if ($envelope.case -cne 'drawing' -or $envelope.request -cne 'warm' -or
        $envelope.status -cne 'native_rejected' -or $envelope.process_instance -cnotmatch '^[0-9a-f]{64}$' -or
        @($envelope.source_sha256.PSObject.Properties).Count -ne $roles.Count) {
        throw 'The native receipt is not the pinned drawing qualification attempt.'
    }
    foreach ($role in $roles) {
        if ($SourceSha256[$role] -notmatch '^[0-9a-f]{64}$' -or $envelope.source_sha256.$role -ine $SourceSha256[$role]) {
            throw "The previous native drawing receipt has a different source for '$role'."
        }
    }
    $report = $envelope.report
    $build = Read-PinnedDrawingArtifact $BuildReceipt $ArtifactSha256['build_receipt']
    foreach ($item in @($report, $build)) {
        if ($item.schema -cne 'opus.phase4.inventor_drawing_pilot.v1' -or $item.scenario -cne 'drawing-120-exact-batch' -or
            $item.sheet_count -ne 20 -or $item.view_count -ne 120 -or $item.chord_tolerance_paper_mm -ne $ChordTolerancePaperMm -or
            $item.native_top_scope_verified -ne $true -or $item.native_drawing_sha256 -ine $SourceSha256['drawing'] -or
            $item.saved_prior_readiness.document_requires_update -ne $false -or @($item.saved_prior_readiness.unfinished).Count -ne 0) {
            throw 'The pinned native drawing receipt does not prove the required exact baseline state.'
        }
        foreach ($key in @('display_version', 'build', 'product_edition', 'api')) {
            if ($null -eq $Runtime[$key] -or $item.runtime.$key -cne $Runtime[$key]) {
                throw "The current native Inventor runtime differs from the drawing proof at '$key'."
            }
        }
        Assert-PinnedDrawingInventoryBinding $item.native_inventory_binding $SourceSha256
        $inventory = $item.native_top_inventory
        if ($inventory.modules -ne 5000 -or $inventory.verified_native_direct_links -ne 5000 -or
            $inventory.leaf_occurrences -ne 50000 -or $inventory.recursive_documents -ne 10000 -or
            $inventory.closure_sha256 -ine $ClosureSha256 -or $inventory.inventory_sha256 -ine $SourceSha256['drawing_inventory']) {
            throw 'The full native top inventory in the pinned receipt differs from the current sealed corpus.'
        }
    }
    if ($report.action -cne 'update' -or $report.status -cne 'timeout' -or $report.deadline_ms -ne 180000 -or
        $report.action_elapsed_at_timeout_ms -lt 180000 -or $report.native_saved_baseline_verified -ne $true -or
        $report.native_update_verified -ne $false -or $report.native_shared_part_sha256 -ine $SourceSha256['bolt'] -or
        $report.original_native_top_sha256 -ine $SourceSha256['assembly'] -or
        $build.action -cne 'build-top' -or $build.status -cne 'ok' -or
        $build.native_drawing_source_sha256 -ine $SourceSha256['assembly'] -or
        $build.original_native_top_sha256 -ine $SourceSha256['canonical_assembly']) {
        throw 'The pinned artifacts do not establish a reopened native baseline and its matching published drawing.'
    }

    $witness = ConvertTo-OrderedDrawingWitness $report.baseline
    if ($witness -isnot [Collections.IDictionary] -or $witness.Count -ne 7 -or
        $witness.views.Count -ne 120 -or $witness.native_design_view_scopes.Count -ne 20 -or
        $witness.dimensions_mm.Count -ne 20 -or $witness.bom_cells.Count -ne 20 -or
        $witness.bom_quantities.Count -ne 20 -or $witness.balloons.Count -ne 20) {
        throw 'The previous native qualification baseline witness is incomplete.'
    }
    $direct = $witness['direct_top_inventory']
    $inventory = $report.native_top_inventory
    foreach ($key in @('modules', 'leaf_occurrences', 'recursive_documents', 'verified_native_direct_links', 'closure_sha256', 'inventory_sha256', 'method')) {
        if ($direct[$key] -cne $inventory.$key -or $direct[$key] -cne $build.native_top_inventory.$key) {
            throw "The pinned baseline has inconsistent native top evidence for '$key'."
        }
    }
    $directJson = ConvertTo-Json -InputObject $direct -Depth 30 -Compress
    $directSha = Get-PinnedDrawingSha256 ([Text.Encoding]::UTF8.GetBytes($directJson))
    if ($inventory.verification_reused -ne $false -or $inventory.native_direct_descriptor_count -ne 5000 -or
        $inventory.live_selected_native_direct_links -ne 5000 -or $inventory.warm_native_direct_witness_sha256 -cne $directSha) {
        throw 'The previous native qualification did not independently prove all 5,000 top links.'
    }
    $savedBaseline = [ordered]@{}
    foreach ($key in $witness.Keys) {
        if ($key -cne 'direct_top_inventory') { $savedBaseline[$key] = $witness[$key] }
    }
    if ((ConvertTo-Json -InputObject $savedBaseline -Depth 30 -Compress) -cne
        (ConvertTo-Json -InputObject $build.baseline -Depth 30 -Compress)) {
        throw 'The reopened baseline geometry and annotations differ from the published drawing baseline.'
    }

    $proof = Read-PinnedDrawingArtifact $ParityProof $ArtifactSha256['parity_proof']
    if ($proof.diagnostic_only -ne $true -or $proof.eligible_for_registered_p95 -ne $false -or
        $proof.equivalent -ne $true -or $proof.registered_action_limit_ms -ne 180000 -or
        $proof.native_exact_views -ne 120 -or $proof.native_exact_readiness.document_requires_update -ne $false -or
        @($proof.native_exact_readiness.unfinished).Count -ne 0 -or
        $proof.native_evidence_quality.task -cne 'drawing-120-exact-batch' -or
        $proof.native_evidence_quality.contract_sha256 -ine $ContractSha256 -or
        $proof.native_evidence_quality.equivalent -ne $true -or $proof.native_evidence_quality.checks -ne 971) {
        throw 'The pinned parity proof does not certify this drawing contract.'
    }
    foreach ($state in @($proof.baseline, $proof.edited)) {
        if ($state.equivalent -ne $true -or $state.checked_layers -ne 360 -or $state.tolerance_model_mm -ne 0.05 -or
            @($state.differences).Count -ne 0 -or $state.exact_frames_and_scope_match -ne $true -or
            $state.dimensions_match -ne $true -or $state.bom_quantities_match -ne $true -or $state.balloon_assignments_match -ne $true) {
            throw 'The pinned proof is missing full native vector and annotation parity.'
        }
    }
    return ,$witness
}

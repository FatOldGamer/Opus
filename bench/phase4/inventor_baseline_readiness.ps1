function Get-NativeDrawingCutoffSnapshot {
    <#
    .SYNOPSIS
    Collects the registered drawing's native readiness after the update call returns.

    .DESCRIPTION
    View and annotation properties are sampled sequentially. The snapshot keeps
    missing evidence distinct from a definite unfinished view. Annotation rows are
    inspected without traversing curves, BOM cells or source documents. Reading
    table and balloon values is limited to sheets whose six views are all exact.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] $Document,
        [Parameter(Mandatory)] [AllowEmptyCollection()] [System.Collections.IDictionary] $Views,
        [ValidateRange(1, 99)] [int] $ExpectedSheetCount = 20,
        [ValidateRange(1, 100)] [int] $ViewsPerSheet = 6
    )

    function Read-SnapshotValue([scriptblock] $Reader, [type] $Expected,
                                [Collections.Generic.List[object]] $Errors, [string] $Property) {
        try {
            $value = & $Reader
            if ($null -eq $value -or -not $Expected.IsInstanceOfType($value)) {
                throw "Expected a native $($Expected.Name) scalar."
            }
            return ,$value
        } catch {
            $Errors.Add([ordered]@{
                property = $Property
                message = $_.Exception.Message
            })
        }
    }

    $startUtc = [DateTime]::UtcNow
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $documentErrors = [Collections.Generic.List[object]]::new()
    $requiresUpdateBefore = Read-SnapshotValue { $Document.RequiresUpdate } ([bool]) $documentErrors 'RequiresUpdate before'
    $sheets = Read-SnapshotValue { ,$Document.Sheets } ([object]) $documentErrors 'Sheets'
    $sheetCount = if ($null -ne $sheets) {
        Read-SnapshotValue { $sheets.Count } ([int]) $documentErrors 'Sheets.Count'
    }
    $rows = [ordered]@{}
    $bySheet = @{}
    $exact = [Collections.Generic.List[string]]::new()
    $pending = [Collections.Generic.List[string]]::new()
    $unknown = [Collections.Generic.List[string]]::new()

    foreach ($key in $Views.Keys) {
        $id = [string]$key
        $view = $Views[$key]
        $errors = [Collections.Generic.List[object]]::new()
        $from = $timer.Elapsed.TotalMilliseconds
        $raster = Read-SnapshotValue { $view.IsRasterView } ([bool]) $errors 'IsRasterView'
        $complete = Read-SnapshotValue { $view.IsUpdateComplete } ([bool]) $errors 'IsUpdateComplete'
        $current = Read-SnapshotValue { $view.UpToDate } ([bool]) $errors 'UpToDate'
        $until = $timer.Elapsed.TotalMilliseconds
        if ($raster -eq $true -or $complete -eq $false -or $current -eq $false) {
            $status = 'pending'
            $pending.Add($id)
        } elseif ($null -eq $raster -or $null -eq $complete -or $null -eq $current) {
            $status = 'unknown'
            $unknown.Add($id)
        } else {
            $status = 'exact'
            $exact.Add($id)
        }
        $rows[$id] = [ordered]@{
            is_raster_view = $raster; is_update_complete = $complete; up_to_date = $current
            status = $status; observed_from_ms = $from; observed_to_ms = $until
            errors = $errors.ToArray()
        }
        if ($id -match '^(s[0-9][0-9])-') {
            $sheetId = $Matches[1]
            if (-not $bySheet.ContainsKey($sheetId)) {
                $bySheet[$sheetId] = @{ exact = 0; pending = 0; unknown = 0 }
            }
            $bySheet[$sheetId][$status]++
        } else {
            $documentErrors.Add([ordered]@{ property = 'registered view ID'; message = "Unregistered sheet prefix in '$id'." })
        }
    }

    $annotationRows = [ordered]@{}
    $annotationCounts = @{ ready = 0; pending = 0; unknown = 0 }
    $sheetLimit = if ($null -eq $sheetCount) { $ExpectedSheetCount } else { [Math]::Max($ExpectedSheetCount, $sheetCount) }
    for ($i = 1; $i -le $sheetLimit; $i++) {
        $id = 's{0:00}' -f $i
        $errors = [Collections.Generic.List[object]]::new()
        $issues = [Collections.Generic.List[string]]::new()
        $from = $timer.Elapsed.TotalMilliseconds
        $viewCounts = $bySheet[$id]
        if ($null -eq $viewCounts) { $viewCounts = @{ exact = 0; pending = 0; unknown = 0 } }
        $sheetIsExact = $viewCounts.exact -eq $ViewsPerSheet -and
            $viewCounts.pending -eq 0 -and $viewCounts.unknown -eq 0
        $row = [ordered]@{
            sheet_index = $i; views = $viewCounts; views_exact = $sheetIsExact
            dimension_count = $null; dimension_attached = $null
            balloon_count = $null; balloon_attached = $null; balloon_parent_view = $null
            balloon_value_count = $null; balloon_static = $null
            balloon_override_present = $null; balloon_item_number_present = $null
            parts_list_count = $null; parts_list_row_count = $null
            rows_and_values_probed = $false
        }
        $sheet = if ($null -ne $sheets) {
            Read-SnapshotValue { ,$sheets.Item($i) } ([object]) $errors 'Sheets.Item'
        }
        if ($null -ne $sheet) {
            $dimensions = Read-SnapshotValue { ,$sheet.DrawingDimensions.GeneralDimensions } ([object]) $errors 'GeneralDimensions'
            $balloons = Read-SnapshotValue { ,$sheet.Balloons } ([object]) $errors 'Balloons'
            $partsLists = Read-SnapshotValue { ,$sheet.PartsLists } ([object]) $errors 'PartsLists'
            if ($null -ne $dimensions) { $row.dimension_count = Read-SnapshotValue { $dimensions.Count } ([int]) $errors 'GeneralDimensions.Count' }
            if ($null -ne $balloons) { $row.balloon_count = Read-SnapshotValue { $balloons.Count } ([int]) $errors 'Balloons.Count' }
            if ($null -ne $partsLists) { $row.parts_list_count = Read-SnapshotValue { $partsLists.Count } ([int]) $errors 'PartsLists.Count' }
            if ($row.dimension_count -eq 1) {
                $row.dimension_attached = Read-SnapshotValue { $dimensions.Item(1).Attached } ([bool]) $errors 'GeneralDimensions.Item(1).Attached'
            }
            $balloon = $null
            if ($row.balloon_count -eq 1) {
                $balloon = Read-SnapshotValue { ,$balloons.Item(1) } ([object]) $errors 'Balloons.Item(1)'
                if ($null -ne $balloon) {
                    $row.balloon_attached = Read-SnapshotValue { $balloon.Attached } ([bool]) $errors 'Balloon.Attached'
                }
            }
            if ($sheetIsExact) {
                $row.rows_and_values_probed = $true
                if ($row.parts_list_count -eq 1) {
                    $row.parts_list_row_count = Read-SnapshotValue { $partsLists.Item(1).PartsListRows.Count } ([int]) $errors 'PartsListRows.Count'
                }
                if ($row.balloon_attached -eq $true) {
                    $row.balloon_parent_view = Read-SnapshotValue { $balloon.ParentView.Name } ([string]) $errors 'Balloon.ParentView.Name'
                    $values = Read-SnapshotValue { ,$balloon.BalloonValueSets } ([object]) $errors 'BalloonValueSets'
                    if ($null -ne $values) {
                        $row.balloon_value_count = Read-SnapshotValue { $values.Count } ([int]) $errors 'BalloonValueSets.Count'
                    }
                    if ($row.balloon_value_count -eq 1) {
                        $value = Read-SnapshotValue { ,$values.Item(1) } ([object]) $errors 'BalloonValueSets.Item(1)'
                        if ($null -ne $value) {
                            $row.balloon_static = Read-SnapshotValue { $value.Static } ([bool]) $errors 'BalloonValueSet.Static'
                            $row.balloon_override_present = Read-SnapshotValue { [bool]$value.OverrideValue } ([bool]) $errors 'BalloonValueSet.OverrideValue'
                            $row.balloon_item_number_present = Read-SnapshotValue { [bool]$value.Value } ([bool]) $errors 'BalloonValueSet.Value'
                        }
                    }
                }
            }
        }
        if ($viewCounts.pending) { $issues.Add('unfinished sheet views') }
        foreach ($kind in 'dimension_count', 'balloon_count', 'parts_list_count') {
            if ($null -ne $row[$kind] -and $row[$kind] -ne 1) { $issues.Add("$kind differs from one") }
        }
        if ($row.dimension_attached -eq $false) { $issues.Add('detached drawing dimension') }
        if ($row.balloon_attached -eq $false) { $issues.Add('detached balloon') }
        if ($null -ne $row.balloon_parent_view -and $row.balloon_parent_view -cne "$id-top") { $issues.Add('unexpected balloon parent view') }
        if ($null -ne $row.balloon_value_count -and $row.balloon_value_count -ne 1) { $issues.Add('balloon value count differs from one') }
        if ($row.balloon_static -eq $true -or $row.balloon_override_present -eq $true -or $row.balloon_item_number_present -eq $false) {
            $issues.Add('balloon item number not live')
        }
        if ($row.parts_list_row_count -eq 0) { $issues.Add('empty parts list') }
        $status = if ($issues.Count) { 'pending' }
            elseif (-not $sheetIsExact -or $null -eq $sheet -or $errors.Count) { 'unknown' }
            else { 'ready' }
        $annotationCounts[$status]++
        $row.status = $status
        $row.issues = $issues.ToArray()
        $row.errors = $errors.ToArray()
        $row.observed_from_ms = $from
        $row.observed_to_ms = $timer.Elapsed.TotalMilliseconds
        $annotationRows[$id] = $row
    }
    $requiresUpdateAfter = Read-SnapshotValue { $Document.RequiresUpdate } ([bool]) $documentErrors 'RequiresUpdate after'
    $timer.Stop()

    $expectedViews = $ExpectedSheetCount * $ViewsPerSheet
    return [ordered]@{
        schema = 'opus.inventor.read_only_drawing_snapshot.v1'
        started_utc = $startUtc.ToString('o')
        elapsed_ms = $timer.Elapsed.TotalMilliseconds
        document_requires_update_before = $requiresUpdateBefore
        document_requires_update_after = $requiresUpdateAfter
        document_errors = $documentErrors.ToArray()
        expected_sheet_count = $ExpectedSheetCount
        observed_sheet_count = $sheetCount
        expected_view_count = $expectedViews
        observed_view_count = $Views.Count
        all_views_exact = $Views.Count -eq $expectedViews -and $exact.Count -eq $expectedViews
        exact_count = $exact.Count; pending_count = $pending.Count; unknown_count = $unknown.Count
        exact_view_ids = $exact.ToArray(); pending_view_ids = $pending.ToArray(); unknown_view_ids = $unknown.ToArray()
        views = $rows
        annotations = [ordered]@{
            scope = 'Structural metadata witness. Separate parity verification compares geometry and BOM contents.'
            ready_count = $annotationCounts.ready; pending_count = $annotationCounts.pending
            unknown_count = $annotationCounts.unknown
            all_sheets_ready = $sheetCount -eq $ExpectedSheetCount -and $annotationCounts.ready -eq $ExpectedSheetCount
            sheets = $annotationRows
        }
    }
}

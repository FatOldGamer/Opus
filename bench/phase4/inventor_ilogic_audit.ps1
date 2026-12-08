[CmdletBinding()]
param(
    [ValidateSet('compile-check', 'audit-small')]
    [string]$Action = 'compile-check',
    [string]$Fixture,
    [string]$ReportFile,
    [string]$Interop = 'C:\Program Files\Autodesk\Inventor 2026\Bin\Autodesk.Inventor.Interop.dll'
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# The rule performs native reads in Inventor's own process. The launcher verifies
# layout and scope independently of the rule before publishing the pilot receipt.
$rule = @'
Sub Main()
    Dim document = TryCast(ThisDoc.Document, Inventor.AssemblyDocument)
    Dim source = System.IO.Path.GetFullPath(CStr(RuleArguments("SourcePath")))
    Dim output = System.IO.Path.GetFullPath(CStr(RuleArguments("OutputPath")))
    Dim root = System.IO.Path.GetDirectoryName(source) & System.IO.Path.DirectorySeparatorChar
    If document Is Nothing OrElse document.IsOpenExpress OrElse _
        Not String.Equals(document.FullFileName, source, StringComparison.OrdinalIgnoreCase) Then
        Throw New InvalidOperationException("Audit requires the intended full native assembly.")
    End If
    If Not output.StartsWith(root, StringComparison.OrdinalIgnoreCase) Then
        Throw New InvalidOperationException("Audit output must be inside the dedicated fixture.")
    End If

    Dim clock = System.Diagnostics.Stopwatch.StartNew()
    Dim rows As New System.Collections.Generic.List(Of String)()
    Dim occurrences = document.ComponentDefinition.Occurrences
    For index As Integer = 1 To occurrences.Count
        Dim item = occurrences.Item(index)
        Dim moduleName = item.Name
        rows.Add(Record("module", moduleName, item.Grounded, Coordinates(item.Transformation), RelativeReference(item, root)))
        Dim definition = TryCast(item.Definition, Inventor.AssemblyComponentDefinition)
        If definition Is Nothing OrElse definition.Joints.Count <> 1 Then
            Throw New InvalidOperationException("Expected one native joint in " & moduleName)
        End If
        Dim joint = definition.Joints.Item(1)
        Dim settings = joint.Definition
        rows.Add(Record("joint", moduleName, CInt(settings.JointType), joint.OccurrenceOne.Name,
            joint.OccurrenceTwo.Name, settings.HasLinearPositionStartLimit, settings.HasLinearPositionEndLimit,
            CDbl(settings.LinearPositionStartLimit) * 10, CDbl(settings.LinearPositionEndLimit) * 10))
        Dim leaves = definition.Occurrences
        For leafIndex As Integer = 1 To leaves.Count
            Dim leaf = leaves.Item(leafIndex)
            rows.Add(Record("leaf", moduleName, leaf.Name, leaf.Grounded, Coordinates(leaf.Transformation), RelativeReference(leaf, root)))
        Next
    Next
    clock.Stop()
    rows.Add(Record("capture-ms", clock.Elapsed.TotalMilliseconds))
    Using file As New System.IO.FileStream(output, System.IO.FileMode.CreateNew, System.IO.FileAccess.Write,
        System.IO.FileShare.None)
        Using writer As New System.IO.StreamWriter(file, New System.Text.UTF8Encoding(False))
            For Each row As String In rows
                writer.WriteLine(row)
            Next
        End Using
    End Using
End Sub

Private Function Record(ParamArray fields As Object()) As String
    Dim parts(fields.Length - 1) As String
    For index As Integer = 0 To fields.Length - 1
        parts(index) = Convert.ToString(fields(index), System.Globalization.CultureInfo.InvariantCulture)
        If parts(index).IndexOfAny(New Char() {ChrW(9), ChrW(10), ChrW(13)}) >= 0 Then
            Throw New InvalidOperationException("A native witness field contains a control character.")
        End If
    Next
    Return String.Join(ChrW(9), parts)
End Function

Private Function Coordinates(matrix As Inventor.Matrix) As String
    Dim point = matrix.Translation
    Return String.Format(System.Globalization.CultureInfo.InvariantCulture, "{0:R},{1:R},{2:R}",
        10 * point.X, 10 * point.Y, 10 * point.Z)
End Function

Private Function RelativeReference(item As Inventor.ComponentOccurrence, root As String) As String
    Dim reference = item.ReferencedDocumentDescriptor.ReferencedFileDescriptor
    If reference.ReferenceMissing Then Throw New InvalidOperationException("Missing native reference for " & item.Name)
    Dim full = System.IO.Path.GetFullPath(reference.FullFileName)
    If Not full.StartsWith(root, StringComparison.OrdinalIgnoreCase) Then
        Throw New InvalidOperationException("Native reference outside dedicated fixture for " & item.Name)
    End If
    Return full.Substring(root.Length).Replace("\"c, "/"c)
End Function
'@

function Test-RuleCompilation {
    $provider = [Microsoft.VisualBasic.VBCodeProvider]::new()
    try {
        $parameters = [CodeDom.Compiler.CompilerParameters]::new()
        $parameters.GenerateInMemory = $true
        $interopPath = [IO.Path]::GetFullPath($Interop)
        [void]$parameters.ReferencedAssemblies.Add($interopPath)
        [void]$parameters.ReferencedAssemblies.Add((Join-Path ([IO.Path]::GetDirectoryName($interopPath)) 'Autodesk.iLogic.Interfaces.dll'))
        $prefix = @'
Imports System
Imports Microsoft.VisualBasic
Public Class MockDocumentContext
    Public Property Document As Inventor.Document
End Class
Public Class ExternalRule
    Public Property ThisDoc As MockDocumentContext
    Public Property RuleArguments As Autodesk.iLogic.Interfaces.IRuleArguments
'@
        $combined = $prefix + "`r`n" + $rule + "`r`nEnd Class"
        $result = $provider.CompileAssemblyFromSource($parameters, [string[]]@($combined))
        if ($result.Errors.HasErrors) { throw (($result.Errors | ForEach-Object { $_.ToString() }) -join "`n") }
        return [ordered]@{ status = 'ok'; audit = 'static_visual_basic_and_installed_inventor_interop'; live_com = $false }
    } finally { $provider.Dispose() }
}

function Get-OwnedDocuments($App, [string]$Root) {
    $prefix = $Root.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    foreach ($doc in $App.Documents) {
        if (([string]$doc.FullFileName).StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) { $doc }
    }
}

function Assert-Position([string]$Raw, $Expected) {
    $observed = $Raw.Split(',')
    if ($observed.Count -ne 3) { throw 'Invalid native witness coordinates.' }
    for ($index = 0; $index -lt 3; $index++) {
        $coordinate = [double]::Parse($observed[$index], [Globalization.CultureInfo]::InvariantCulture)
        if ([double]::IsInfinity($coordinate) -or [double]::IsNaN($coordinate) -or
            [Math]::Abs($coordinate - $Expected[$index]) -gt 1e-6) { throw "Native pose mismatch: $Raw." }
    }
}

function Test-SmallWitness([string]$Capture, $Plan) {
    $modules = @{}
    $joints = @{}
    $leaves = @{}
    $variants = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $roles = @{}
    $rolesPerKind = @{}
    foreach ($item in $Plan.first_module.items) {
        $roles[$item.role] = $item
        $rolesPerKind[$item.definition.kind]++
    }
    $variantsPerKind = [int]($Plan.unique_definitions / $rolesPerKind.Count)
    $elapsed = $null
    foreach ($line in [IO.File]::ReadAllLines($Capture)) {
        $record = $line.Split("`t")
        switch -CaseSensitive ($record[0]) {
            'module' {
                if ($record.Count -ne 5 -or $record[1] -cnotmatch '^m0000[0-9]$' -or $modules.ContainsKey($record[1]) -or
                    $record[2] -ne 'True' -or $record[4] -cne "modules/$($record[1]).iam") { throw 'Invalid module witness.' }
                $index = [int]$record[1].Substring(1)
                Assert-Position $record[3] @(($index % $Plan.grid_columns * 500), ([Math]::Floor($index / $Plan.grid_columns) * 500), 0)
                $modules.Add($record[1], $true)
            }
            'joint' {
                if ($record.Count -ne 9 -or -not $modules.ContainsKey($record[1]) -or $joints.ContainsKey($record[1]) -or
                    ($record[2..8] -join '|') -cne '102403|sled|base|True|True|0|100') { throw 'Invalid native slider witness.' }
                $joints.Add($record[1], $true)
            }
            'leaf' {
                $key = "$($record[1]):$($record[2])"
                if ($record.Count -ne 6 -or -not $modules.ContainsKey($record[1]) -or $leaves.ContainsKey($key) -or
                    -not $roles.ContainsKey($record[2]) -or [bool]::Parse($record[3]) -ne ($record[2] -ne 'sled')) {
                    throw 'Invalid native leaf witness.'
                }
                $role = $roles[$record[2]]
                $kind = $role.definition.kind
                $initialVariant = [int]($role.definition.id.Split(':')[1])
                $index = [int]$record[1].Substring(1)
                $variant = ($index * $rolesPerKind[$kind] + $initialVariant) % $variantsPerKind
                if ($record[5] -cne ('parts/{0}-{1:0000}.ipt' -f $kind, $variant)) { throw 'Unexpected native part reference.' }
                Assert-Position $record[4] $role.translation_mm
                $leaves.Add($key, $true)
                [void]$variants.Add($record[5])
            }
            'capture-ms' {
                if ($null -ne $elapsed -or $record.Count -ne 2) { throw 'Invalid audit duration record.' }
                $elapsed = [double]::Parse($record[1], [Globalization.CultureInfo]::InvariantCulture)
            }
            default { throw 'Unexpected native audit record type.' }
        }
    }
    if ($modules.Count -ne $Plan.modules -or $joints.Count -ne $Plan.modules -or $leaves.Count -ne $Plan.occurrences -or
        $variants.Count -ne $Plan.unique_definitions -or $null -eq $elapsed -or $elapsed -lt 0 -or
        [double]::IsNaN($elapsed) -or [double]::IsInfinity($elapsed)) { throw 'Incomplete native audit witness.' }

    return [ordered]@{ modules = $modules.Count; joints = $joints.Count; occurrences = $leaves.Count;
                     unique_definitions = $variants.Count; capture_ms_in_process = $elapsed }
}

if ($Action -eq 'compile-check') { Test-RuleCompilation | ConvertTo-Json; exit 0 }
if (-not $Fixture -or -not $ReportFile -or [Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') {
    throw 'Use powershell.exe -Sta -Action audit-small -Fixture <dedicated small fixture> -ReportFile <new JSON>.'
}

$root = [IO.Path]::GetFullPath($Fixture)
$reportPath = [IO.Path]::GetFullPath($ReportFile)
if ([IO.Path]::GetExtension($reportPath) -ine '.json' -or [IO.File]::Exists($reportPath)) { throw 'Use a new JSON report.' }
$metadataPath = Join-Path $root 'fixture.json'
$metadata = [IO.File]::ReadAllText($metadataPath) | ConvertFrom-Json
if ($metadata.schema -cne 'opus-inventor-assembly-v1' -or $metadata.size -cne 'small' -or
    $metadata.modules_with_native_slide_limits -ne 10) { throw 'Only the prepared small native slider fixture is accepted.' }
$planJson = & (Join-Path $PSScriptRoot 'inventor_assembly.ps1') -Action plan -Size small
$plan = $planJson | ConvertFrom-Json
$source = Join-Path $root $plan.assembly
$hashBefore = (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash

$app = [Runtime.InteropServices.Marshal]::GetActiveObject('Inventor.Application')
if (-not $app.Ready -or @((Get-OwnedDocuments $app $root)).Count) { throw 'Fixture already open or Inventor is not ready.' }
$addIn = $app.ApplicationAddIns.ItemById('{3BDD8D79-2179-4B11-8A5A-257B1C0263AC}')
if (-not $addIn.Activated) { throw 'The existing Autodesk iLogic add-in is inactive.' }
$automation = $addIn.Automation
$ruleName = 'OpusAudit-' + [Guid]::NewGuid().ToString('N') + '.iLogicVb'
$rulePath = Join-Path $root $ruleName
$capturePath = Join-Path $root ($ruleName + '.tsv')
$stream = [IO.File]::Open($rulePath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
try {
    $bytes = [Text.UTF8Encoding]::new($false).GetBytes($rule)
    $stream.Write($bytes, 0, $bytes.Length)
} finally { $stream.Dispose() }
try {
    $options = $app.TransientObjects.CreateNameValueMap()
    $options.Add('ExpressModeBehavior', 'OpenFull')
    $document = $app.Documents.OpenWithOptions($source, $options, $false)
    $argsMap = $app.TransientObjects.CreateNameValueMap()
    $argsMap.Add('SourcePath', $source)
    $argsMap.Add('OutputPath', $capturePath)
    $callTimer = [Diagnostics.Stopwatch]::StartNew()
    $result = $automation.RunExternalRuleWithArguments($document, $ruleName, $argsMap)
    $callTimer.Stop()
    if ($result -ne 0 -or -not [IO.File]::Exists($capturePath)) { throw "The iLogic rule did not complete successfully ($result)." }
    $witness = Test-SmallWitness $capturePath $plan
} finally {
    try {
        foreach ($doc in @(Get-OwnedDocuments $app $root | Sort-Object { if ($_.FullFileName -eq $source) { 0 }
                    elseif ([IO.Path]::GetExtension($_.FullFileName) -ieq '.iam') { 1 } else { 2 } })) {
            if ($doc.Open) { $doc.Close($true) }
        }
    } finally {
        [IO.File]::Delete($rulePath)
        [IO.File]::Delete($capturePath)
    }
}
if ((Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash -ne $hashBefore) { throw 'The saved native top fixture changed.' }

$receipt = [ordered]@{
    status = 'ok'; audit = 'native_assembly_layout_small_baseline'; runtime_build = $app.SoftwareVersion.BuildIdentifier
    source_sha256 = $hashBefore.ToLowerInvariant(); ilogic_call_ms = $callTimer.Elapsed.TotalMilliseconds
    witness = $witness; timing_scope = 'Small read-only audit pilot, including rule invocation and separate in-process layout capture time.'
}
$json = $receipt | ConvertTo-Json -Depth 5
$file = [IO.File]::Open($reportPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
try {
    $bytes = [Text.UTF8Encoding]::new($false).GetBytes($json + "`r`n")
    $file.Write($bytes, 0, $bytes.Length)
} finally { $file.Dispose() }
$json

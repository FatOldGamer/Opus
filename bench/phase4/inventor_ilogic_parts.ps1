[CmdletBinding()]
param(
    [ValidateSet('compile-check', 'build-small')]
    [string]$Action = 'compile-check',
    [string]$OutputRoot,
    [string]$PrototypeFixture,
    [string]$Interop = 'C:\Program Files\Autodesk\Inventor 2026\Bin\Autodesk.Inventor.Interop.dll'
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# Same 20-definition small recipe as inventor_assembly.ps1. The external rule is
# confined to an owned context and writes independent native files only.
$rule = @'
Sub Main()
    Dim root = System.IO.Path.GetFullPath(CStr(RuleArguments("Root")))
    Dim template = CStr(RuleArguments("Template"))
    Dim prototype = CStr(RuleArguments("Prototype"))
    Dim context = System.IO.Path.Combine(root, "context.ipt")
    If Not String.Equals(ThisDoc.Document.FullFileName, context, StringComparison.OrdinalIgnoreCase) Then
        Throw New InvalidOperationException("Refusing to generate parts from a different rule context.")
    End If

    Dim app As Inventor.Application = ThisApplication
    Dim geometry = app.TransientGeometry
    Dim recipes = System.IO.File.ReadAllLines(System.IO.Path.Combine(root, "recipe.tsv"))
    Dim witnesses As New System.Collections.Generic.List(Of String)()
    Dim identities As New System.Collections.Generic.Dictionary(Of String, Boolean)(StringComparer.OrdinalIgnoreCase)
    Dim timer = System.Diagnostics.Stopwatch.StartNew()
    For Each row As String In recipes
        Dim fields = row.Split(ChrW(9))
        Dim name = fields(0)
        Dim kind = fields(1)
        If name <> System.IO.Path.GetFileName(name) OrElse Not name.EndsWith(".ipt", StringComparison.Ordinal) Then
            Throw New InvalidOperationException("Unexpected native file name.")
        End If
        Dim output = System.IO.Path.Combine(root, "parts", name)
        If System.IO.File.Exists(output) Then Throw New InvalidOperationException("Refusing to replace a native part.")
        Dim seed = template
        If prototype.Length > 0 Then seed = System.IO.Path.Combine(prototype, "parts", kind & "-0000.ipt")
        Dim document = DirectCast(app.Documents.Add(Inventor.DocumentTypeEnum.kPartDocumentObject, seed, False), Inventor.PartDocument)
        Try
            document.UnitsOfMeasure.LengthUnits = Inventor.UnitsTypeEnum.kMillimeterLengthUnits
            Dim def = document.ComponentDefinition
            Dim bore = Number(fields(5))
            If prototype.Length > 0 Then
                def.Parameters.UserParameters.Item("BoreRadius").Expression = Millimeters(bore)
            Else
                BuildPart(def, geometry, kind, Number(fields(2)), Number(fields(3)), Number(fields(4)), bore)
            End If
            If Not document.Update2(False) Then Throw New InvalidOperationException("Native Update2 failed for " & name)
            VerifyPart(document, fields, bore)
            document.SaveAs(output, False)
            If String.IsNullOrEmpty(document.InternalName) OrElse identities.ContainsKey(document.InternalName) Then
                Throw New InvalidOperationException("Native part identity is missing or repeated: " & name)
            End If
            identities.Add(document.InternalName, True)
            witnesses.Add(name & ChrW(9) & document.InternalName)
        Finally
            document.Close(True)
        End Try
    Next
    timer.Stop()
    Dim buildMs = timer.Elapsed.TotalMilliseconds

    timer.Restart()
    For index As Integer = 0 To recipes.Length - 1
        Dim fields = recipes(index).Split(ChrW(9))
        Dim output = System.IO.Path.Combine(root, "parts", fields(0))
        Dim document = DirectCast(app.Documents.Open(output, False), Inventor.PartDocument)
        Try
            Dim actualIdentity = witnesses(index).Split(ChrW(9))(1)
            If document.InternalName <> actualIdentity Then Throw New InvalidOperationException("Native identity changed on reopen.")
            Dim bore = Number(fields(5))
            VerifyPart(document, fields, bore)
            If fields(0).EndsWith("-0000.ipt", StringComparison.Ordinal) Then
                document.ComponentDefinition.Parameters.UserParameters.Item("BoreRadius").Expression = Millimeters(bore + 0.01)
                If Not document.Update2(False) Then Throw New InvalidOperationException("Editable bore update failed.")
                VerifyPart(document, fields, bore + 0.01)
            End If
        Finally
            document.Close(True)
        End Try
    Next
    timer.Stop()
    For Each row As String In recipes
        Dim fields = row.Split(ChrW(9))
        If fields(0).EndsWith("-0000.ipt", StringComparison.Ordinal) Then
            Dim output = System.IO.Path.Combine(root, "parts", fields(0))
            Dim document = DirectCast(app.Documents.Open(output, False), Inventor.PartDocument)
            Try
                VerifyPart(document, fields, Number(fields(5)))
            Finally
                document.Close(True)
            End Try
        End If
    Next
    witnesses.Add("build_ms" & ChrW(9) & FormatNumberExact(buildMs))
    witnesses.Add("reopen_verify_ms" & ChrW(9) & FormatNumberExact(timer.Elapsed.TotalMilliseconds))
    Using stream As New System.IO.FileStream(System.IO.Path.Combine(root, "witness.tsv"), System.IO.FileMode.CreateNew)
        Using writer As New System.IO.StreamWriter(stream, New System.Text.UTF8Encoding(False))
            For Each row As String In witnesses
                writer.WriteLine(row)
            Next
        End Using
    End Using
End Sub

Private Sub BuildPart(def As Inventor.PartComponentDefinition, geo As Inventor.TransientGeometry, kind As String,
    length As Double, depth As Double, height As Double, bore As Double)
    Dim xy = def.WorkPlanes.Item(3)
    Dim sketch = def.Sketches.Add(xy, False)
    Dim centerX = length / 20
    Dim centerY = depth / 20
    Dim origin = sketch.ModelToSketchSpace(geo.CreatePoint(0, 0, 0))
    If kind = "bolt" Then
        sketch.SketchCircles.AddByCenterRadius(origin, 0.25)
        centerX = 0
        centerY = 0
    Else
        sketch.SketchLines.AddAsTwoPointRectangle(origin, sketch.ModelToSketchSpace(geo.CreatePoint(length / 10, depth / 10, 0)))
    End If
    Dim features = def.Features.ExtrudeFeatures
    Dim stock = features.CreateExtrudeDefinition(sketch.Profiles.AddForSolid(), Inventor.PartFeatureOperationEnum.kJoinOperation)
    stock.SetDistanceExtent(Millimeters(height), Inventor.PartFeatureExtentDirectionEnum.kPositiveExtentDirection)
    features.Add(stock)

    def.Parameters.UserParameters.AddByExpression("BoreRadius", Millimeters(bore), "mm")
    Dim hole = def.Sketches.Add(xy, False)
    Dim center = hole.ModelToSketchSpace(geo.CreatePoint(centerX, centerY, 0))
    Dim label = hole.ModelToSketchSpace(geo.CreatePoint(centerX + 0.2, centerY + 0.2, 0))
    Dim circle = hole.SketchCircles.AddByCenterRadius(center, bore / 10)
    hole.GeometricConstraints.AddGround(circle.CenterSketchPoint)
    Dim dimension = hole.DimensionConstraints.AddRadius(circle, label, False)
    dimension.Parameter.Expression = "BoreRadius"
    Dim cut = features.CreateExtrudeDefinition(hole.Profiles.AddForSolid(), Inventor.PartFeatureOperationEnum.kCutOperation)
    cut.SetThroughAllExtent(Inventor.PartFeatureExtentDirectionEnum.kPositiveExtentDirection)
    features.Add(cut)

    If kind = "base" OrElse kind = "sled" Then
        Dim plane = xy
        Dim x As Double = 0, y As Double = 0, z As Double = 0
        If kind = "base" Then
            plane = def.WorkPlanes.AddByPlaneAndOffset(xy, "22 mm", True)
            x = 4 : y = 2 : z = 2.2
        End If
        Dim axis = def.Sketches.Add(plane, False)
        Dim start = axis.ModelToSketchSpace(geo.CreatePoint(x, y, z))
        Dim ending = axis.ModelToSketchSpace(geo.CreatePoint(x + 1, y, z))
        Dim line = axis.SketchLines.AddByTwoPoints(start, ending)
        axis.GeometricConstraints.AddGround(line)
        axis.Name = "OpusSlideAxis"
        axis.Visible = False
    End If
End Sub

Private Sub VerifyPart(document As Inventor.PartDocument, fields As String(), bore As Double)
    Dim def = document.ComponentDefinition
    Dim label = fields(0)
    Dim kind = fields(1)
    If document.RequiresUpdate OrElse document.ReferencedDocumentDescriptors.Count <> 0 OrElse def.SurfaceBodies.Count <> 1 Then
        Throw New InvalidOperationException("Native part is stale, dependent or not one body: " & label)
    End If
    Dim features = def.Features.ExtrudeFeatures
    If features.Count <> 2 OrElse features.Item(1).Definition.Operation <> Inventor.PartFeatureOperationEnum.kJoinOperation OrElse
        features.Item(2).Definition.Operation <> Inventor.PartFeatureOperationEnum.kCutOperation Then
        Throw New InvalidOperationException("Expected native stock and bore extrusions: " & label)
    End If
    Dim body = def.SurfaceBodies.Item(1)
    If Not body.IsSolid Then Throw New InvalidOperationException("Native part is not a solid: " & label)
    Near(10 * def.Parameters.UserParameters.Item("BoreRadius").Value, bore, 0.000001, label & " radius")
    Dim dimension = DirectCast(def.Sketches.Item(2).DimensionConstraints.Item(1), Inventor.RadiusDimConstraint)
    If dimension.Parameter.Expression <> "BoreRadius" Then Throw New InvalidOperationException("Lost editable bore link: " & label)

    Dim length = Number(fields(2)), depth = Number(fields(3)), height = Number(fields(4))
    Dim low = 0.0, right = length, back = depth, area = length * depth
    If kind = "bolt" Then
        low = -2.5 : right = 2.5 : back = 2.5 : area = Math.PI * 2.5 * 2.5
    End If
    Dim bounds = body.PreciseRangeBox
    PointNear(bounds.MinPoint, low, low, 0, label & " lower bounds")
    PointNear(bounds.MaxPoint, right, back, height, label & " upper bounds")
    Dim mass = def.MassProperties
    mass.Accuracy = Inventor.MassPropertiesAccuracyEnum.k_VeryHigh
    mass.CacheResultsOnCompute = False
    Near(1000 * mass.Volume, (area - Math.PI * bore * bore) * height, 0.00001, label & " volume")

    If kind = "base" OrElse kind = "sled" Then
        Dim axis = def.Sketches.Item("OpusSlideAxis")
        If axis.Visible OrElse axis.SketchLines.Count <> 1 Then Throw New InvalidOperationException("Invalid native slide axis: " & label)
        Dim line = axis.SketchLines.Item(1)
        Dim x As Double = 0, y As Double = 0, z As Double = 0
        If kind = "base" Then
            x = 40 : y = 20 : z = 22
        End If
        PointNear(axis.SketchToModelSpace(line.StartSketchPoint.Geometry), x, y, z, label & " axis start")
        PointNear(axis.SketchToModelSpace(line.EndSketchPoint.Geometry), x + 10, y, z, label & " axis end")
    End If
End Sub

Private Sub PointNear(point As Inventor.Point, x As Double, y As Double, z As Double, label As String)
    Near(10 * point.X, x, 0.000001, label & " X")
    Near(10 * point.Y, y, 0.000001, label & " Y")
    Near(10 * point.Z, z, 0.000001, label & " Z")
End Sub

Private Sub Near(actual As Double, expected As Double, tolerance As Double, label As String)
    If Double.IsNaN(actual) OrElse Double.IsInfinity(actual) OrElse Math.Abs(actual - expected) > tolerance Then
        Throw New InvalidOperationException(label & " expected " & expected & ", observed " & actual)
    End If
End Sub

Private Function Number(value As String) As Double
    Return Double.Parse(value, System.Globalization.CultureInfo.InvariantCulture)
End Function

Private Function Millimeters(value As Double) As String
    Return FormatNumberExact(value) & " mm"
End Function

Private Function FormatNumberExact(value As Double) As String
    Return value.ToString("0.###############", System.Globalization.CultureInfo.InvariantCulture)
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
    Public Property ThisApplication As Inventor.Application
    Public Property RuleArguments As Autodesk.iLogic.Interfaces.IRuleArguments
'@
        $result = $provider.CompileAssemblyFromSource($parameters, [string[]]@($prefix + "`r`n" + $rule + "`r`nEnd Class"))
        if ($result.Errors.HasErrors) { throw (($result.Errors | ForEach-Object { $_.ToString() }) -join "`n") }
    } finally { $provider.Dispose() }
}

function Get-Recipe {
    $kinds = [ordered]@{ base = @(200, 120, 12); rail = @(160, 10, 10); sled = @(40, 80, 10);
                         spacer = @(8, 8, 8); bolt = @(5, 5, 6) }
    $index = 0
    for ($variant = 0; $variant -lt 4; $variant++) {
        foreach ($kind in $kinds.Keys) {
            $radius = (0.4 + 0.5 * $index / 20).ToString('0.###############', [Globalization.CultureInfo]::InvariantCulture)
            $fields = @(('{0}-{1:0000}.ipt' -f $kind, $variant), $kind) + $kinds[$kind] + $radius
            $fields -join "`t"
            $index++
        }
    }
}

$recipe = @(Get-Recipe)
if ($Action -eq 'compile-check') {
    Test-RuleCompilation
    [ordered]@{ status = 'ok'; parts = $recipe.Count; native_rule = 'compiled against installed interop'; live_com = $false } | ConvertTo-Json
    exit 0
}
if (-not $OutputRoot -or [Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') {
    throw 'Use powershell.exe -Sta -Action build-small -OutputRoot <new dedicated directory>.'
}

$root = [IO.Path]::GetFullPath($OutputRoot)
if (Test-Path -LiteralPath $root) { throw 'Use a new dedicated output directory.' }
$prototype = ''
if ($PrototypeFixture) {
    $prototype = [IO.Path]::GetFullPath($PrototypeFixture)
    foreach ($kind in 'base', 'rail', 'sled', 'spacer', 'bolt') {
        if (-not [IO.File]::Exists((Join-Path $prototype "parts/$kind-0000.ipt"))) { throw "Missing prepared seed for $kind." }
    }
}

$app = [Runtime.InteropServices.Marshal]::GetActiveObject('Inventor.Application')
if (-not $app.Ready -or -not $app.Visible) { throw 'The existing desktop Inventor session is not ready.' }
$addIn = $app.ApplicationAddIns.ItemById('{3BDD8D79-2179-4B11-8A5A-257B1C0263AC}')
if (-not $addIn.Activated) { throw 'The existing Autodesk iLogic add-in is inactive.' }
$automation = $addIn.Automation
$template = $app.FileManager.GetTemplateFile(12290)
[void][IO.Directory]::CreateDirectory((Join-Path $root 'parts'))
$encoding = [Text.UTF8Encoding]::new($false)
$ruleName = 'OpusBenchmarkParts.iLogicVb'
[IO.File]::WriteAllText((Join-Path $root $ruleName), $rule, $encoding)
[IO.File]::WriteAllLines((Join-Path $root 'recipe.tsv'), [string[]]$recipe, $encoding)

$context = $app.Documents.Add(12290, $template, $false)
try {
    $context.SaveAs((Join-Path $root 'context.ipt'), $false)
    $ruleArguments = $app.TransientObjects.CreateNameValueMap()
    $ruleArguments.Add('Root', $root)
    $ruleArguments.Add('Template', $template)
    $ruleArguments.Add('Prototype', $prototype)
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $returnCode = $automation.RunExternalRuleWithArguments($context, $ruleName, $ruleArguments)
    $timer.Stop()
    if ($returnCode -ne 0) { throw "iLogic returned $returnCode." }
} finally { $context.Close($true) }

$observations = [IO.File]::ReadAllLines((Join-Path $root 'witness.tsv'))
if ($observations.Length -ne 22) { throw 'The native pilot did not verify exactly 20 parts.' }
$parts = @(for ($index = 0; $index -lt 20; $index++) {
    $entry = $observations[$index].Split("`t")
    if ($entry.Count -ne 2 -or $entry[0] -cne $recipe[$index].Split("`t")[0] -or [string]::IsNullOrEmpty($entry[1])) {
        throw 'The native part witness does not match the recipe.'
    }
    [ordered]@{ path = "parts/$($entry[0])"; identity = $entry[1]; sha256 = (Get-FileHash -LiteralPath (Join-Path $root "parts/$($entry[0])") -Algorithm SHA256).Hash.ToLowerInvariant() }
})
if (@($parts | ForEach-Object { $_.identity } | Sort-Object -Unique).Count -ne 20 -or
    (Get-ChildItem -LiteralPath (Join-Path $root 'parts') -Filter '*.ipt' -File).Count -ne 20) { throw 'Native part inventory or identity mismatch.' }
$culture = [Globalization.CultureInfo]::InvariantCulture
$result = [ordered]@{
    status = 'ok'; build = $app.SoftwareVersion.BuildIdentifier; parts = $parts
    method = if ($prototype) { 'native_owned_prototypes' } else { 'native_sketch_extrude_through_cut' }
    build_ms_in_process = [double]::Parse($observations[20].Split("`t")[1], $culture)
    reopen_verify_ms_in_process = [double]::Parse($observations[21].Split("`t")[1], $culture)
    ilogic_invocation_ms = $timer.Elapsed.TotalMilliseconds
    editable_bore_verified_after_reopen = 5
}
$json = $result | ConvertTo-Json -Depth 6
[IO.File]::WriteAllText((Join-Path $root 'pilot.json'), $json + "`r`n", $encoding)
$json

[CmdletBinding()]
param(
    [ValidateSet('probe', 'build-plate', 'run-plate', 'serve-plate')]
    [string]$Action = 'probe',
    [string]$Fixture,
    [ValidateRange(1, 600)]
    [int]$Holes = 150,
    [ValidateRange(1, 10000)]
    [int]$Trials = 60,
    [string]$ReportFile,
    [switch]$AttachOnly,
    [switch]$SkipWarmup,
    [switch]$HideDocument
)

# Run from an ordinary, activated Autodesk Inventor desktop session with:
# powershell.exe -NoProfile -Sta -File .\phase4\inventor_adapter.ps1 -Action probe
#   -Action build-plate -Fixture <new .ipt> -Holes 150
#   -Action run-plate -Fixture <baseline .ipt> -Holes 150 -Trials 60
#   -Action serve-plate -Fixture <baseline .ipt> -Holes 150 -AttachOnly -HideDocument
# The script opens only its own documents and never changes licensing.

$ErrorActionPreference = 'Stop'
$adapterVersion = 'opus-inventor-native-plate-v1'

# Inventor API enums, not locale-specific UI strings.
$PartDocument = 12290
$Join = 20481
$Cut = 20482
$Positive = 20993
$Horizontal = 19201
$Vertical = 19202
$FullyConstrained = 51713
$Cylinder = 5891
$CircularCurves = @(5124, 5125)
$VeryHighMassAccuracy = 24580

function Open-InventorSession {
    try {
        $active = [Runtime.InteropServices.Marshal]::GetActiveObject('Inventor.Application')
    } catch {
        $active = $null
    }
    if ($null -ne $active) {
        return @{ app = $active; attachment = 'active_running_object' }
    }
    if ($AttachOnly) {
        throw [InvalidOperationException]::new('No active licensed Inventor COM object was found in this desktop session.')
    }
    $active = New-Object -ComObject Inventor.Application
    return @{ app = $active; attachment = 'local_com_class_factory' }
}

function Get-InventorMetadata($App) {
    $version = $App.SoftwareVersion
    $license = $App.LicenseManager
    return [ordered]@{
        display_name = $version.DisplayName
        display_version = $version.DisplayVersion
        major = $version.Major
        minor = $version.Minor
        build = $version.BuildIdentifier
        product_edition = $version.ProductEdition
        license_model = [string]$license.LicenseModel
        license_usage = [string]$license.LicenseUsage
        visible = [bool]$App.Visible
        ready = [bool]$App.Ready
        documents_open_before = [int]$App.Documents.Count
        api = 'Inventor.Application COM desktop'
        windows = [Environment]::OSVersion.VersionString
        shell = $PSVersionTable.PSVersion.ToString()
        apartment = [Threading.Thread]::CurrentThread.GetApartmentState().ToString()
        stopwatch_frequency_hz = [Diagnostics.Stopwatch]::Frequency
    }
}

function Initialize-PrivateMemorySampler {
    if ('OpusInventor.PrivateMemorySampler' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Threading;
using Microsoft.Win32.SafeHandles;

namespace OpusInventor {
    public sealed class PrivateMemorySampler : IDisposable {
        [DllImport("user32.dll")]
        private static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);

        [DllImport("kernel32.dll")]
        private static extern SafeProcessHandle OpenProcess(uint access, bool inherit, uint processId);

        [DllImport("psapi.dll")]
        private static extern bool GetProcessMemoryInfo(SafeProcessHandle process, ref MemoryCounters counters, uint size);

        [StructLayout(LayoutKind.Sequential)]
        private struct MemoryCounters {
            public uint Size;
            public uint PageFaults;
            public UIntPtr PeakWorkingSet;
            public UIntPtr WorkingSet;
            public UIntPtr QuotaPeakPagedPool;
            public UIntPtr QuotaPagedPool;
            public UIntPtr QuotaPeakNonPagedPool;
            public UIntPtr QuotaNonPagedPool;
            public UIntPtr PagefileUsage;
            public UIntPtr PeakPagefileUsage;
            public UIntPtr PrivateUsage;
        }

        public const int PollIntervalMs = 5;
        public long PeakBytes { get; private set; }
        public int SampleCount { get; private set; }
        public bool Available { get; private set; }
        private const uint QueryLimitedInformation = 0x1000;
        private readonly SafeProcessHandle process;
        private readonly ManualResetEvent finish = new ManualResetEvent(false);
        private Thread polling;

        public PrivateMemorySampler(long window) {
            uint processId;
            if (GetWindowThreadProcessId(new IntPtr(window), out processId) != 0) {
                process = OpenProcess(QueryLimitedInformation, false, processId);
            }
        }

        private void Sample() {
            var counters = new MemoryCounters { Size = (uint)Marshal.SizeOf(typeof(MemoryCounters)) };
            if (!GetProcessMemoryInfo(process, ref counters, counters.Size)) {
                Available = false;
                return;
            }
            PeakBytes = Math.Max(PeakBytes, (long)counters.PrivateUsage.ToUInt64());
            SampleCount += 1;
        }

        public void Begin() {
            PeakBytes = 0;
            SampleCount = 0;
            Available = process != null && !process.IsInvalid;
            if (!Available) return;
            Sample();
            if (!Available) return;
            finish.Reset();
            polling = new Thread(() => {
                while (Available && !finish.WaitOne(PollIntervalMs)) Sample();
            });
            polling.IsBackground = true;
            polling.Start();
        }

        public void End() {
            if (polling == null) return;
            finish.Set();
            polling.Join();
            polling = null;
            if (Available) Sample();
        }

        public void Dispose() {
            End();
            finish.Dispose();
            if (process != null) process.Dispose();
        }
    }
}
'@
}

function Add-Rectangle($Sketch, $Geometry) {
    $segments = $Sketch.SketchLines
    $a = $Geometry.CreatePoint2d(0.0, 0.0)
    $b = $Geometry.CreatePoint2d(120.0, 0.0)
    $c = $Geometry.CreatePoint2d(120.0, 8.0)
    $d = $Geometry.CreatePoint2d(0.0, 8.0)
    $bottom = $segments.AddByTwoPoints($a, $b)
    $right = $segments.AddByTwoPoints($bottom.EndSketchPoint, $c)
    $top = $segments.AddByTwoPoints($right.EndSketchPoint, $d)
    $left = $segments.AddByTwoPoints($top.EndSketchPoint, $bottom.StartSketchPoint)
    $constraints = $Sketch.GeometricConstraints
    [void]$constraints.AddHorizontal($bottom)
    [void]$constraints.AddHorizontal($top)
    [void]$constraints.AddVertical($left)
    [void]$constraints.AddVertical($right)
    [void]$constraints.AddGround($bottom.StartSketchPoint)
    $dimensions = $Sketch.DimensionConstraints
    $width = $dimensions.AddTwoPointDistance($bottom.StartSketchPoint, $bottom.EndSketchPoint,
                                             $Horizontal, $Geometry.CreatePoint2d(60.0, -3.0), $false)
    $width.Parameter.Expression = 'PlateLength'
    $depth = $dimensions.AddTwoPointDistance($right.StartSketchPoint, $right.EndSketchPoint,
                                             $Vertical, $Geometry.CreatePoint2d(123.0, 4.0), $false)
    $depth.Parameter.Expression = '80 mm'
}

function Add-HoleCut($Definition, $Plane, $Geometry, [int]$Index, [int]$Columns) {
    $column = [int][Math]::Floor($Index / 3)
    $row = $Index % 3
    $x = ($column + 0.5) * 120.0 / $Columns
    $y = 2.0 * (1 + $row)
    $sketch = $Definition.Sketches.Add($Plane, $false)
    $sketch.Name = 'Cut profile {0:000}' -f ($Index + 1)
    $origin = $sketch.SketchPoints.Add($Geometry.CreatePoint2d(0.0, 0.0), $false)
    [void]$sketch.GeometricConstraints.AddGround($origin)
    $circle = $sketch.SketchCircles.AddByCenterRadius($Geometry.CreatePoint2d($x, $y), 0.15)
    $dimensions = $sketch.DimensionConstraints
    $dx = $dimensions.AddTwoPointDistance($origin, $circle.CenterSketchPoint, $Horizontal,
                                          $Geometry.CreatePoint2d($x / 2, $y + 0.5), $false)
    $dx.Parameter.Expression = "($($column * 2 + 1) * PlateLength) / $($Columns * 2)"
    $dy = $dimensions.AddTwoPointDistance($origin, $circle.CenterSketchPoint, $Vertical,
                                          $Geometry.CreatePoint2d($x + 0.5, $y / 2), $false)
    $dy.Parameter.Expression = "$([int]($y * 10)) mm"
    $radius = $dimensions.AddRadius($circle, $Geometry.CreatePoint2d($x + 0.4, $y + 0.4), $false)
    $radius.Parameter.Expression = '3 mm / 2'
    $profile = $sketch.Profiles.AddForSolid()
    $extrusions = $Definition.Features.ExtrudeFeatures
    $cutDefinition = $extrusions.CreateExtrudeDefinition($profile, $Cut)
    [void]$cutDefinition.SetThroughAllExtent($Positive)
    $feature = $extrusions.Add($cutDefinition)
    $feature.Name = 'Through cut {0:000}' -f ($Index + 1)
}

function Build-NativePlate($App, [string]$Path, [int]$Count) {
    if (Test-Path -LiteralPath $Path) { throw "Build refuses to replace existing fixture: $Path" }
    if (-not (Test-Path -LiteralPath (Split-Path -Parent $Path) -PathType Container)) {
        throw 'The native fixture output directory must exist.'
    }
    $template = $App.FileManager.GetTemplateFile($PartDocument)
    $doc = $App.Documents.Add($PartDocument, $template, $false)
    try {
        $definition = $doc.ComponentDefinition
        $geometry = $App.TransientGeometry
        [void]$definition.Parameters.UserParameters.AddByExpression('PlateLength', '1200 mm', 'mm')
        $plane = $definition.WorkPlanes.Item(3)
        $sketch = $definition.Sketches.Add($plane, $false)
        $sketch.Name = 'Plate profile'
        Add-Rectangle $sketch $geometry
        $profile = $sketch.Profiles.AddForSolid()
        $extrusions = $definition.Features.ExtrudeFeatures
        $base = $extrusions.CreateExtrudeDefinition($profile, $Join)
        [void]$base.SetDistanceExtent('12 mm', $Positive)
        $baseFeature = $extrusions.Add($base)
        $baseFeature.Name = 'Plate thickness'
        $columns = [int][Math]::Ceiling($Count / 3.0)
        for ($i = 0; $i -lt $Count; $i++) {
            Add-HoleCut $definition $plane $geometry $i $columns
        }
        if (-not $doc.Update2($false)) { throw 'Inventor could not compute the native plate.' }
        $evidence = Measure-Plate $doc $Count
        Assert-Plate $evidence 1200.0 $Count
        $doc.SaveAs($Path, $false)
        return $evidence
    } finally {
        $doc.Close($true)
    }
}

function Measure-Plate($Document, [int]$Count) {
    $definition = $Document.ComponentDefinition
    $bodies = $definition.SurfaceBodies
    $body = $bodies.Item(1)
    if ($bodies.Count -ne 1 -or -not $body.IsSolid) { throw 'A single closed solid body is required.' }
    $bounds = $body.PreciseRangeBox
    $minimum = $bounds.MinPoint
    $maximum = $bounds.MaxPoint
    $cuts = 0
    $extrusions = $definition.Features.ExtrudeFeatures
    for ($index = 1; $index -le $extrusions.Count; $index++) {
        if ($extrusions.Item($index).Definition.Operation -eq $Cut -and -not $extrusions.Item($index).Suppressed) { $cuts++ }
    }
    if ($extrusions.Count -ne $Count + 1) { throw 'The document must contain one native base and one native cut per hole.' }
    $sketches = $definition.Sketches
    if ($sketches.Count -ne $Count + 1) { throw 'Unexpected native sketch count.' }
    for ($index = 1; $index -le $sketches.Count; $index++) {
        if ($sketches.Item($index).ConstraintStatus -ne $FullyConstrained) { throw "Sketch $index is not fully constrained." }
    }

    $holesEvidence = [Collections.Generic.List[object]]::new()
    $faces = $body.Faces
    for ($index = 1; $index -le $faces.Count; $index++) {
        $face = $faces.Item($index)
        if ($face.SurfaceType -ne $Cylinder) { continue }
        $surface = $face.Geometry
        if ([Math]::Abs([Math]::Abs([double]$surface.AxisVector.Z) - 1.0) -gt 1e-9) {
            throw 'A native cut cylinder is not aligned with the intended Z axis.'
        }
        $levels = [Collections.Generic.List[double]]::new()
        $edges = $face.Edges
        for ($edgeIndex = 1; $edgeIndex -le $edges.Count; $edgeIndex++) {
            $edge = $edges.Item($edgeIndex)
            if ($CircularCurves -contains $edge.GeometryType) {
                $levels.Add(10.0 * [double]$edge.Geometry.Center.Z)
            }
        }
        if ($levels.Count -lt 2) { throw 'A through cut does not expose both native trim levels.' }
        $crop = $levels | Measure-Object -Minimum -Maximum
        $holesEvidence.Add(@((10.0 * [double]$surface.BasePoint.X), (10.0 * [double]$surface.BasePoint.Y),
                             (10.0 * [double]$surface.Radius), [double]$crop.Minimum, [double]$crop.Maximum))
    }
    $mass = $definition.MassProperties
    $mass.CacheResultsOnCompute = $false
    $mass.Accuracy = $VeryHighMassAccuracy
    return [ordered]@{
        length_mm = 10.0 * [double]$definition.Parameters.Item('PlateLength').Value
        cut_features = $cuts
        volume_mm3 = 1000.0 * [double]$mass.Volume
        bounds_mm = @((10.0 * [double]$minimum.X), (10.0 * [double]$minimum.Y), (10.0 * [double]$minimum.Z),
                      (10.0 * [double]$maximum.X), (10.0 * [double]$maximum.Y), (10.0 * [double]$maximum.Z))
        holes_mm = $holesEvidence.ToArray()
    }
}

function Assert-Near([double]$Actual, [double]$Expected, [double]$Tolerance, [string]$Field) {
    if ([double]::IsNaN($Actual) -or [double]::IsInfinity($Actual) -or [Math]::Abs($Actual - $Expected) -gt $Tolerance) {
        throw "Analytical check $Field failed (expected $Expected, got $Actual)."
    }
}

function Assert-Plate($Evidence, [double]$Length, [int]$Count) {
    if ($Evidence.cut_features -ne $Count -or $Evidence.holes_mm.Count -ne $Count) {
        throw 'The native hole and B-rep cylinder counts do not match the fixture.'
    }
    Assert-Near $Evidence.length_mm $Length 0.000001 'length'
    $volume = 12.0 * (80.0 * $Length - $Count * [Math]::PI * 1.5 * 1.5)
    Assert-Near $Evidence.volume_mm3 $volume 0.001 'volume'
    $expectedBounds = @(0.0, 0.0, 0.0, $Length, 80.0, 12.0)
    for ($i = 0; $i -lt 6; $i++) { Assert-Near $Evidence.bounds_mm[$i] $expectedBounds[$i] 0.000001 "B-rep bound $i" }
    $columns = [int][Math]::Ceiling($Count / 3.0)
    $pitch = $Length / $columns
    $found = [Collections.Generic.HashSet[int]]::new()
    foreach ($hole in $Evidence.holes_mm) {
        $column = [int][Math]::Round($hole[0] / $pitch - 0.5)
        $row = [int][Math]::Round($hole[1] / 20.0 - 1.0)
        $id = 3 * $column + $row
        if ($row -lt 0 -or $row -ge 3 -or $id -lt 0 -or $id -ge $Count -or -not $found.Add($id)) {
            throw 'The native hole centers do not match the unique fixture rows.'
        }
        Assert-Near $hole[0] (($column + 0.5) * $pitch) 0.000001 "cut $id center X"
        Assert-Near $hole[1] (($row + 1) * 20.0) 0.000001 "cut $id center Y"
        Assert-Near $hole[2] 1.5 0.000001 "cut $id radius"
        Assert-Near $hole[3] 0.0 0.000001 "cut $id lower trim"
        Assert-Near $hole[4] 12.0 0.000001 "cut $id upper trim"
    }
}

function Assert-FixtureClosed($App, [string]$Path) {
    $documents = $App.Documents
    for ($index = 1; $index -le $documents.Count; $index++) {
        if ($documents.Item($index).FullFileName -eq $Path) {
            throw 'The benchmark fixture is already open. Close it without modifying it before this run.'
        }
    }
}

function Invoke-NativePlate($App, [string]$Path, [int]$Count, [int]$Repeat, $Report) {
    Assert-FixtureClosed $App $Path
    $sampleList = [Collections.Generic.List[object]]::new()
    $Report.samples = $sampleList
    Initialize-PrivateMemorySampler
    $sampler = [OpusInventor.PrivateMemorySampler]::new([long]$App.MainFrameHWND)
    $Report.memory_sample_period_ms = [OpusInventor.PrivateMemorySampler]::PollIntervalMs
    $firstIteration = if ($SkipWarmup) { 1 } else { 0 }
    try {
        for ($iteration = $firstIteration; $iteration -le $Repeat; $iteration++) {
            $doc = $App.Documents.Open($Path, -not $HideDocument)
            try {
                if ($doc.RequiresUpdate -or -not $doc.IsModifiable) { throw 'The saved starting fixture is stale or read-only.' }
                $before = Measure-Plate $doc $Count
                Assert-Plate $before 1200.0 $Count
                $parameter = $doc.ComponentDefinition.Parameters.Item('PlateLength')
                $sampler.Begin()
                $timer = [Diagnostics.Stopwatch]::StartNew()
                try {
                    $parameter.Expression = '1201 mm'
                    $ok = $doc.Update2($false)
                } finally {
                    $timer.Stop()
                    $sampler.End()
                }
                if (-not $ok -or $doc.RequiresUpdate) { throw 'Inventor did not reach an up-to-date native model.' }
                $after = Measure-Plate $doc $Count
                Assert-Plate $after 1201.0 $Count
                Assert-Near ($after.volume_mm3 - $before.volume_mm3) 960.0 0.001 'delta volume'
                if ($iteration -eq 0) {
                    $Report.warmup_ms = $timer.Elapsed.TotalMilliseconds
                } else {
                    if ($iteration -eq 1) {
                        $Report.evidence = [ordered]@{ native_parametric = $true; before = $before; after = $after }
                    }
                    $peak = if ($sampler.Available) { $sampler.PeakBytes } else { $null }
                    $sampleList.Add([ordered]@{
                        trial = $iteration
                        exact_ms = $timer.Elapsed.TotalMilliseconds
                        peak_private_bytes = $peak
                        memory_sample_count = $sampler.SampleCount
                        correct = $true
                        observed_volume_mm3 = $after.volume_mm3
                    })
                }
            } finally {
                $doc.Close($true)
            }
        }
    } finally {
        $sampler.Dispose()
    }
    Assert-FixtureClosed $App $Path
    $sorted = @($sampleList | ForEach-Object { $_.exact_ms } | Sort-Object)
    $Report.p95_ms = $sorted[[int][Math]::Ceiling($sorted.Count * 0.95) - 1]
}

function Get-PlateFixtureHash([string]$Path) {
    $hash = [Security.Cryptography.SHA256]::Create()
    try {
        $file = [IO.File]::OpenRead($Path)
        try {
            return [BitConverter]::ToString($hash.ComputeHash($file)).Replace('-', '').ToLowerInvariant()
        } finally {
            $file.Dispose()
        }
    } finally {
        $hash.Dispose()
    }
}

function Start-PlateServer {
    $ProgressPreference = 'SilentlyContinue'
    # Each request is one update of a freshly reopened document.
    $SkipWarmup = $true
    $encoding = [Text.UTF8Encoding]::new($false, $true)
    $reader = [IO.StreamReader]::new([Console]::OpenStandardInput(), $encoding, $false)
    $writer = [IO.StreamWriter]::new([Console]::OpenStandardOutput(), $encoding)
    $writer.AutoFlush = $true
    $app = $null
    $baselineHash = $null
    $baselineRuntime = $null
    try {
        while ($null -ne ($line = $reader.ReadLine())) {
            $request = $line.Trim()
            $report = [ordered]@{
                adapter = $adapterVersion
                action = 'run-plate'
                request = $request
                status = 'failed'
                stage = 'argument validation'
                inventor_measurement = $false
            }
            if ($request -ceq 'quit') {
                $report.action = 'serve-plate'
                $report.status = 'ok'
                $report.stage = 'complete'
                $writer.WriteLine(($report | ConvertTo-Json -Depth 20 -Compress))
                break
            }
            try {
                if ($request -cnotmatch '^(warm|measure)$') { throw 'Expected warm, measure, or quit.' }
                if ([string]::IsNullOrWhiteSpace($Fixture) -or [IO.Path]::GetExtension($Fixture) -ne '.ipt') {
                    throw 'A native Inventor .ipt path is required.'
                }
                $path = [IO.Path]::GetFullPath($Fixture)
                if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw 'The prepared native plate fixture does not exist.' }
                $report.fixture = $path
                $report.case_id = "plate-$Holes-early-width"
                $report.cut_count = $Holes
                $report.document_visibility = if ($HideDocument) { 'hidden' } else { 'visible' }
                $report.fixture_sha256 = Get-PlateFixtureHash $path
                if ($null -eq $baselineHash) { $baselineHash = $report.fixture_sha256 }
                if ($report.fixture_sha256 -ne $baselineHash) { throw 'The native fixture changed between requests.' }

                $report.stage = 'COM activation'
                if ($null -eq $app) {
                    $session = Open-InventorSession
                    $app = $session.app
                }
                $report.attachment = $session.attachment
                $report.stage = 'runtime build and license metadata'
                $report.runtime = Get-InventorMetadata $app
                if (-not $report.runtime.ready -or -not $report.runtime.visible) {
                    throw 'An active, ready and visible Inventor desktop session is required.'
                }
                $metadata = $report.runtime | ConvertTo-Json -Depth 5 -Compress
                if ($null -eq $baselineRuntime) { $baselineRuntime = $metadata }
                if ($metadata -cne $baselineRuntime) { throw 'Inventor runtime metadata changed between requests.' }

                $report.stage = 'measure native plate update'
                $report.method = 'Fresh baseline document each trial. Time sets PlateLength expression through Update2(false) return. Geometry checks outside timer.'
                $report.memory_method = 'Sampled Inventor process private bytes immediately before, during and immediately after the exact update. Short peaks between samples may be missed.'
                $priorSilent = $app.SilentOperation
                try {
                    $app.SilentOperation = $true
                    Invoke-NativePlate $app $path $Holes 1 $report
                } finally {
                    $app.SilentOperation = $priorSilent
                }
                if ((Get-PlateFixtureHash $path) -ne $baselineHash) {
                    throw 'The native fixture changed during the request.'
                }
                if ($request -ceq 'warm') { $report.warmup_ms = $report.samples[0].exact_ms }
                $report.inventor_measurement = $true
                $report.status = 'ok'
                $report.stage = 'complete'
            } catch {
                $report.error = $_.Exception.Message
                $report.hresult = '0x{0:X8}' -f $_.Exception.HResult
                if ($_.Exception.InnerException) { $report.inner_error = $_.Exception.InnerException.Message }
                if ($report.stage -in @('COM activation', 'runtime build and license metadata')) { $report.status = 'blocked' }
            }
            $writer.WriteLine(($report | ConvertTo-Json -Depth 20 -Compress))
        }
    } finally {
        $writer.Dispose()
        $reader.Dispose()
    }
}

if ($Action -eq 'serve-plate') {
    Start-PlateServer
    exit 0
}

$report = [ordered]@{
    adapter = $adapterVersion
    action = $Action
    status = 'blocked'
    stage = 'argument validation'
    inventor_measurement = $false
}
$session = $null
$app = $null
$doc = $null
$hadSilent = $false
$previousSilent = $false
$status = 0
try {
    if ($Action -ne 'probe') {
        if ([string]::IsNullOrWhiteSpace($Fixture) -or [IO.Path]::GetExtension($Fixture) -ne '.ipt') {
            throw 'A native Inventor .ipt path is required.'
        }
        $Fixture = [IO.Path]::GetFullPath($Fixture)
        if ($Action -eq 'run-plate' -and -not (Test-Path -LiteralPath $Fixture -PathType Leaf)) {
            throw 'The prepared native plate fixture does not exist.'
        }
        $report.fixture = $Fixture
        $report.case_id = "plate-$Holes-early-width"
        $report.cut_count = $Holes
    }
    $report.stage = 'COM activation'
    $session = Open-InventorSession
    $app = $session.app
    $report.attachment = $session.attachment
    $report.stage = 'runtime build and license metadata'
    $report.runtime = Get-InventorMetadata $app
    if (-not $report.runtime.ready) { throw 'Inventor.Application exists but is not ready for native operations.' }

    if ($Action -eq 'probe') {
        $report.stage = 'native part update capability'
        $file = $app.FileManager.GetTemplateFile($PartDocument)
        $doc = $app.Documents.Add($PartDocument, $file, $false)
        if (-not $doc.Update2($false)) { throw 'Inventor rejected Update2(false) for a native test document.' }
        $report.native_document_update = $true
    } else {
        if ($Action -eq 'run-plate' -and -not $app.Visible) {
            throw 'Run the comparison from an already visible activated Inventor desktop session.'
        }
        $previousSilent = $app.SilentOperation
        $hadSilent = $true
        $app.SilentOperation = $true
        if ($Action -eq 'build-plate') {
            $report.stage = 'build native plate'
            $report.evidence = [ordered]@{ native_parametric = $true; before = (Build-NativePlate $app $Fixture $Holes) }
            $report.fixture_sha256 = (Get-FileHash -LiteralPath $Fixture -Algorithm SHA256).Hash.ToLowerInvariant()
        } else {
            $report.stage = 'measure native plate update'
            $report.fixture_sha256 = (Get-FileHash -LiteralPath $Fixture -Algorithm SHA256).Hash.ToLowerInvariant()
            $report.document_visibility = if ($HideDocument) { 'hidden' } else { 'visible' }
            $report.method = 'Fresh baseline document each trial. Time sets PlateLength expression through Update2(false) return. Geometry checks outside timer.'
            $report.memory_method = 'Sampled Inventor process private bytes immediately before, during and immediately after the exact update. Short peaks between samples may be missed.'
            Invoke-NativePlate $app $Fixture $Holes $Trials $report
            if ((Get-FileHash -LiteralPath $Fixture -Algorithm SHA256).Hash.ToLowerInvariant() -ne $report.fixture_sha256) {
                throw 'The native fixture changed during the run.'
            }
            $report.inventor_measurement = $true
        }
    }
    $report.status = 'ok'
    $report.stage = 'complete'
} catch {
    $report.error = $_.Exception.Message
    $report.hresult = '0x{0:X8}' -f $_.Exception.HResult
    if ($_.Exception.InnerException) { $report.inner_error = $_.Exception.InnerException.Message }
    if ($report.stage -notin @('COM activation', 'runtime build and license metadata', 'native part update capability')) {
        $report.status = 'failed'
    }
    $status = 2
} finally {
    if ($null -ne $doc) { try { $doc.Close($true) } catch {} }
    if ($null -ne $app -and $hadSilent) { try { $app.SilentOperation = $previousSilent } catch {} }
}
$json = $report | ConvertTo-Json -Depth 20
if ($ReportFile) {
    [IO.File]::WriteAllText([IO.Path]::GetFullPath($ReportFile), $json + "`r`n", [Text.UTF8Encoding]::new($false))
}
Write-Output $json
exit $status

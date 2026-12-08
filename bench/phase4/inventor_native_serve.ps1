[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('assembly', 'drawing')]
    [string]$Case,
    [string]$Fixture,
    [ValidateSet('small', 'medium', 'large')]
    [string]$AssemblySize = 'large',
    [ValidateSet('selective', 'promote')]
    [string]$ExpressEdit = 'selective',
    [string]$Drawing,
    [string]$Plan,
    [string]$BoltPart,
    [string]$FixtureAssembly,
    [string]$ExpectedSourceHashesBase64,
    [string]$PinnedBaselineManifest,
    [ValidateSet('document', 'automatic', 'sheets')]
    [string]$UpdateRoute = 'document',
    [switch]$EmitActionClock,
    [switch]$ObserveDrawingWaits,
    [string]$TraceControl,
    [switch]$FullDrawingBaseline,
    [string]$BaselineControl,
    [switch]$RequireRealtimeOff,
    [ValidateRange(1000, 1800000)]
    [int]$TimeoutMs = 180000
)

# Keep the native one-shot adapters authoritative for model operations and evidence.
# Run in Windows PowerShell 5.1 STA. Each warm/measure command runs exactly one trial.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$script:ownedDrawingProcess = $null
if ($FullDrawingBaseline) {
    if ($Case -ne 'drawing' -or $TimeoutMs -ne 1800000 -or $TraceControl -or $ObserveDrawingWaits -or
        -not [IO.Directory]::Exists($BaselineControl)) {
        throw 'Full drawing baseline options require a separate native drawing session and its output directory.'
    }
    . (Join-Path $PSScriptRoot 'inventor_owned_process.ps1')
    . (Join-Path $PSScriptRoot 'inventor_baseline_gate.ps1')
}

function Get-SourceHashes {
    if ($Case -eq 'assembly') {
        if (-not $Fixture) { throw 'Supply the native assembly fixture directory.' }
        $paths = [ordered]@{
            assembly = Join-Path $Fixture 'assembly.iam'
            fixture = Join-Path $Fixture 'fixture.json'
            selected_module = Join-Path $Fixture 'modules/m00000.iam'
            selected_base = Join-Path $Fixture 'parts/base-0000.ipt'
            'selected_rail-1' = Join-Path $Fixture 'parts/rail-0000.ipt'
            'selected_rail-2' = Join-Path $Fixture 'parts/rail-0001.ipt'
            selected_sled = Join-Path $Fixture 'parts/sled-0000.ipt'
            'selected_spacer-1' = Join-Path $Fixture 'parts/spacer-0000.ipt'
            'selected_spacer-2' = Join-Path $Fixture 'parts/spacer-0001.ipt'
            'selected_bolt-1' = Join-Path $Fixture 'parts/bolt-0000.ipt'
            'selected_bolt-2' = Join-Path $Fixture 'parts/bolt-0001.ipt'
            'selected_bolt-3' = Join-Path $Fixture 'parts/bolt-0002.ipt'
            'selected_bolt-4' = Join-Path $Fixture 'parts/bolt-0003.ipt'
        }
    } else {
        if (-not ($Drawing -and $Plan -and $BoltPart -and $FixtureAssembly)) {
            throw 'Supply the native IDW, drawing plan, bolt IPT and drawing-source IAM.'
        }
        $fixtureRoot = [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($FixtureAssembly))
        $paths = [ordered]@{ drawing = $Drawing; plan = $Plan; bolt = $BoltPart; assembly = $FixtureAssembly;
                             fixture = Join-Path $fixtureRoot 'fixture.json';
                             canonical_assembly = Join-Path $fixtureRoot 'assembly.iam';
                             drawing_inventory = Join-Path $fixtureRoot 'state/drawing-inventory.json';
                             drawing_source_binding = Join-Path $fixtureRoot 'state/drawing-source-binding.json' }
        if ($PinnedBaselineManifest) { $paths.pinned_baseline_manifest = $PinnedBaselineManifest }
    }
    $hashes = [ordered]@{}
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        foreach ($name in $paths.Keys) {
            $stream = [IO.File]::OpenRead([IO.Path]::GetFullPath($paths[$name]))
            try {
                $hashes[$name] = [BitConverter]::ToString($hasher.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()
            } finally { $stream.Dispose() }
        }
    } finally { $hasher.Dispose() }
    return $hashes
}

function Get-InventorProcessInstance {
    if ($FullDrawingBaseline) {
        if ($null -eq $ownedDrawingProcess) {
            $script:ownedDrawingProcess = New-OwnedInventorProcess
            $owned = $script:ownedDrawingProcess
            Write-InventorBaselineReceipt $BaselineControl 'owned-session-start.json' ([ordered]@{
                pid = $owned.Pid; hwnd = $owned.Hwnd.ToInt64(); started_utc = $owned.StartTimeUtc.ToString('o')
                existing_process_ids = @($owned.ProtectedProcessIds); session_id = $owned.SessionId
                inventor_version = $owned.DisplayVersion; build = $owned.BuildIdentifier
            })
        }
        $owned = $ownedDrawingProcess
        Assert-OwnedInventorProcess -Owned $owned
        $identity = "$($owned.Pid):$($owned.StartTimeUtc.ToFileTimeUtc())"
        $sha = [Security.Cryptography.SHA256]::Create()
        try { $token = [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($identity))).Replace('-', '').ToLowerInvariant() }
        finally { $sha.Dispose() }
        return @{ pid = $owned.Pid; token = $token; hwnd = $owned.Hwnd }
    }
    $self = [Diagnostics.Process]::GetCurrentProcess()
    $candidates = [Diagnostics.Process]::GetProcessesByName('Inventor')
    try {
        $desktop = @($candidates | Where-Object { $_.SessionId -eq $self.SessionId })
        if ($desktop.Count -ne 1) { throw 'Exactly one Inventor process in this Windows session is required.' }
        $process = $desktop[0]
        $started = $process.StartTime.ToUniversalTime().ToFileTimeUtc()
        $value = [Text.Encoding]::UTF8.GetBytes("$($process.Id):$started")
        $hasher = [Security.Cryptography.SHA256]::Create()
        try {
            $token = [BitConverter]::ToString($hasher.ComputeHash($value)).Replace('-', '').ToLowerInvariant()
        } finally { $hasher.Dispose() }
        return @{ pid = $process.Id; token = $token }
    } finally {
        foreach ($candidate in $candidates) { $candidate.Dispose() }
        $self.Dispose()
    }
}

function New-InventorMemorySampler([int]$InventorId) {
    if (-not ('OpusInventor.NativeAdapterMemory' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Threading;
using Microsoft.Win32.SafeHandles;

namespace OpusInventor {
    public sealed class NativeAdapterMemory : IDisposable {
        [DllImport("kernel32.dll")]
        private static extern SafeProcessHandle OpenProcess(uint access, bool inherit, int processId);

        [DllImport("psapi.dll")]
        private static extern bool GetProcessMemoryInfo(SafeProcessHandle process, ref Counters counters, uint size);

        [StructLayout(LayoutKind.Sequential)]
        private struct Counters {
            public uint Size, PageFaultCount;
            public UIntPtr PeakWorkingSet, WorkingSet, PeakPagedPool, PagedPool;
            public UIntPtr PeakNonPagedPool, NonPagedPool, PagefileUsage, PeakPagefileUsage, PrivateUsage;
        }

        public const int PeriodMs = 50;
        public int Count { get; private set; }
        public ulong Peak { get; private set; }
        public bool Available { get; private set; }
        private readonly SafeProcessHandle process;
        private readonly ManualResetEvent stop = new ManualResetEvent(false);
        private Thread polling;

        public NativeAdapterMemory(int processId) {
            process = OpenProcess(0x1000, false, processId); // PROCESS_QUERY_LIMITED_INFORMATION
        }

        private void Sample() {
            var data = new Counters { Size = (uint)Marshal.SizeOf(typeof(Counters)) };
            Available = GetProcessMemoryInfo(process, ref data, data.Size);
            if (Available) {
                Count++;
                Peak = Math.Max(Peak, data.PrivateUsage.ToUInt64());
            }
        }

        public void Begin() {
            if (process.IsInvalid) return;
            Sample();
            if (!Available) return;
            polling = new Thread(() => {
                while (!stop.WaitOne(PeriodMs) && Available) Sample();
            });
            polling.IsBackground = true;
            polling.Start();
        }

        public void End() {
            if (polling == null) return;
            stop.Set();
            polling.Join();
            polling = null;
            if (Available) Sample();
        }

        public void Dispose() {
            End();
            stop.Dispose();
            process.Dispose();
        }
    }
}
'@
    }
    return [OpusInventor.NativeAdapterMemory]::new($inventorId)
}

function Invoke-NativeTrial([string]$Request, [int]$InventorProcessId) {
    if ($Case -eq 'assembly') {
        if (-not $Fixture) { throw 'Supply the native assembly fixture directory.' }
        $adapter = Join-Path $PSScriptRoot 'inventor_assembly.ps1'
        $arguments = @{
            Action = 'run'; Fixture = $Fixture; Size = $AssemblySize; Trials = 1; SkipWarmup = $true;
            ExpressEdit = $ExpressEdit; ScopedAudit = $true
        }
        if ($Request -ceq 'warm') { $arguments.AuditTopIsolation = $true }
    } else {
        if (-not ($Drawing -and $Plan -and $BoltPart -and $FixtureAssembly)) {
            throw 'Supply the native IDW, drawing plan, bolt IPT and drawing-source IAM.'
        }
        $adapter = Join-Path $PSScriptRoot 'inventor_drawing.ps1'
        $arguments = @{
            Action = 'update'; Drawing = $Drawing; Plan = $Plan; BoltPart = $BoltPart
            FixtureAssembly = $FixtureAssembly; TopAssociation = $true; TimeoutMs = $TimeoutMs
            PairedBaselineCache = $drawingBaselineCache; DiagnosticProcessId = $InventorProcessId
        }
        if ($PinnedBaselineManifest -and $Request -ceq 'warm') {
            $arguments.PinnedBaselineManifest = $PinnedBaselineManifest
        }
        if ($UpdateRoute -ne 'document') { $arguments.UpdateRoute = $UpdateRoute }
        if ($EmitActionClock) { $arguments.EmitActionClock = $true }
        if ($ObserveDrawingWaits) { $arguments.ObserveDrawingWaits = $true }
        if ($TraceControl) { $arguments.TraceControl = $TraceControl }
        if ($FullDrawingBaseline) {
            $arguments.FullDrawingBaseline = $true
            $arguments.BaselineControl = $BaselineControl
            $arguments.RequireRealtimeOff = [bool]$RequireRealtimeOff
            $arguments.BoundDrawingApplication = $script:ownedDrawingProcess.App
        }
        if ($Request -ceq 'warm') { $arguments.IncludeBaselineWitness = $true }
    }
    # Call without dot-sourcing. The drawing adapter can exit with an error while
    # the server remains alive and still returns its native report.
    $global:LASTEXITCODE = 0
    $payload = & $adapter @arguments
    $childExitCode = $LASTEXITCODE
    $json = ($payload -join "`n").Trim()
    if (-not $json.StartsWith('{') -or -not $json.EndsWith('}')) {
        throw 'The native adapter did not produce its expected JSON object.'
    }
    # The trusted child adapter already serializes its receipt. Preserve its JSON
    # exactly apart from layout newlines, avoiding a second copy of drawing vectors.
    return @{ exit_code = $childExitCode; json = $json.Replace("`r", '').Replace("`n", '') }
}

$encoding = [Text.UTF8Encoding]::new($false, $true)
$reader = [IO.StreamReader]::new([Console]::OpenStandardInput(), $encoding, $false)
$writer = [IO.StreamWriter]::new([Console]::OpenStandardOutput(), $encoding)
$sourceIdentity = $null
$processIdentity = $null
$drawingBaselineCache = $null
$drawingBaselineSha = $null
$drawingTopAuditSha = $null
if ($Case -eq 'drawing') { $drawingBaselineCache = [ordered]@{} }
$expectedSources = $null
if ($ExpectedSourceHashesBase64) {
    $expectedSources = $encoding.GetString([Convert]::FromBase64String($ExpectedSourceHashesBase64)) | ConvertFrom-Json
}
try {
    while ($null -ne ($line = $reader.ReadLine())) {
        $request = $line.Trim()
        $envelope = [ordered]@{ request = $request; case = $Case; status = 'failed' }
        $receipt = $null
        try {
            if ($request -ceq 'quit') { $envelope.status = 'ok' }
            elseif ($request -cmatch '^(warm|measure)$') {
                if ([Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') {
                    throw 'Use powershell.exe -NoProfile -Sta with the existing Inventor desktop.'
                }
                if ($Case -eq 'drawing' -and (($request -ceq 'measure') -ne ($null -ne $drawingBaselineSha))) {
                    throw 'The paired drawing session needs one successful warm request before measuring.'
                }
                $envelope.source_sha256 = Get-SourceHashes
                if ($null -ne $expectedSources -and (
                    $envelope.source_sha256.Keys.Count -ne @($expectedSources.PSObject.Properties).Count -or
                    @($envelope.source_sha256.Keys | Where-Object {
                        $envelope.source_sha256[$_] -cne $expectedSources.$_
                    }).Count -ne 0)) {
                    throw 'Native source hashes differ from the paired runner admission hashes.'
                }
                $sourceHash = $envelope.source_sha256 | ConvertTo-Json -Compress
                if ($null -eq $sourceIdentity) { $sourceIdentity = $sourceHash }
                if ($sourceHash -cne $sourceIdentity) { throw 'A prepared native input changed between requests.' }

                $instance = Get-InventorProcessInstance
                $envelope.process_instance = $instance.token
                if ($null -eq $processIdentity) { $processIdentity = $instance.token }
                if ($instance.token -cne $processIdentity) { throw 'The Inventor process changed between requests.' }

                $envelope.memory_scope = 'Inventor process private commit over the entire child adapter invocation, including open, setup, exact update, audit and cleanup.'
                $envelope.memory_sample_count = 0
                $envelope.peak_private_bytes = $null
                $envelope.memory_status = 'unavailable'
                $sampler = New-InventorMemorySampler $instance.pid
                if ($null -ne $sampler) { $envelope.memory_sample_period_ms = [OpusInventor.NativeAdapterMemory]::PeriodMs }
                try {
                    if ($null -ne $sampler) { $sampler.Begin() }
                    $receipt = Invoke-NativeTrial $request $instance.pid
                } finally {
                    if ($null -ne $sampler) {
                        $sampler.End()
                        $envelope.memory_sample_count = $sampler.Count
                        if ($sampler.Count -gt 0) {
                            $envelope.peak_private_bytes = $sampler.Peak
                            $envelope.memory_status = if ($sampler.Available) { 'sampled' } else { 'partial' }
                        }
                        $sampler.Dispose()
                    }
                }
                $envelope.exit_code = $receipt.exit_code
                if ((Get-SourceHashes | ConvertTo-Json -Compress) -cne $sourceIdentity) {
                    throw 'A prepared native input changed during the request.'
                }
                if ((Get-InventorProcessInstance).token -cne $processIdentity) {
                    throw 'The Inventor process changed during the request.'
                }
                if ($Case -eq 'drawing' -and $receipt.exit_code -eq 0) {
                    $cacheSha = $drawingBaselineCache['sha256']
                    if ($cacheSha -isnot [string] -or $cacheSha -cnotmatch '^[0-9a-f]{64}$' -or
                        $drawingBaselineCache['witness'] -isnot [System.Collections.IDictionary] -or
                        ($request -ceq 'measure' -and $cacheSha -cne $drawingBaselineSha)) {
                        throw 'The native drawing baseline cache is absent or changed.'
                    }
                    $topProof = $drawingBaselineCache['witness']['direct_top_inventory']
                    if ($topProof -isnot [System.Collections.IDictionary]) {
                        throw 'The paired baseline lacks the complete native top-link audit.'
                    }
                    $topBytes = $encoding.GetBytes((ConvertTo-Json -InputObject $topProof -Depth 30 -Compress))
                    $hasher = [Security.Cryptography.SHA256]::Create()
                    try {
                        $topAuditSha = [BitConverter]::ToString($hasher.ComputeHash($topBytes)).Replace('-', '').ToLowerInvariant()
                    } finally { $hasher.Dispose() }
                    if ($request -ceq 'measure' -and $topAuditSha -cne $drawingTopAuditSha) {
                        throw 'The complete native top-link audit is absent or changed.'
                    }
                    $drawingBaselineSha = $cacheSha
                    $drawingTopAuditSha = $topAuditSha
                    $envelope.baseline_witness_sha256 = $cacheSha
                    $envelope.warm_native_direct_witness_sha256 = $topAuditSha
                }
                $envelope.status = if ($receipt.exit_code -eq 0) { 'ok' } else { 'native_rejected' }
            } else { throw 'Expected warm, measure, or quit.' }
        } catch {
            $envelope.error = $_.Exception.Message
            $envelope.hresult = '0x{0:X8}' -f $_.Exception.GetBaseException().HResult
        }
        if ($Case -eq 'drawing' -and $request -cmatch '^(warm|measure)$' -and $envelope.status -ne 'ok') {
            $drawingBaselineCache.Clear()
            $drawingBaselineSha = $null
            $drawingTopAuditSha = $null
        }

        $header = $envelope | ConvertTo-Json -Depth 5 -Compress
        if ($null -eq $receipt) { $writer.WriteLine($header) }
        else {
            $writer.Write($header.Substring(0, $header.Length - 1) + ',"report":')
            $writer.Write($receipt.json)
            $writer.WriteLine('}')
        }
        $writer.Flush()
        if ($request -ceq 'quit') { break }
    }
} finally {
    try {
        if ($null -ne $script:ownedDrawingProcess) {
            $owned = $script:ownedDrawingProcess
            try {
                $closed = Close-OwnedInventorProcess -Owned $owned
                Write-InventorBaselineReceipt $BaselineControl 'owned-session-closed.json' ([ordered]@{
                    pid = $owned.Pid; exit_confirmed = $closed.ExitConfirmed; elapsed_ms = $closed.DurationMs
                })
            } catch {
                Write-InventorBaselineReceipt $BaselineControl 'owned-session-close-error.json' ([ordered]@{
                    pid = $owned.Pid; error = $_.Exception.Message
                })
                throw
            } finally { $owned.Process.Dispose() }
        }
    } finally {
        $writer.Dispose()
        $reader.Dispose()
    }
}

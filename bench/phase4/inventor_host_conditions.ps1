<#
.SYNOPSIS
Records the host memory, pagefile and paging rate during an isolated drawing run.
.DESCRIPTION
Run this collector in a separate ordinary-user Windows PowerShell process. It
does not call Inventor, start ETW, or change Windows or Defender settings.
Create StopFile after the drawing run to finish and close the JSONL receipt.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $Output,
    [Parameter(Mandatory)] [string] $ReadyFile,
    [Parameter(Mandatory)] [string] $StopFile,
    [ValidateRange(1, 7200)] [int] $MaxSeconds = 7200,
    [ValidateRange(0, 120)] [int] $DefenderStatusSeconds = 0
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
try {
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    $administratorToken = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
} finally { $identity.Dispose() }
if ($administratorToken) { throw 'The host collector requires an ordinary-user Windows token.' }

$outputPath = [IO.Path]::GetFullPath($Output)
$readyPath = [IO.Path]::GetFullPath($ReadyFile)
$stopPath = [IO.Path]::GetFullPath($StopFile)
$paths = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
foreach ($path in @($outputPath, $readyPath, $stopPath)) {
    if (-not $paths.Add($path) -or [IO.File]::Exists($path) -or [IO.Directory]::Exists($path)) {
        throw "The sampler requires three distinct unused paths. Invalid path: $path"
    }
    if (-not [IO.Directory]::Exists([IO.Path]::GetDirectoryName($path))) {
        throw "The sampler output directory does not exist: $path"
    }
}

if (-not ('Opus.Diagnostics.HostMemorySampler' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;

namespace Opus.Diagnostics
{
    public sealed class HostMemorySampler : IDisposable
    {
        private const uint PdhDoubleNoCap = 0x00008200;
        private IntPtr query;
        private readonly IntPtr pagesInput;
        private readonly uint openStatus;
        private readonly uint addStatus;

        public HostMemorySampler()
        {
            openStatus = PdhOpenQuery(null, UIntPtr.Zero, out query);
            if (openStatus == 0)
                addStatus = PdhAddEnglishCounter(query, "\\Memory\\Pages Input/sec", UIntPtr.Zero, out pagesInput);
        }

        public void Prime()
        {
            if (openStatus == 0 && addStatus == 0) PdhCollectQueryData(query);
        }

        public Reading Read()
        {
            var result = new Reading();
            uint size = (uint)Marshal.SizeOf(typeof(PerformanceInformation));
            PerformanceInformation memory;
            if (GetPerformanceInfo(out memory, size))
            {
                result.PhysicalTotalBytes = ToBytes(memory.PhysicalTotal, memory.PageSize);
                result.PhysicalAvailableBytes = ToBytes(memory.PhysicalAvailable, memory.PageSize);
                result.CommitTotalBytes = ToBytes(memory.CommitTotal, memory.PageSize);
                result.CommitLimitBytes = ToBytes(memory.CommitLimit, memory.PageSize);
            }
            else result.MemoryError = LastError("GetPerformanceInfo");

            ulong total = 0, used = 0;
            int count = 0;
            EnumPageFileCallback collect = delegate(IntPtr context, ref PageFileInformation item, IntPtr path)
            {
                total += item.TotalSize.ToUInt64();
                used += item.TotalInUse.ToUInt64();
                count++;
                return true;
            };
            if (EnumPageFiles(collect, IntPtr.Zero))
            {
                result.PageFileCount = count;
                result.PageFileTotalBytes = checked(total * (ulong)Environment.SystemPageSize);
                result.PageFileUsedBytes = checked(used * (ulong)Environment.SystemPageSize);
                if (total != 0) result.PageFileUsedPercent = used * 100.0 / total;
            }
            else result.PageFileError = LastError("EnumPageFilesW");

            if (openStatus != 0) result.PageInputsError = PdhError("PdhOpenQueryW", openStatus);
            else if (addStatus != 0) result.PageInputsError = PdhError("PdhAddEnglishCounterW", addStatus);
            else
            {
                uint status = PdhCollectQueryData(query);
                if (status != 0) result.PageInputsError = PdhError("PdhCollectQueryData", status);
                else
                {
                    CounterValue counter;
                    status = PdhGetFormattedCounterValue(pagesInput, PdhDoubleNoCap, IntPtr.Zero, out counter);
                    if (status == 0 && counter.Status <= 1 && !Double.IsNaN(counter.Value) &&
                        !Double.IsInfinity(counter.Value) && counter.Value >= 0)
                        result.PageInputsPerSecond = counter.Value;
                    else result.PageInputsError = PdhError("PdhGetFormattedCounterValue", status) +
                        "; counter status 0x" + counter.Status.ToString("X8");
                }
            }
            return result;
        }

        public void Dispose()
        {
            if (query == IntPtr.Zero) return;
            PdhCloseQuery(query);
            query = IntPtr.Zero;
        }

        private static ulong ToBytes(UIntPtr pages, UIntPtr pageSize)
        {
            return checked(pages.ToUInt64() * pageSize.ToUInt64());
        }

        private static string LastError(string operation)
        {
            int status = Marshal.GetLastWin32Error();
            return operation + " 0x" + status.ToString("X8") + ": " + new Win32Exception(status).Message;
        }

        private static string PdhError(string operation, uint status)
        {
            return operation + " 0x" + status.ToString("X8");
        }

        public sealed class Reading
        {
            public ulong? PhysicalTotalBytes;
            public ulong? PhysicalAvailableBytes;
            public ulong? CommitTotalBytes;
            public ulong? CommitLimitBytes;
            public int? PageFileCount;
            public ulong? PageFileTotalBytes;
            public ulong? PageFileUsedBytes;
            public double? PageFileUsedPercent;
            public double? PageInputsPerSecond;
            public string MemoryError;
            public string PageFileError;
            public string PageInputsError;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct PerformanceInformation
        {
            public uint Size;
            public UIntPtr CommitTotal, CommitLimit, CommitPeak, PhysicalTotal, PhysicalAvailable;
            public UIntPtr SystemCache, KernelTotal, KernelPaged, KernelNonpaged, PageSize;
            public uint HandleCount, ProcessCount, ThreadCount;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct PageFileInformation
        {
            public uint Size, Reserved;
            public UIntPtr TotalSize, TotalInUse, PeakUsage;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct CounterValue
        {
            public uint Status;
            public double Value;
        }

        [UnmanagedFunctionPointer(CallingConvention.Winapi)]
        private delegate bool EnumPageFileCallback(IntPtr context, ref PageFileInformation item, IntPtr path);

        [DllImport("psapi.dll", SetLastError = true)]
        private static extern bool GetPerformanceInfo(out PerformanceInformation data, uint size);

        [DllImport("psapi.dll", EntryPoint = "EnumPageFilesW", SetLastError = true)]
        private static extern bool EnumPageFiles(EnumPageFileCallback callback, IntPtr context);

        [DllImport("pdh.dll", EntryPoint = "PdhOpenQueryW", CharSet = CharSet.Unicode)]
        private static extern uint PdhOpenQuery(string source, UIntPtr userData, out IntPtr handle);

        [DllImport("pdh.dll", EntryPoint = "PdhAddEnglishCounterW", CharSet = CharSet.Unicode)]
        private static extern uint PdhAddEnglishCounter(IntPtr handle, string path, UIntPtr userData, out IntPtr counter);

        [DllImport("pdh.dll")]
        private static extern uint PdhCollectQueryData(IntPtr handle);

        [DllImport("pdh.dll")]
        private static extern uint PdhGetFormattedCounterValue(IntPtr counter, uint format, IntPtr type, out CounterValue value);

        [DllImport("pdh.dll")]
        private static extern uint PdhCloseQuery(IntPtr handle);
    }
}
'@
}

function Read-Defender([string] $Command, [string[]] $PropertyNames) {
    $result = [ordered]@{ checked_utc = [DateTime]::UtcNow.ToString('o'); source = $Command }
    try {
        $settings = & $Command -ErrorAction Stop
        if ($null -eq $settings) { throw "$Command returned no result." }
        $values = [ordered]@{}
        $unavailableProperties = @()
        foreach ($name in $PropertyNames) {
            $property = $settings.PSObject.Properties[$name]
            if ($null -eq $property) { $unavailableProperties += $name }
            else { $values[$name] = $property.Value }
        }
        $result.available = $values.Count -gt 0
        $result.values = $values
        $result.unavailable_properties = $unavailableProperties
    } catch {
        $result.available = $false
        $result.error = [ordered]@{
            id = $_.FullyQualifiedErrorId; message = $_.Exception.Message
            hresult = '0x{0:X8}' -f $_.Exception.HResult
            exception_type = $_.Exception.GetType().FullName
        }
    }
    return $result
}

function Read-DefenderExclusions {
    $result = Read-Defender 'Get-MpPreference' @('ExclusionPath', 'ExclusionProcess', 'ExclusionExtension', 'ExclusionIpAddress')
    if (-not $result.available) { return $result }
    foreach ($name in @($result.values.Keys)) {
        foreach ($entry in @($result.values[$name])) {
            if ($entry -is [string] -and $entry -like 'N/A: *') {
                $result.unavailable_properties += $name
                $result.values.Remove($name)
                if (-not $result.Contains('unavailable_reason')) { $result.unavailable_reason = [ordered]@{} }
                $result.unavailable_reason[$name] = $entry
                break
            }
        }
    }
    $result.available = $result.values.Count -gt 0
    return $result
}

function Write-Record($Record) {
    $writer.WriteLine((ConvertTo-Json -InputObject $Record -Depth 8 -Compress))
    $writer.Flush()
}

$encoding = [Text.UTF8Encoding]::new($false)
$stream = [IO.File]::Open($outputPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::Read)
$writer = [IO.StreamWriter]::new($stream, $encoding)
$sampler = $null
try {
    $defenderStatus = Read-Defender 'Get-MpComputerStatus' @('AMRunningMode', 'AntivirusEnabled', 'RealTimeProtectionEnabled')
    $defenderExclusions = Read-DefenderExclusions
    $frequency = [Diagnostics.Stopwatch]::Frequency
    Write-Record ([ordered]@{
        type = 'metadata'; schema = 'opus.inventor.host-conditions.v1'; collector_pid = $PID
        windows_administrator_token = $administratorToken
        started_utc = [DateTime]::UtcNow.ToString('o'); interval_ms = 1000; qpc_frequency = $frequency
        max_seconds = $MaxSeconds; defender_status_interval_s = $DefenderStatusSeconds
        sources = [ordered]@{ memory = 'GetPerformanceInfo'; page_file = 'EnumPageFilesW'; page_inputs = '\Memory\Pages Input/sec' }
        defender_status = $defenderStatus; defender_exclusions = $defenderExclusions
        defender_scope = 'Only values visible to the caller of the listed read-only cmdlets'
    })

    $sampler = [Opus.Diagnostics.HostMemorySampler]::new()
    $sampler.Prime()
    $start = [Diagnostics.Stopwatch]::GetTimestamp()
    $index = 1
    $samples = 0
    $nextDefenderSecond = $DefenderStatusSeconds
    while ($index -le $MaxSeconds -and -not [IO.File]::Exists($stopPath)) {
        $target = $start + $index * $frequency
        $sampleQpc = [Diagnostics.Stopwatch]::GetTimestamp()
        if ($sampleQpc -lt $target) {
            $sleepMs = [int][Math]::Max(1, [Math]::Min(100, ($target - $sampleQpc) * 1000.0 / $frequency))
            [Threading.Thread]::Sleep($sleepMs)
            continue
        }
        $utc = [DateTime]::UtcNow.ToString('o')
        $memory = $sampler.Read()
        $endQpc = [Diagnostics.Stopwatch]::GetTimestamp()
        Write-Record ([ordered]@{
            type = 'sample'; sample_index = $samples; scheduled_second = $index; utc = $utc
            qpc = $sampleQpc; acquisition_end_qpc = $endQpc; schedule_delay_ms = ($sampleQpc - $target) * 1000.0 / $frequency
            physical_total_bytes = $memory.PhysicalTotalBytes; physical_available_bytes = $memory.PhysicalAvailableBytes
            commit_total_bytes = $memory.CommitTotalBytes; commit_limit_bytes = $memory.CommitLimitBytes
            page_file_count = $memory.PageFileCount; page_file_capacity_bytes = $memory.PageFileTotalBytes
            page_file_used_bytes = $memory.PageFileUsedBytes; page_file_used_percent = $memory.PageFileUsedPercent
            page_inputs_per_second = $memory.PageInputsPerSecond
            errors = [ordered]@{ memory = $memory.MemoryError; page_file = $memory.PageFileError; page_inputs = $memory.PageInputsError }
        })
        if ($samples -eq 0) {
            $readyStream = [IO.File]::Open($readyPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::Read)
            try {
                $readyBytes = $encoding.GetBytes((ConvertTo-Json -Compress -InputObject @{
                    collector_pid = $PID; sample_qpc = $sampleQpc; qpc_frequency = $frequency
                }))
                $readyStream.Write($readyBytes, 0, $readyBytes.Length)
            } finally { $readyStream.Dispose() }
        }
        $samples++
        if ($DefenderStatusSeconds -gt 0 -and $index -ge $nextDefenderSecond) {
            $defenderNow = Read-Defender 'Get-MpComputerStatus' @('AMRunningMode', 'AntivirusEnabled', 'RealTimeProtectionEnabled')
            Write-Record ([ordered]@{
                type = 'defender_status'; qpc = [Diagnostics.Stopwatch]::GetTimestamp(); status = $defenderNow
            })
            $nextDefenderSecond = $index + $DefenderStatusSeconds
        }
        # Skip missed deadlines. Do not invent rapid follow-up samples at past times.
        $elapsedSeconds = ([Diagnostics.Stopwatch]::GetTimestamp() - $start) / [double]$frequency
        $index = [int][Math]::Max($index + 1, [Math]::Floor($elapsedSeconds) + 1)
    }
    $reason = if ([IO.File]::Exists($stopPath)) { 'stop_file' } else { 'maximum_duration' }
    Write-Record ([ordered]@{
        type = 'end'; reason = $reason; sample_count = $samples
        utc = [DateTime]::UtcNow.ToString('o'); qpc = [Diagnostics.Stopwatch]::GetTimestamp()
    })
} finally {
    if ($null -ne $sampler) { $sampler.Dispose() }
    $writer.Dispose()
}

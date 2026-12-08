using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;
using Microsoft.Win32.SafeHandles;

namespace Opus
{
    // Sample observable Windows counters without calling Inventor or its COM apartment.
    public sealed class InventorWaitSampler : IDisposable
    {
        private readonly Process process;
        private readonly ProcessHandle processHandle;
        private readonly int intervalMs;
        private readonly HashSet<int> watchedIds;
        private readonly ManualResetEvent stopping = new ManualResetEvent(false);
        private readonly Thread collector;
        private readonly List<Snapshot> snapshots = new List<Snapshot>();
        private readonly object stopLock = new object();
        private readonly long startTimestamp = Stopwatch.GetTimestamp();
        private long stopTimestamp;
        private string collectorError;
        private Report report;

        private InventorWaitSampler(int processId, int intervalMs, int[] watchedThreadIds)
        {
            if (intervalMs < 100 || intervalMs > 10000)
                throw new ArgumentOutOfRangeException("intervalMs", "Use an interval of 100 to 10000 ms.");
            ProcessId = processId;
            this.intervalMs = intervalMs;
            watchedIds = new HashSet<int>(watchedThreadIds ?? new int[0]);
            process = Process.GetProcessById(processId);
            processHandle = OpenProcess(0x1000, false, processId); // PROCESS_QUERY_LIMITED_INFORMATION
            if (processHandle.IsInvalid)
            {
                int error = Marshal.GetLastWin32Error();
                processHandle.Dispose();
                process.Dispose();
                stopping.Dispose();
                throw new Win32Exception(error, "Inventor process counters are unavailable.");
            }
            RecordSample();
            collector = new Thread(Collect);
            collector.Name = "Opus Inventor counter sampling";
            collector.IsBackground = true;
            collector.Start();
        }

        public int ProcessId { get; private set; }

        public static InventorWaitSampler Start(int processId, int intervalMs)
        {
            return Start(processId, intervalMs, null);
        }

        public static InventorWaitSampler Start(int processId, int intervalMs, int[] watchedThreadIds)
        {
            return new InventorWaitSampler(processId, intervalMs, watchedThreadIds);
        }

        public Report Stop()
        {
            lock (stopLock)
            {
                if (report != null) return report;
                RequestStop();
                bool joined = collector.Join(1000);
                Snapshot[] captured;
                lock (snapshots) captured = snapshots.ToArray();
                report = Summarize(captured, joined);
                if (joined) stopping.Dispose();
                return report;
            }
        }

        public void RequestStop()
        {
            lock (stopLock)
            {
                if (stopTimestamp != 0) return;
                stopTimestamp = Stopwatch.GetTimestamp();
                stopping.Set();
            }
        }

        public void Dispose()
        {
            Stop();
        }

        private void Collect()
        {
            try
            {
                while (!stopping.WaitOne(intervalMs)) RecordSample();
                RecordSample();
            }
            catch (Exception error)
            {
                collectorError = error.GetType().Name + ": " + error.Message;
            }
            finally
            {
                processHandle.Dispose();
                process.Dispose();
            }
        }

        private void RecordSample()
        {
            double elapsed = ElapsedMs();
            var sample = new Sample { ElapsedMs = elapsed };
            long created, exited, kernel, user;
            if (GetProcessTimes(processHandle, out created, out exited, out kernel, out user))
            {
                sample.UserCpuMs = user / 10000.0;
                sample.KernelCpuMs = kernel / 10000.0;
            }
            else sample.ProcessTimeError = Marshal.GetLastWin32Error();
            IoCounters counters;
            if (GetProcessIoCounters(processHandle, out counters)) sample.Io = counters;
            else sample.ProcessIoError = Marshal.GetLastWin32Error();
            var memory = new MemoryCounters { Size = (uint)Marshal.SizeOf(typeof(MemoryCounters)) };
            if (GetProcessMemoryInfo(processHandle, ref memory, memory.Size))
            {
                sample.PageFaults = memory.PageFaultCount;
                sample.WorkingSetBytes = memory.WorkingSetSize.ToUInt64();
            }
            else sample.ProcessMemoryError = Marshal.GetLastWin32Error();

            var threads = new Dictionary<int, ThreadObservation>();
            try
            {
                process.Refresh();
                foreach (ProcessThread thread in process.Threads)
                {
                    using (thread)
                    {
                        ThreadObservation observed = ReadThread(thread);
                        threads[observed.Id] = observed;
                        Count(sample.ThreadStates, observed.State);
                        if (observed.WaitReason != null) Count(sample.WaitReasons, observed.WaitReason);
                        if (!observed.CpuMs.HasValue) sample.ThreadCpuReadFailures++;
                    }
                }
            }
            catch (InvalidOperationException error) { sample.ThreadError = error.Message; }
            catch (Win32Exception error) { sample.ThreadError = error.Message; }
            sample.CaptureMs = ElapsedMs() - elapsed;
            lock (snapshots) snapshots.Add(new Snapshot { Sample = sample, Threads = threads });
        }

        private double ElapsedMs()
        {
            return (Stopwatch.GetTimestamp() - startTimestamp) * 1000.0 / Stopwatch.Frequency;
        }

        private static ThreadObservation ReadThread(ProcessThread thread)
        {
            System.Diagnostics.ThreadState state = thread.ThreadState;
            var observed = new ThreadObservation { Id = thread.Id, State = state.ToString() };
            if (state == System.Diagnostics.ThreadState.Wait)
            {
                try { observed.WaitReason = thread.WaitReason.ToString(); }
                catch (InvalidOperationException) { observed.WaitReason = "Unavailable"; }
            }
            try { observed.CpuMs = thread.TotalProcessorTime.TotalMilliseconds; }
            catch (InvalidOperationException) { }
            catch (Win32Exception) { }
            return observed;
        }

        private Report Summarize(Snapshot[] captured, bool joined)
        {
            var activity = new Dictionary<int, ThreadActivity>();
            var previous = new Dictionary<int, ThreadObservation>();
            foreach (Snapshot snapshot in captured)
            {
                foreach (ThreadObservation thread in snapshot.Threads.Values)
                {
                    ThreadActivity count;
                    if (!activity.TryGetValue(thread.Id, out count))
                    {
                        count = new ThreadActivity { Id = thread.Id };
                        activity.Add(thread.Id, count);
                    }
                    Count(count.States, thread.State);
                    if (thread.WaitReason != null) Count(count.WaitReasons, thread.WaitReason);
                    ThreadObservation before;
                    if (previous.TryGetValue(thread.Id, out before))
                    {
                        double? elapsed = thread.CpuMs - before.CpuMs;
                        if (elapsed.HasValue && elapsed.Value >= 0)
                        {
                            thread.CpuDeltaMs = elapsed.Value;
                            count.ObservedCpuMs += elapsed.Value;
                            count.CpuIntervals++;
                        }
                    }
                }
                previous = snapshot.Threads;
            }

            ThreadActivity[] selected = activity.Values.OrderByDescending(row => row.ObservedCpuMs)
                .ThenBy(row => row.Id).Take(8).Concat(activity.Values.Where(row => watchedIds.Contains(row.Id)))
                .Distinct().OrderByDescending(row => row.ObservedCpuMs).ThenBy(row => row.Id).ToArray();
            Sample first = captured[0].Sample;
            foreach (Snapshot snapshot in captured)
            {
                Sample sample = snapshot.Sample;
                sample.UserCpuDeltaMs = sample.UserCpuMs - first.UserCpuMs;
                sample.KernelCpuDeltaMs = sample.KernelCpuMs - first.KernelCpuMs;
                sample.PageFaultDelta = Difference(sample.PageFaults, first.PageFaults);
                sample.IoDelta = IoCounters.Difference(sample.Io, first.Io);
                sample.SelectedThreads = selected.Where(thread => snapshot.Threads.ContainsKey(thread.Id))
                    .Select(thread => snapshot.Threads[thread.Id]).ToArray();
            }
            Sample last = captured[captured.Length - 1].Sample;
            return new Report
            {
                ProcessId = ProcessId,
                IntervalMs = intervalMs,
                WindowMs = (stopTimestamp - startTimestamp) * 1000.0 / Stopwatch.Frequency,
                StartTimestamp = startTimestamp,
                StopTimestamp = stopTimestamp,
                TimestampFrequency = Stopwatch.Frequency,
                CollectorJoined = joined,
                CollectorError = collectorError,
                DistinctThreadIds = activity.Count,
                UserCpuDeltaMs = last.UserCpuDeltaMs,
                KernelCpuDeltaMs = last.KernelCpuDeltaMs,
                PageFaultDelta = last.PageFaultDelta,
                WorkingSetStartBytes = first.WorkingSetBytes,
                WorkingSetEndBytes = last.WorkingSetBytes,
                WorkingSetPeakSampleBytes = captured.Max(snapshot => snapshot.Sample.WorkingSetBytes),
                IoDelta = last.IoDelta,
                CaptureMaxMs = captured.Max(snapshot => snapshot.Sample.CaptureMs),
                WatchedThreadIds = watchedIds.OrderBy(id => id).ToArray(),
                SelectedThreads = selected,
                Samples = captured.Select(snapshot => snapshot.Sample).ToArray()
            };
        }

        private static ulong? Difference(ulong? later, ulong? earlier)
        {
            return later.HasValue && earlier.HasValue && later.Value >= earlier.Value
                ? (ulong?)(later.Value - earlier.Value) : null;
        }

        private static void Count(Dictionary<string, int> counts, string key)
        {
            int current;
            counts.TryGetValue(key, out current);
            counts[key] = current + 1;
        }

        private sealed class Snapshot
        {
            public Sample Sample;
            public Dictionary<int, ThreadObservation> Threads;
        }

        public sealed class Report
        {
            public int ProcessId, IntervalMs, DistinctThreadIds;
            public bool CollectorJoined;
            public string CollectorError;
            public double WindowMs, CaptureMaxMs;
            public double? UserCpuDeltaMs, KernelCpuDeltaMs;
            public long StartTimestamp, StopTimestamp, TimestampFrequency;
            public ulong? PageFaultDelta, WorkingSetStartBytes, WorkingSetEndBytes, WorkingSetPeakSampleBytes;
            public IoCounters? IoDelta;
            public int[] WatchedThreadIds;
            public ThreadActivity[] SelectedThreads;
            public Sample[] Samples;
        }

        public sealed class Sample
        {
            public double ElapsedMs, CaptureMs;
            public double? UserCpuMs, KernelCpuMs, UserCpuDeltaMs, KernelCpuDeltaMs;
            public ulong? PageFaults, PageFaultDelta, WorkingSetBytes;
            public int? ProcessTimeError, ProcessIoError, ProcessMemoryError;
            public int ThreadCpuReadFailures;
            public string ThreadError;
            public IoCounters? Io, IoDelta;
            public readonly Dictionary<string, int> ThreadStates = new Dictionary<string, int>();
            public readonly Dictionary<string, int> WaitReasons = new Dictionary<string, int>();
            public ThreadObservation[] SelectedThreads;
        }

        public sealed class ThreadObservation
        {
            public int Id;
            public string State, WaitReason;
            public double? CpuMs, CpuDeltaMs;
        }

        public sealed class ThreadActivity
        {
            public int Id, CpuIntervals;
            public double ObservedCpuMs;
            public readonly Dictionary<string, int> States = new Dictionary<string, int>();
            public readonly Dictionary<string, int> WaitReasons = new Dictionary<string, int>();
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct IoCounters
        {
            public ulong ReadOperations, WriteOperations, OtherOperations, ReadBytes, WriteBytes, OtherBytes;

            internal static IoCounters? Difference(IoCounters? later, IoCounters? earlier)
            {
                if (!later.HasValue || !earlier.HasValue) return null;
                IoCounters a = later.Value, b = earlier.Value;
                if (a.ReadOperations < b.ReadOperations || a.WriteOperations < b.WriteOperations ||
                    a.OtherOperations < b.OtherOperations || a.ReadBytes < b.ReadBytes ||
                    a.WriteBytes < b.WriteBytes || a.OtherBytes < b.OtherBytes) return null;
                return new IoCounters
                {
                    ReadOperations = a.ReadOperations - b.ReadOperations,
                    WriteOperations = a.WriteOperations - b.WriteOperations,
                    OtherOperations = a.OtherOperations - b.OtherOperations,
                    ReadBytes = a.ReadBytes - b.ReadBytes,
                    WriteBytes = a.WriteBytes - b.WriteBytes,
                    OtherBytes = a.OtherBytes - b.OtherBytes
                };
            }
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct MemoryCounters
        {
            public uint Size, PageFaultCount;
            public UIntPtr PeakWorkingSetSize, WorkingSetSize, QuotaPeakPagedPoolUsage, QuotaPagedPoolUsage;
            public UIntPtr QuotaPeakNonPagedPoolUsage, QuotaNonPagedPoolUsage, PagefileUsage, PeakPagefileUsage;
        }

        private sealed class ProcessHandle : SafeHandleZeroOrMinusOneIsInvalid
        {
            private ProcessHandle() : base(true) { }
            protected override bool ReleaseHandle() { return CloseHandle(handle); }
        }

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern ProcessHandle OpenProcess(uint desiredAccess, bool inheritHandle, int processId);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool CloseHandle(IntPtr handle);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetProcessTimes(ProcessHandle process, out long created, out long exited, out long kernel, out long user);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetProcessIoCounters(ProcessHandle process, out IoCounters counters);
        [DllImport("psapi.dll", SetLastError = true)]
        private static extern bool GetProcessMemoryInfo(ProcessHandle process, ref MemoryCounters counters, uint size);
    }
}

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;

namespace OpusInventor
{
    public sealed class WaitChainNode
    {
        public string ObjectType { get; internal set; }
        public string ObjectStatus { get; internal set; }
        public uint? ProcessId { get; internal set; }
        public uint? ThreadId { get; internal set; }
    }

    public sealed class WaitChainSample
    {
        public int ThreadId { get; internal set; }
        public string Status { get; internal set; }
        public int Win32Error { get; internal set; }
        public bool IsCycle { get; internal set; }
        public WaitChainNode[] Nodes { get; internal set; }
    }

    public static class WaitChain
    {
        private const int MaxNodes = 16;
        private const uint AsyncOpen = 1;
        private const uint OutOfProcess = 1;
        private const uint OutOfProcessCom = 2;
        private const uint OutOfProcessCriticalSection = 4;
        private const int IoPending = 997;
        private static readonly Lazy<bool> ComSupport = new Lazy<bool>(RegisterComCallbacks);
        private static readonly int NodeSize = Marshal.SizeOf(typeof(NativeNodeLayout));
        private static readonly byte[] EmptyNativeBuffer = new byte[8 + MaxNodes * NodeSize];

        private enum ObjectType
        {
            CriticalSection = 1, SendMessage, Mutex, Alpc, Com, ThreadWait,
            ProcessWait, Thread, ComActivation, Unknown, SocketIo, SmbIo
        }

        private enum ObjectStatus
        {
            NoAccess = 1, Running, Blocked, PidOnly, PidOnlyRpcss,
            Owned, NotOwned, Abandoned, Unknown, Error
        }

        // The larger of WAITCHAIN_NODE_INFO's union members determines the stride.
        // Only the two enum values and thread identity are read from native memory.
        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        private struct NativeNodeLayout
        {
            public int Type;
            public int Status;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)]
            public string LockName;
            public long LockTimeout;
            public int LockAlertable;
        }

        [UnmanagedFunctionPointer(CallingConvention.Winapi)]
        private delegate void ChainCallback(IntPtr session, IntPtr context, int status,
            IntPtr count, IntPtr nodes, IntPtr isCycle);

        [DllImport("advapi32.dll", SetLastError = true)]
        private static extern IntPtr OpenThreadWaitChainSession(uint flags, ChainCallback callback);

        [DllImport("advapi32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool GetThreadWaitChain(IntPtr session, IntPtr context, uint flags,
            uint threadId, IntPtr count, IntPtr nodes, IntPtr isCycle);

        [DllImport("advapi32.dll")]
        private static extern void CloseThreadWaitChainSession(IntPtr session);

        [DllImport("advapi32.dll")]
        private static extern void RegisterWaitChainCOMCallback(IntPtr callState, IntPtr activationState);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
        private static extern IntPtr LoadLibrary(string path);

        [DllImport("kernel32.dll", CharSet = CharSet.Ansi, ExactSpelling = true)]
        private static extern IntPtr GetProcAddress(IntPtr module, string symbol);

        [DllImport("kernel32.dll")]
        private static extern uint GetCurrentThreadId();

        [DllImport("user32.dll")]
        private static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);

        public static int GetCallingThreadId()
        {
            return checked((int)GetCurrentThreadId());
        }

        public static int GetWindowThreadId(long windowHandle, int expectedProcessId)
        {
            uint processId;
            uint threadId = GetWindowThreadProcessId(new IntPtr(windowHandle), out processId);
            return processId == expectedProcessId ? checked((int)threadId) : 0;
        }

        public static bool Initialize()
        {
            return ComSupport.Value;
        }

        private static bool RegisterComCallbacks()
        {
            // WCT requires the callback addresses to remain valid for the host lifetime.
            IntPtr module = LoadLibrary(Path.Combine(Environment.SystemDirectory, "ole32.dll"));
            if (module == IntPtr.Zero)
                return false;
            IntPtr callState = GetProcAddress(module, "CoGetCallState");
            IntPtr activationState = GetProcAddress(module, "CoGetActivationState");
            if (callState == IntPtr.Zero || activationState == IntPtr.Zero)
                return false;
            RegisterWaitChainCOMCallback(callState, activationState);
            return true;
        }

        public static WaitChainSample Capture(int threadId, int timeoutMilliseconds)
        {
            if (threadId <= 0 || timeoutMilliseconds <= 0)
                throw new ArgumentOutOfRangeException(threadId <= 0 ? "threadId" : "timeoutMilliseconds");

            uint flags = OutOfProcess | OutOfProcessCriticalSection;
            if (Initialize())
                flags |= OutOfProcessCom;

            using (var finished = new ManualResetEvent(false))
            {
                WaitChainSample captured = null;
                ChainCallback callback = (session, context, status, count, nodes, isCycle) =>
                {
                    try
                    {
                        captured = Decode(threadId, status, count, nodes, isCycle);
                    }
                    catch (Exception)
                    {
                        captured = Empty(threadId, "decode_error", status);
                    }
                    finally
                    {
                        finished.Set();
                    }
                };
                IntPtr handle = OpenThreadWaitChainSession(AsyncOpen, callback);
                if (handle == IntPtr.Zero)
                    return Empty(threadId, "native_error", Marshal.GetLastWin32Error());

                IntPtr buffer = IntPtr.Zero;
                try
                {
                    buffer = Marshal.AllocHGlobal(EmptyNativeBuffer.Length);
                    Marshal.Copy(EmptyNativeBuffer, 0, buffer, EmptyNativeBuffer.Length);
                    IntPtr cyclePointer = IntPtr.Add(buffer, 4);
                    IntPtr nodePointer = IntPtr.Add(buffer, 8);
                    Marshal.WriteInt32(buffer, MaxNodes);
                    Marshal.WriteInt32(cyclePointer, 0);
                    if (GetThreadWaitChain(handle, IntPtr.Zero, flags, (uint)threadId,
                        buffer, nodePointer, cyclePointer))
                        return Decode(threadId, 0, buffer, nodePointer, cyclePointer);
                    int error = Marshal.GetLastWin32Error();
                    if (error != IoPending)
                        return Empty(threadId, "native_error", error);
                    return finished.WaitOne(timeoutMilliseconds)
                        ? captured : Empty(threadId, "timeout", 0);
                }
                finally
                {
                    // Closing an asynchronous WCT session cancels pending requests and waits
                    // for callbacks to return. The callback and buffer must outlive the close.
                    CloseThreadWaitChainSession(handle);
                    if (buffer != IntPtr.Zero)
                        Marshal.FreeHGlobal(buffer);
                    GC.KeepAlive(callback);
                }
            }
        }

        private static WaitChainSample Decode(int threadId, int error, IntPtr count,
            IntPtr nodes, IntPtr isCycle)
        {
            const int MoreData = 234;
            const int TooManyThreads = 565;
            bool partial = error == MoreData || error == TooManyThreads;
            if ((error != 0 && !partial) || count == IntPtr.Zero || nodes == IntPtr.Zero)
                return Empty(threadId, "native_error", error);
            int nodeCount = Math.Min(MaxNodes, Math.Max(0, Marshal.ReadInt32(count)));
            var decoded = new WaitChainNode[nodeCount];
            for (int i = 0; i < nodeCount; ++i)
            {
                IntPtr node = IntPtr.Add(nodes, i * NodeSize);
                var type = (ObjectType)Marshal.ReadInt32(node);
                var entry = new WaitChainNode {
                    ObjectType = type.ToString(),
                    ObjectStatus = ((ObjectStatus)Marshal.ReadInt32(node, 4)).ToString()
                };
                if (type == ObjectType.Thread)
                {
                    entry.ProcessId = unchecked((uint)Marshal.ReadInt32(node, 8));
                    entry.ThreadId = unchecked((uint)Marshal.ReadInt32(node, 12));
                }
                decoded[i] = entry;
            }
            return new WaitChainSample {
                ThreadId = threadId,
                Status = partial ? "partial" : "ok",
                Win32Error = error,
                IsCycle = isCycle != IntPtr.Zero && Marshal.ReadInt32(isCycle) != 0,
                Nodes = decoded
            };
        }

        private static WaitChainSample Empty(int threadId, string status, int error)
        {
            return new WaitChainSample {
                ThreadId = threadId, Status = status, Win32Error = error, Nodes = new WaitChainNode[0]
            };
        }
    }

    public sealed class WaitChainObservation
    {
        public string Role { get; internal set; }
        public double OffsetMs { get; internal set; }
        public double QueryMs { get; internal set; }
        public WaitChainSample Sample { get; internal set; }
    }

    public sealed class WaitChainResult
    {
        public bool Joined { get; internal set; }
        public bool ComCallbacksRegistered { get; internal set; }
        public string WorkerError { get; internal set; }
        public WaitChainObservation[] Samples { get; internal set; }
    }

    public sealed class WaitChainObserver
    {
        private readonly int windowThreadId, callerThreadId, intervalMilliseconds, queryTimeoutMilliseconds;
        private readonly object gate = new object();
        private readonly List<WaitChainObservation> samples = new List<WaitChainObservation>();
        private bool stopping;
        private readonly bool comCallbacksRegistered;
        private string workerError;
        private Stopwatch clock;
        private Thread worker;

        public WaitChainObserver(int windowThreadId, int callerThreadId,
            int intervalMilliseconds, int queryTimeoutMilliseconds)
        {
            if (windowThreadId < 0 || callerThreadId < 0 || (windowThreadId == 0 && callerThreadId == 0))
                throw new ArgumentOutOfRangeException("windowThreadId", "Provide a Windows thread identifier.");
            if (intervalMilliseconds <= 0 || queryTimeoutMilliseconds <= 0)
                throw new ArgumentOutOfRangeException("intervalMilliseconds");
            this.windowThreadId = windowThreadId;
            this.callerThreadId = callerThreadId;
            this.intervalMilliseconds = intervalMilliseconds;
            this.queryTimeoutMilliseconds = queryTimeoutMilliseconds;
            comCallbacksRegistered = WaitChain.Initialize();
        }

        public void Start()
        {
            if (worker != null)
                throw new InvalidOperationException("This observation can only be started once.");
            clock = Stopwatch.StartNew();
            worker = new Thread(Collect) { IsBackground = true, Name = "Opus Inventor wait chains" };
            worker.Start();
        }

        public void RequestStop()
        {
            lock (gate)
            {
                stopping = true;
                Monitor.PulseAll(gate);
            }
        }

        public WaitChainResult Finish()
        {
            RequestStop();
            bool joined = worker == null || worker.Join(150);
            lock (gate)
            {
                return new WaitChainResult {
                    Joined = joined,
                    ComCallbacksRegistered = comCallbacksRegistered,
                    WorkerError = workerError,
                    Samples = samples.ToArray()
                };
            }
        }

        private void Observe(string role, int threadId)
        {
            if (threadId == 0)
                return;
            lock (gate)
            {
                if (stopping)
                    return;
            }
            double offset = clock.Elapsed.TotalMilliseconds;
            var sample = WaitChain.Capture(threadId, queryTimeoutMilliseconds);
            double elapsed = clock.Elapsed.TotalMilliseconds - offset;
            lock (gate)
            {
                samples.Add(new WaitChainObservation { Role = role, OffsetMs = offset, QueryMs = elapsed, Sample = sample });
            }
        }

        private void Collect()
        {
            try
            {
                while (true)
                {
                    Observe("inventor_window", windowThreadId);
                    Observe("automation_caller", callerThreadId);
                    lock (gate)
                    {
                        if (!stopping)
                            Monitor.Wait(gate, intervalMilliseconds);
                        if (stopping)
                            return;
                    }
                }
            }
            catch (Exception error)
            {
                lock (gate)
                {
                    workerError = error.GetType().Name;
                }
            }
        }
    }
}

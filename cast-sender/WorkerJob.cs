using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace HongwaiCast;

internal sealed class WorkerJob : IDisposable
{
    private const uint KillOnClose = 0x2000;
    private const int ExtendedLimits = 9;
    private readonly SafeFileHandle _handle;

    // Kept alive until OS process teardown. Children inherit this job at creation,
    // covering the interval before assignment to the per-run job.
    private static WorkerJob? lifetime;
    public static void ProtectLifetime()
    {
        if (lifetime is not null) return;
        var owner = new WorkerJob();
        owner.Track(Process.GetCurrentProcess());
        lifetime = owner;
    }

    public void Start(Process process)
    {
        ProtectLifetime();
        process.Start();
        try { Track(process); }
        catch { if (!process.HasExited) process.Kill(true); throw; }
    }

    public WorkerJob()
    {
        _handle = CreateJobObject(IntPtr.Zero, null);
        if (_handle.IsInvalid)
            throw new Win32Exception(Marshal.GetLastWin32Error());

        var limits = new ExtendedLimitInformation { Basic = new BasicLimitInformation { Flags = KillOnClose } };
        if (!SetInformationJobObject(_handle, ExtendedLimits, in limits, Marshal.SizeOf<ExtendedLimitInformation>()))
        {
            var error = new Win32Exception(Marshal.GetLastWin32Error());
            _handle.Dispose();
            throw error;
        }
    }

    public void Track(Process process)
    {
        if (!AssignProcessToJobObject(_handle, process.SafeHandle))
            throw new Win32Exception(Marshal.GetLastWin32Error());
    }

    public void Dispose() => _handle.Dispose();

    [StructLayout(LayoutKind.Sequential)]
    private struct BasicLimitInformation
    {
        public long ProcessTime, JobTime;
        public uint Flags;
        public nuint MinWorkingSet, MaxWorkingSet;
        public uint ActiveProcesses;
        public nuint Affinity;
        public uint Priority, Scheduling;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct ExtendedLimitInformation
    {
        public BasicLimitInformation Basic;
        public ulong ReadOps, WriteOps, OtherOps, ReadBytes, WriteBytes, OtherBytes;
        public nuint ProcessMemory, JobMemory, PeakProcessMemory, PeakJobMemory;
    }

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern SafeFileHandle CreateJobObject(IntPtr attributes, string? name);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool SetInformationJobObject(SafeFileHandle job, int infoClass, in ExtendedLimitInformation info, int size);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool AssignProcessToJobObject(SafeFileHandle job, SafeProcessHandle process);
}

using System.Runtime.InteropServices;

namespace HongwaiCast;

internal sealed record DesktopOutput(int Adapter, int Index, string Name, int Width, int Height, uint VendorId)
{
    public override string ToString() => $"屏幕 {Name} · {Width}×{Height}" +
        (Screen.AllScreens.Any(s => s.DeviceName == Name && s.Primary) ? "（主屏）" : "");
}

internal static class DesktopOutputs
{
    private const int NotFound = unchecked((int)0x887A0002);
    private static readonly Guid FactoryId = new("770aae78-f26f-4dba-a829-253c83d1b387");

    [DllImport("dxgi.dll", ExactSpelling = true)]
    private static extern int CreateDXGIFactory1(in Guid iid, out IntPtr factory);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    private delegate int Enumerate(IntPtr self, uint index, out IntPtr result);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    private delegate int GetOutputDescription(IntPtr self, out OutputDescription description);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    private delegate int GetAdapterDescription(IntPtr self, out AdapterDescription description);

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct AdapterDescription
    {
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)]
        public string Name;
        public uint VendorId, DeviceId, SubSystemId, Revision;
        public nuint DedicatedVideoMemory, DedicatedSystemMemory, SharedSystemMemory;
        public uint LuidLow;
        public int LuidHigh;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct OutputDescription
    {
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)]
        public string Name;
        public int Left, Top, Right, Bottom, Attached, Rotation;
        public IntPtr Monitor;
    }

    public static IReadOnlyList<DesktopOutput> List()
    {
        const int FactoryEnumAdapters1 = 12;
        const int AdapterEnumOutputs = 7;
        const int AdapterGetDesc = 8;
        const int OutputGetDesc = 7;

        Marshal.ThrowExceptionForHR(CreateDXGIFactory1(FactoryId, out var factory));
        var result = new List<DesktopOutput>();
        try
        {
            var enumAdapters = Entry<Enumerate>(factory, FactoryEnumAdapters1);
            for (uint adapterIndex = 0; ; adapterIndex++)
            {
                int adapterResult = enumAdapters(factory, adapterIndex, out var adapter);
                if (adapterResult == NotFound) break;
                Marshal.ThrowExceptionForHR(adapterResult);
                try
                {
                    int descriptionResult = Entry<GetAdapterDescription>(adapter, AdapterGetDesc)(adapter, out var description);
                    uint vendorId = descriptionResult >= 0 ? description.VendorId : 0;
                    var enumOutputs = Entry<Enumerate>(adapter, AdapterEnumOutputs);
                    for (uint outputIndex = 0; ; outputIndex++)
                    {
                        int outputResult = enumOutputs(adapter, outputIndex, out var output);
                        if (outputResult == NotFound) break;
                        Marshal.ThrowExceptionForHR(outputResult);
                        try
                        {
                            Marshal.ThrowExceptionForHR(Entry<GetOutputDescription>(output, OutputGetDesc)(output, out var desc));
                            if (desc.Attached != 0)
                                result.Add(new DesktopOutput((int)adapterIndex, (int)outputIndex, desc.Name,
                                    desc.Right - desc.Left, desc.Bottom - desc.Top, vendorId));
                        }
                        finally { Marshal.Release(output); }
                    }
                }
                finally { Marshal.Release(adapter); }
            }
        }
        finally { Marshal.Release(factory); }
        return result;
    }

    private static T Entry<T>(IntPtr instance, int slot) where T : Delegate =>
        Marshal.GetDelegateForFunctionPointer<T>(Marshal.ReadIntPtr(Marshal.ReadIntPtr(instance), slot * IntPtr.Size));
}

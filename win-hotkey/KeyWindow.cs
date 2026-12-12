using System.Runtime.InteropServices;

namespace HongwaiHotkey;

// A message-only HWND receives just the combinations registered by this user.
// No keyboard hook, synthetic key events, or focus changes.
internal sealed class KeyWindow : NativeWindow, IKeyRegistry, IDisposable
{
    private const int WmHotkey = 0x0312;
    private const uint NoRepeat = 0x4000;
    private readonly Dictionary<int, Binding> actual = new();
    private int next;
    internal event Action<Binding, long>? Pressed;

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool RegisterHotKey(IntPtr hwnd, int id, uint modifiers, uint vk);
    [DllImport("user32.dll")]
    private static extern bool UnregisterHotKey(IntPtr hwnd, int id);
    [DllImport("user32.dll")]
    private static extern int GetMessageTime();
    [DllImport("kernel32.dll")]
    private static extern uint GetTickCount();

    internal KeyWindow()
    {
        CreateHandle(new CreateParams { Caption = "HongwaiHotkey", Parent = new IntPtr(-3) });
    }

    public Registration[] Apply(Binding[] bindings)
    {
        Clear();
        var results = new List<Registration>();
        foreach (var binding in bindings)
        {
            int id = next = next % 0xbfff + 1;
            bool valid = binding.Modifiers <= 15 &&
                binding.Vk is >= 0x21 and <= 0x28 or >= 0x30 and <= 0x39 or >= 0x41 and <= 0x5a
                    or >= 0x60 and <= 0x69 or >= 0x70 and <= 0x7a or >= 0x7c and <= 0x87 &&
                (binding.Modifiers != 0 || binding.Vk is < 0x30 or > 0x69) &&
                binding.Action is "select_source" or "step_next" or "step_prev" or "pause_auto" or "resume_auto";
            bool ok = valid && RegisterHotKey(Handle, id, binding.Modifiers | NoRepeat, binding.Vk);
            int error = ok ? 0 : valid ? Marshal.GetLastWin32Error() : 87;
            if (ok) actual[id] = binding;
            results.Add(new Registration(binding.Id, ok, !ok && error == 0 ? 1 : error));
        }
        return results.ToArray();
    }

    protected override void WndProc(ref Message message)
    {
        if (message.Msg == WmHotkey)
        {
            uint keys = unchecked((uint)message.LParam.ToInt64());
            if (actual.TryGetValue(message.WParam.ToInt32(), out var b)
                && (keys & 15) == b.Modifiers && (keys >> 16) == b.Vk)
            {
                // WM_HOTKEY timestamps share Win32 uptime, including its 32-bit wrap.
                uint age = unchecked(GetTickCount() - (uint)GetMessageTime());
                if (age < 1000) Pressed?.Invoke(b, HotkeySession.NowMs - age);
            }
            return;
        }
        base.WndProc(ref message);
    }

    public void Clear()
    {
        foreach (var id in actual.Keys) UnregisterHotKey(Handle, id);
        actual.Clear();
    }
    public void Dispose()
    {
        Clear();
        DestroyHandle();
    }
}

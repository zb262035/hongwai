using System.Diagnostics;

namespace HongwaiHotkey;

internal interface IKeyRegistry
{
    Registration[] Apply(Binding[] bindings);
    void Clear();
}

// All state transitions run on the window's synchronization context. Network
// waits never block WM_HOTKEY dispatch. No work is replayed after reconnect.
internal sealed class HotkeySession : IDisposable
{
    private readonly IKeyRegistry registry;
    private readonly Connection link;
    private readonly SemaphoreSlim ordered = new(1, 1);
    private Snapshot? view;
    private long received, seq;
    private int pending;
    private bool stopped, polling;
    private long revision;
    internal string Status { get; private set; } = "正在连接导播台";
    // GetTickCount64 can advance in 15.6 ms jumps, causing the receiver to
    // reject a fresh command as future-dated. Interpolate the server clock
    // with the performance counter, never with UTC or the coarse UI timer.
    internal static long NowMs => (long)Stopwatch.GetElapsedTime(0).TotalMilliseconds;
    internal bool Connected => view != null && NowMs - received < 1000;
    internal HotkeySession(Pairing pairing, IKeyRegistry registry)
    {
        this.registry = registry;
        link = new Connection(pairing);
    }

    private void Invalidate()
    {
        ++revision;
        view = null;
        registry.Clear();
    }

    internal async Task<bool> Poll()
    {
        if (polling || stopped) return false;
        polling = true;
        try
        {
            if (view != null && !Connected) Invalidate();
            var current = view == null ? await link.Config() : await link.State();
            if (stopped) return false;
            if (view == null || view.Version != current.Version || view.BootEpoch != current.BootEpoch)
            {
                Invalidate();
                if (current.Bindings == null) current = await link.Config();
                if (stopped) return false;
                if (current.Bindings == null || current.Bindings.Length > 32 ||
                    string.IsNullOrEmpty(current.BootEpoch)) throw new InvalidDataException();
                seq = current.LastSeq;
                var registrationVersion = current.Version;
                var registrationEpoch = current.BootEpoch;
                var keys = registry.Apply(current.Bindings);
                await link.Report(current, keys);
                if (stopped) return false;
                Status = keys.Length == 0 ? "已连接，等待导播台分配按键" :
                    $"已连接，成功注册 {keys.Count(k => k.Registered)} / {keys.Length} 个快捷键";
                current = await link.State();
                if (stopped) return false;
                // A simultaneous edit requires registering the new mapping first.
                if (current.Version != registrationVersion || current.BootEpoch != registrationEpoch)
                    throw new InvalidDataException();
            }
            // A poll in flight before a manual selection may finish after its receipt.
            if (view != null && current.ProgramManualGeneration < view.ProgramManualGeneration)
                current = current with { ProgramManualGeneration = view.ProgramManualGeneration };
            view = current;
            received = NowMs;
            seq = Math.Max(seq, current.LastSeq);
            return true;
        }
        catch
        {
            if (!stopped)
            {
                Invalidate();
                Status = "未连接，检查地址、证书指纹和设备授权";
            }
            return false;
        }
        finally { polling = false; }
    }

    internal async Task<string> Send(Binding binding, long pressedAt)
    {
        var state = view;
        long age = pressedAt - received;
        if (stopped || state == null || !Connected || age < 0 || pending >= 16)
            return "unavailable";
        // Freeze the last state visible at key-down, including the TV2 precondition.
        bool cut = binding.Action == "select_source";
        var press = new Press(link.DeviceId, Guid.NewGuid().ToString("N"), ++seq,
            state.BootEpoch, Math.Max(0, state.ServerMs + age - 5), state.Version,
            binding.Id, binding.Action, binding.SourceId, cut ? state.ProgramManualGeneration : null);
        var captured = revision;
        ++pending;
        await ordered.WaitAsync();
        try
        {
            for (int attempt = 0; ; ++attempt)
            {
                long left = 1000 - (NowMs - pressedAt);
                if (stopped || captured != revision || left <= 0 || left > 1000) return "expired";
                try
                {
                    var receipt = await link.Send(press, (int)left);
                    if (!stopped && revision == captured && view != null &&
                        receipt.ProgramManualGeneration > view.ProgramManualGeneration)
                        view = view with { ProgramManualGeneration = receipt.ProgramManualGeneration };
                    return receipt.Status;
                }
                catch (HttpRequestException e) when (cut && attempt == 0 && e.StatusCode == null)
                {
                    // Only selection can retry. Same body, identity and absolute key deadline.
                }
                catch { return "unknown"; }
            }
        }
        finally
        {
            --pending;
            ordered.Release();
        }
    }

    public void Dispose()
    {
        if (stopped) return;
        stopped = true;
        Invalidate();
        link.Dispose();
    }
}

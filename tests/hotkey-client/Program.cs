namespace HongwaiHotkey;

// Test-only harness. Receives an isolated loopback pairing over stdin, never args.
// Briefly registers a non-typing key without synthesizing any keyboard input.
internal static class Program
{
    private sealed class Registry : IKeyRegistry
    {
        public Binding[] Current { get; private set; } = [];
        public void Clear() => Current = [];
        public Registration[] Apply(Binding[] bindings)
        {
            Current = bindings;
            return bindings.Select(b => new Registration(b.Id, true, 0)).ToArray();
        }
    }

    private static void Check(bool value, string reason)
    {
        if (!value) throw new InvalidOperationException(reason);
    }

    [STAThread]
    private static int Main()
    {
        try
        {
            var raw = Console.ReadLine() ?? "";
            var pairing = Pairing.Parse(raw);
            Check(pairing.Host == "127.0.0.1", "not_loopback");
            var moved = pairing.WithEndpoint("192.168.1.7:35892");
            Check(moved.Host == "192.168.1.7" && moved.Port == 35892 &&
                  moved.DeviceId == pairing.DeviceId && moved.Fingerprint == pairing.Fingerprint &&
                  moved.Secret == pairing.Secret, "relocate");
            try { pairing.WithEndpoint("0.0.0.0:35892"); throw new InvalidOperationException("wildcard"); }
            catch (FormatException) { }
            try { Pairing.Parse(raw.Replace("{", "{\"port\":35892,")); throw new InvalidOperationException("duplicate"); }
            catch (FormatException) { }
            string path = Path.GetFullPath("test-pairing.dpapi");
            pairing.Save(path);
            var stored = Pairing.Read(path);
            Check(stored != null && stored.Secret == pairing.Secret &&
                !File.ReadAllText(path).Contains(pairing.Secret), "dpapi");
            File.Delete(path);
            using (var a = new KeyWindow())
            using (var b = new KeyWindow())
            {
                Binding[] shortcut = [new Binding("test", 7, 0x83, "step_next", null)];
                Check(a.Apply(shortcut)[0].Registered, "registration");
                Check(!b.Apply(shortcut)[0].Registered, "conflict");
                a.Clear();
                Check(b.Apply(shortcut)[0].Registered, "release");
            }
            // The async transport test uses an in-memory registry on its own thread pool.
            Task.Run(() => Run(pairing)).GetAwaiter().GetResult();
            return 0;
        }
        catch (Exception e)
        {
            Console.Error.WriteLine(e is InvalidOperationException ? e.Message : e.GetType().Name);
            return 1;
        }
    }

    private static async Task Run(Pairing pairing)
    {
        var fake = new Registry();
        using var session = new HotkeySession(pairing, fake);
        Check(await session.Poll(), "sync");
        Check(fake.Current.Length > 0, "missing_config");
        var step = fake.Current.Single(b => b.Action == "step_next");
        Check(await session.Send(step, HotkeySession.NowMs - 2000) == "unavailable", "old_event");
        Check(await session.Send(step, HotkeySession.NowMs) == "completed", "step");
        Check(await session.Send(fake.Current.Single(b => b.Action == "select_source"),
                                 HotkeySession.NowMs) == "completed", "cut");
        Console.WriteLine("ready");
        Check(await Console.In.ReadLineAsync() == "suspend", "suspend_signal");
        long before = HotkeySession.NowMs;
        await Task.Delay(1050);
        Check(!session.Connected && await session.Send(step, before) == "unavailable", "stale_after_sleep");
        Check(await session.Poll() && session.Connected && fake.Current.Length > 0, "resume");
        Check(await session.Send(step, before) == "unavailable", "catch_up");
        Console.WriteLine("awake");
        Check(await Console.In.ReadLineAsync() == "disconnect", "disconnect_signal");
        Check(!await session.Poll() && !session.Connected && fake.Current.Length == 0, "disconnect");
        Console.WriteLine("offline");
        Check(await Console.In.ReadLineAsync() == "reconnect", "reconnect_signal");
        Check(await session.Poll() && session.Connected && fake.Current.Length > 0, "reconnect");
        Check(await session.Send(step, HotkeySession.NowMs) == "completed", "step");
        Console.WriteLine("online");
        Check(await Console.In.ReadLineAsync() == "edit", "edit_signal");
        Check(await session.Poll() && fake.Current.Length == 0, "refresh");
        Console.WriteLine("updated");
        Check(await Console.In.ReadLineAsync() == "revoke", "revoke_signal");
        Check(!await session.Poll() && !session.Connected && fake.Current.Length == 0, "revoke");
        Check(await session.Send(step, HotkeySession.NowMs) == "unavailable", "after_revoke");
        Console.WriteLine("ok");
    }
}

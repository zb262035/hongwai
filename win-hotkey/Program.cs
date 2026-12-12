namespace HongwaiHotkey;

internal static class Program
{
    [STAThread]
    private static void Main(string[] args)
    {
        bool background = args.Contains("--background");
        try
        {
            using var instance = new Mutex(true, HotkeyLauncher.MutexName, out bool first);
            using var show = new EventWaitHandle(false, EventResetMode.AutoReset, HotkeyLauncher.MutexName + ".Settings");
            if (!first)
            {
                if (!background) show.Set();
                return;
            }
            Pairing? pairing;
            try { pairing = Pairing.Read(HotkeyLauncher.SettingsPath); }
            catch { pairing = null; }
            if (background && pairing == null) return;
            ApplicationConfiguration.Initialize();
            SynchronizationContext.SetSynchronizationContext(new WindowsFormsSynchronizationContext());
            using var context = new HotkeyContext(show, pairing, background);
            Application.Run(context);
        }
        catch
        {
            if (!background) MessageBox.Show("热键程序无法打开，请检查当前 Windows 账户权限。", "导播热键");
        }
    }
}

internal sealed class HotkeyContext : ApplicationContext
{
    private readonly KeyWindow window = new();
    private readonly System.Windows.Forms.Timer timer = new() { Interval = 250 };
    private readonly EventWaitHandle show;
    private SettingsForm? form;
    private Pairing? pairing;
    private HotkeySession? session;
    private long nextPoll;

    internal HotkeyContext(EventWaitHandle show, Pairing? pairing, bool background)
    {
        this.show = show;
        window.Pressed += (b, at) => { if (session != null) _ = session.Send(b, at); };
        Replace(pairing);
        if (!background) ShowSettings();
        timer.Tick += OnTick;
        timer.Start();
    }

    private void Replace(Pairing? next)
    {
        session?.Dispose();
        pairing = next;
        session = pairing == null ? null : new HotkeySession(pairing, window);
        nextPoll = 0;
    }

    private async void OnTick(object? sender, EventArgs e)
    {
        if (show.WaitOne(0)) ShowSettings();
        var active = session;
        if (active == null || Environment.TickCount64 < nextPoll) return;
        nextPoll = long.MaxValue;
        var connected = await active.Poll();
        if (active != session) return;
        nextPoll = connected ? 0 : Environment.TickCount64 + 1500;
        form?.UpdateConnection(pairing, active.Status);
    }

    private void ShowSettings()
    {
        if (form == null)
        {
            form = new SettingsForm(Replace, ExitThread);
            form.FormClosed += (_, _) =>
            {
                form = null;
                if (session == null) ExitThread();
            };
            form.UpdateConnection(pairing, session?.Status ?? "尚未配对");
            form.Show();
        }
        if (form.WindowState == FormWindowState.Minimized) form.WindowState = FormWindowState.Normal;
        form.Activate();
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing)
        {
            timer.Dispose();
            session?.Dispose();
            window.Dispose();
            form?.Dispose();
        }
        base.Dispose(disposing);
    }
}

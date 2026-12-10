using System.Diagnostics;
using Microsoft.Win32;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace HongwaiStudio;

internal sealed class MainForm : Form
{
    readonly ServiceHost host = new();
    readonly WebView2 web = new() { Dock = DockStyle.Fill, Visible = false };
    readonly Label loading = new() { Dock = DockStyle.Fill, TextAlign = ContentAlignment.MiddleCenter, Text = "正在启动声纹智能导播一体台……\n正在检查服务与登录状态，请稍候。", Font = new Font("Microsoft YaHei UI", 14) };
    readonly NotifyIcon tray;
    readonly System.Windows.Forms.Timer timer = new() { Interval = 3000 };
    bool explicitLock, exiting, busy, ready, trayHintShown, recoveryFailed;
    readonly bool startMinimized;
    readonly ToolStripMenuItem health = new("状态：正在启动…") { Enabled = false };
    int recoveryAttempts;
    DateTime stableSince = DateTime.UtcNow;
    const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";

    public MainForm(bool startMinimized = false)
    {
        this.startMinimized = startMinimized;
        ShowInTaskbar = !startMinimized;
        Text = "声纹智能导播一体台";
        Width = 1280; Height = 850; MinimumSize = new Size(900, 600);
        Controls.Add(web); Controls.Add(loading);
        if (host.ModelsMissing)
            Controls.Add(new Label { Dock = DockStyle.Top, Height = 42, BackColor = Color.LightYellow,
                Text = "未找到 models 模型目录：语音识别与声纹功能暂不可用，请补齐离线模型后重新启动。", TextAlign = ContentAlignment.MiddleCenter });
        var menu = new ContextMenuStrip();
        menu.Items.Add(health);
        menu.Items.Add("显示主控台", null, (_, _) => ShowConsole());
        menu.Items.Add("重新连接登录态", null, async (_, _) => await ReconnectAsync(true));
        menu.Items.Add("打开日志目录", null, (_, _) => Process.Start(new ProcessStartInfo("explorer.exe", host.LogDirectory) { UseShellExecute = true }));
        menu.Items.Add("重启后台服务", null, async (_, _) =>
        {
            if (!busy && !exiting && MessageBox.Show("确定重启后台服务？现场输出会暂时中断。", Text, MessageBoxButtons.YesNo, MessageBoxIcon.Question) == DialogResult.Yes)
                await RestartServicesAsync(false);
        });
        var autoStart = new ToolStripMenuItem("开机自动启动");
        try { using var key = Registry.CurrentUser.OpenSubKey(RunKey); autoStart.Checked = key?.GetValue("HongwaiStudio") is string; }
        catch { host.Log("读取开机启动设置失败"); }
        autoStart.Click += (_, _) =>
        {
            try
            {
                using var key = Registry.CurrentUser.CreateSubKey(RunKey);
                if (autoStart.Checked) key.DeleteValue("HongwaiStudio", false);
                else key.SetValue("HongwaiStudio", "\"" + (Environment.ProcessPath ?? throw new InvalidOperationException()) + "\" --minimized");
                autoStart.Checked = !autoStart.Checked;
            }
            catch { MessageBox.Show("无法修改开机启动设置，请检查当前用户权限。", Text); }
        };
        menu.Items.Add(autoStart);
        menu.Items.Add("安全退出", null, async (_, _) =>
        {
            if (MessageBox.Show("确定安全退出并停止后台导播与声纹服务？", Text, MessageBoxButtons.YesNo, MessageBoxIcon.Question) == DialogResult.Yes) await ExitAsync();
        });
        tray = new NotifyIcon { Text = Text, Icon = SystemIcons.Application, ContextMenuStrip = menu, Visible = true };
        tray.DoubleClick += (_, _) => ShowConsole();
        HandleCreated += (_, _) => { if (startMinimized) BeginInvoke(async () => await StartAsync()); };
        Shown += async (_, _) => await StartAsync();
        Resize += (_, _) => { if (!exiting && WindowState == FormWindowState.Minimized) HideToTray(); };
        FormClosing += (_, e) => { if (!exiting) { e.Cancel = true; HideToTray(); } };
        timer.Tick += async (_, _) =>
        {
            if (!ready || busy || exiting || recoveryFailed) return;
            if (stableSince != DateTime.MinValue && (DateTime.UtcNow - stableSince).TotalSeconds >= 60)
            { recoveryAttempts = 0; stableSince = DateTime.MinValue; }
            if (host.HasExited) { await RestartServicesAsync(true); return; }
            if (explicitLock) return;
            busy = true;
            try { if (await host.SessionLostAsync() && !explicitLock) await ConnectBrowserAsync(); }
            catch { host.Log("服务重连暂不可用"); }
            finally { busy = false; }
        };
    }
    protected override void SetVisibleCore(bool value)
    {
        // Create the handle without showing/activating a window during startup.
        if (startMinimized && !IsHandleCreated) { CreateHandle(); value = false; }
        base.SetVisibleCore(value);
    }
    void SetHealth(string status)
    {
        health.Text = "状态：" + status;
        string tip = "声纹智能导播 — " + status;
        tray.Text = tip.Length > 63 ? tip[..63] : tip;
    }
    void Balloon(string message) => tray.ShowBalloonTip(5000, Text, message, ToolTipIcon.Info);
    void HideToTray(bool hint = true)
    {
        ShowInTaskbar = false; Hide();
        if (hint && !trayHintShown) { trayHintShown = true; Balloon("已最小化到系统托盘继续运行，双击图标可恢复，右键可安全退出"); }
    }
    public void ShowConsole() { ShowInTaskbar = true; Show(); WindowState = FormWindowState.Normal; Activate(); }

    async Task RestartServicesAsync(bool automatic)
    {
        if (busy || exiting) return;
        if (automatic && recoveryAttempts >= 5) { FailRecovery(); return; }
        busy = true;
        stableSince = DateTime.MinValue;
        SetHealth("正在自动恢复…");
        try
        {
            if (automatic)
            {
                int delay = new[] { 2, 4, 8, 15, 30 }[recoveryAttempts++];
                await Task.Delay(TimeSpan.FromSeconds(delay));
                if (exiting) return;
            }
            await host.RestartAsync();
            if (exiting) return;
            if (!explicitLock) await ConnectBrowserAsync();
            else { web.CoreWebView2.CookieManager.DeleteCookies("hongwai_next_session", ServiceHost.Origin); web.Reload(); }
            recoveryFailed = false; stableSince = DateTime.UtcNow;
            SetHealth("运行正常");
            Balloon(automatic ? "后台服务已自动恢复" : "后台服务已重启");
        }
        catch
        {
            host.Log("后台服务恢复失败");
            if (!automatic || recoveryAttempts >= 5) FailRecovery();
        }
        finally { busy = false; }
    }
    void FailRecovery()
    {
        recoveryFailed = true; SetHealth("服务异常");
        Balloon("后台服务恢复未成功，请检查日志或手动重启后台服务。");
    }

    bool starting;
    async Task StartAsync()
    {
        if (starting || ready) return;
        starting = true;
        try
        {
            await host.StartAsync();
            string data = Path.Combine(host.DataRoot, "webview2");
            var environment = await CoreWebView2Environment.CreateAsync(null, data);
            await web.EnsureCoreWebView2Async(environment);
            web.CoreWebView2.Settings.AreHostObjectsAllowed = false;
            web.CoreWebView2.Settings.AreDevToolsEnabled = false;
            web.CoreWebView2.NavigationStarting += (_, e) => { if (!Allowed(e.Uri)) e.Cancel = true; };
            web.CoreWebView2.NewWindowRequested += (_, e) =>
            {
                e.Handled = true;
                if (Uri.TryCreate(e.Uri, UriKind.Absolute, out var uri) && (uri.Scheme == "https" || uri.Scheme == "http") && !Allowed(e.Uri))
                    Process.Start(new ProcessStartInfo(uri.AbsoluteUri) { UseShellExecute = true });
            };
            web.CoreWebView2.DownloadStarting += (_, e) => e.Cancel = true;
            web.CoreWebView2.PermissionRequested += (_, e) => e.State = CoreWebView2PermissionState.Deny;
            web.CoreWebView2.AddWebResourceRequestedFilter(ServiceHost.Origin + "/*", CoreWebView2WebResourceContext.All);
            web.CoreWebView2.WebResourceRequested += (_, e) =>
            {
                if (e.Request.Method == "POST" && Uri.TryCreate(e.Request.Uri, UriKind.Absolute, out var uri)
                    && (uri.AbsolutePath == "/auth/logout" || uri.AbsolutePath == "/api/director/lock" || uri.AbsolutePath == "/api/director/control/lock")) explicitLock = true;
            };
            await InjectCookieAsync();
            ready = true; web.Visible = true; loading.Visible = false;
            stableSince = DateTime.UtcNow; SetHealth("运行正常");
            timer.Start();
            if (startMinimized && !Visible) Balloon("后台服务已就绪，双击托盘图标可打开主控台。");
        }
        catch (Exception ex)
        {
            SetHealth("服务异常"); ShowConsole();
            loading.Text = "启动未完成\n" + (ex is InvalidOperationException ? ex.Message : "请检查 WebView2 运行时和服务日志，然后安全退出后重试。");
            host.Log("启动失败：" + ex.GetType().Name);
            await host.StopAsync();
        }
    }
    static bool Allowed(string address) => Uri.TryCreate(address, UriKind.Absolute, out var u)
        && u.Scheme == "http" && u.Host == "127.0.0.1" && u.Port == 35889 && string.IsNullOrEmpty(u.UserInfo);

    Task InjectCookieAsync()
    {
        var manager = web.CoreWebView2.CookieManager;
        manager.DeleteCookies("hongwai_next_session", ServiceHost.Origin);
        var cookie = manager.CreateCookie("hongwai_next_session", host.Session ?? throw new InvalidOperationException("登录会话未生成。"), "127.0.0.1", "/");
        cookie.IsHttpOnly = true; cookie.IsSecure = false; cookie.SameSite = CoreWebView2CookieSameSiteKind.Strict;
        manager.AddOrUpdateCookie(cookie);
        web.CoreWebView2.Navigate(ServiceHost.Origin + "/");
        return Task.CompletedTask;
    }
    async Task ConnectBrowserAsync()
    {
        if (explicitLock || exiting) return;
        await host.LoginAsync();
        if (!explicitLock && !exiting) await InjectCookieAsync();
    }
    async Task ReconnectAsync(bool userRequested)
    {
        if (!ready || busy || exiting) return;
        busy = true;
        try { if (userRequested) explicitLock = false; await ConnectBrowserAsync(); }
        catch { MessageBox.Show("重新连接失败，请检查服务日志。", Text); }
        finally { busy = false; }
    }
    async Task ExitAsync()
    {
        if (exiting) return;
        exiting = true; timer.Stop(); Enabled = false;
        await host.StopAsync();
        tray.Visible = false; Close();
    }
    protected override void Dispose(bool disposing)
    {
        if (disposing) { timer.Dispose(); tray.Dispose(); host.Dispose(); }
        base.Dispose(disposing);
    }
}

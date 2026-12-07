using System.Diagnostics;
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
    bool explicitLock, exiting, busy, ready;

    public MainForm()
    {
        Text = "声纹智能导播一体台";
        Width = 1280; Height = 850; MinimumSize = new Size(900, 600);
        Controls.Add(web); Controls.Add(loading);
        if (host.ModelsMissing)
            Controls.Add(new Label { Dock = DockStyle.Top, Height = 42, BackColor = Color.LightYellow,
                Text = "未找到 models 模型目录：语音识别与声纹功能暂不可用，请补齐离线模型后重新启动。", TextAlign = ContentAlignment.MiddleCenter });
        var menu = new ContextMenuStrip();
        menu.Items.Add("显示主控台", null, (_, _) => ShowConsole());
        menu.Items.Add("重新连接登录态", null, async (_, _) => await ReconnectAsync(true));
        menu.Items.Add("打开日志目录", null, (_, _) => Process.Start(new ProcessStartInfo("explorer.exe", host.LogDirectory) { UseShellExecute = true }));
        menu.Items.Add("安全退出", null, async (_, _) => await ExitAsync());
        tray = new NotifyIcon { Text = Text, Icon = SystemIcons.Application, ContextMenuStrip = menu, Visible = true };
        tray.DoubleClick += (_, _) => ShowConsole();
        Shown += async (_, _) => await StartAsync();
        FormClosing += (_, e) =>
        {
            if (exiting) return;
            e.Cancel = true;
            var choice = MessageBox.Show("是否安全退出并停止本程序启动的服务？\n选择“否”将最小化到系统托盘；选择“取消”返回主控台。", Text, MessageBoxButtons.YesNoCancel, MessageBoxIcon.Question);
            if (choice == DialogResult.Yes) _ = ExitAsync();
            else if (choice == DialogResult.No) Hide();
        };
        timer.Tick += async (_, _) =>
        {
            if (!ready || busy || explicitLock || exiting) return;
            busy = true;
            try { if (await host.SessionLostAsync() && !explicitLock) await ConnectBrowserAsync(); }
            catch { host.Log("服务重连暂不可用"); }
            finally { busy = false; }
        };
    }
    public void ShowConsole() { Show(); WindowState = FormWindowState.Normal; Activate(); }

    async Task StartAsync()
    {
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
            timer.Start();
        }
        catch (Exception ex)
        {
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

using System.Text.Json;
using System.Net;
namespace HongwaiCast;

internal sealed class SenderForm : Form
{
    readonly TextBox address = new() { Text = "192.168.1.100" };
    readonly NumericUpDown port = new() { Minimum = 1, Maximum = 65532, Value = 22118 };
    readonly ComboBox slot = Choice("机位 1（产品）", "机位 2（数据）", "机位 3（模型）", "机位 4（智能体）");
    readonly ComboBox screens = Choice();
    readonly ComboBox quality = Choice("1080p 60帧（推荐）", "1080p 30帧（省资源）", "2K 60帧", "2K 30帧");
    readonly ComboBox encoder = Choice("自动选择（推荐）", "英伟达显卡加速", "英特尔核显加速", "超微显卡加速", "系统硬件加速", "处理器软件编码");
    readonly TextBox secret = new() { UseSystemPasswordChar = true, MaxLength = 64 };
    readonly Button start = new() { Text = "开始共享", AutoSize = true };
    readonly Button stop = new() { Text = "停止共享", Enabled = false, AutoSize = true };
    readonly Button test = new() { Text = "测试推流（5秒）", AutoSize = true };
    readonly Button refresh = new() { Text = "刷新屏幕", AutoSize = true };
    readonly Label status = new() { Text = "准备就绪。请选择接收机与机位。", AutoSize = true, MaximumSize = new Size(630, 0) };
    readonly Label target = new() { AutoSize = true };
    CancellationTokenSource? running;
    Task? active;
    bool closing;
    bool loading = true;
    static readonly string SettingsPath = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "HongwaiCast", "settings.json");
    static readonly string[] Encoders = ["auto", "h264_nvenc", "h264_qsv", "h264_amf", "h264_mf", "libx264"];
    // Deliberately has no password/credential member.
    sealed record Preferences(string Receiver, int BasePort, int Slot, int Quality, int Encoder);
    static ComboBox Choice(params string[] items)
    {
        var box = new ComboBox { DropDownStyle = ComboBoxStyle.DropDownList, Width = 350 };
        box.Items.AddRange(items);
        if (items.Length > 0) box.SelectedIndex = 0;
        return box;
    }
    public SenderForm()
    {
        Text = "高速投屏发送端";
        Font = new Font("Microsoft YaHei UI", 10);
        AutoScaleMode = AutoScaleMode.Dpi;
        ClientSize = new Size(700, 660);
        MinimumSize = new Size(720, 700);
        var table = new TableLayoutPanel { Dock = DockStyle.Fill, Padding = new Padding(22), ColumnCount = 2, AutoScroll = true };
        table.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 150));
        table.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        void Row(string title, Control control)
        {
            int row = table.RowCount++;
            table.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            table.Controls.Add(new Label { Text = title, AutoSize = true, Margin = new Padding(0, 8, 8, 12) }, 0, row);
            control.Margin = new Padding(0, 4, 0, 12);
            table.Controls.Add(control, 1, row);
        }
        Row("接收机地址", address); Row("机位选择", slot); Row("起始端口", port); Row("实际发送端口", target);
        Row("共享屏幕", screens); Row("", refresh); Row("画质与帧率", quality); Row("编码器", encoder); Row("投屏口令（可选）", secret);
        Row("", new Label { Text = "留空即局域网免密；口令仅本次使用，绝不保存。", AutoSize = true });
        var buttons = new FlowLayoutPanel { AutoSize = true, Dock = DockStyle.Fill };
        buttons.Controls.AddRange([start, stop, test]); Row("", buttons);
        Row("测试说明", new Label { Text = "测试会向所选机位发送5秒测试画面，可能替换该机位当前画面。", AutoSize = true, MaximumSize = new Size(450, 0) });
        Row("状态", status); Controls.Add(table);
        LoadPreferences(); RefreshScreens(); loading = false; UpdateTarget();
        slot.SelectedIndexChanged += (_, _) => { UpdateTarget(); SavePreferences(); };
        port.ValueChanged += (_, _) => { UpdateTarget(); SavePreferences(); };
        address.TextChanged += (_, _) => SavePreferences();
        quality.SelectedIndexChanged += (_, _) => SavePreferences();
        encoder.SelectedIndexChanged += (_, _) => SavePreferences();
        refresh.Click += (_, _) => RefreshScreens();
        start.Click += (_, _) => Launch(false); test.Click += (_, _) => Launch(true);
        stop.Click += (_, _) => { status.Text = "正在停止共享…"; running?.Cancel(); };
        FormClosing += async (_, e) =>
        {
            if (closing) return;
            if (active is { IsCompleted: false })
            {
                e.Cancel = true; Enabled = false; running?.Cancel();
                await active; closing = true; Close();
            }
        };
    }
    void UpdateTarget() => target.Text = $"{(int)port.Value + slot.SelectedIndex}";
    void RefreshScreens()
    {
        try
        {
            var name = (screens.SelectedItem as DesktopOutput)?.Name;
            screens.Items.Clear(); screens.Items.AddRange(DesktopOutputs.List().Cast<object>().ToArray());
            screens.SelectedIndex = screens.Items.Count == 0 ? -1 : 0;
            for (int i = 0; i < screens.Items.Count; i++) if (screens.Items[i] is DesktopOutput item && item.Name == name) screens.SelectedIndex = i;
            if (screens.Items.Count == 0) status.Text = "未找到可共享屏幕，请连接显示器后刷新。";
        }
        catch { status.Text = "无法读取本机屏幕，请在本地桌面登录后刷新。"; }
    }
    void LoadPreferences()
    {
        try
        {
            var p = JsonSerializer.Deserialize<Preferences>(File.ReadAllText(SettingsPath));
            if (p is null) return;
            if (IPAddress.TryParse(p.Receiver, out var ip) && MediaSender.IsLocalAddress(ip)) address.Text = ip.ToString();
            if (p.BasePort is >= 1 and <= 65532) port.Value = p.BasePort;
            slot.SelectedIndex = Math.Clamp(p.Slot - 1, 0, 3);
            quality.SelectedIndex = Math.Clamp(p.Quality, 0, 3);
            encoder.SelectedIndex = Math.Clamp(p.Encoder, 0, 5);
        }
        catch { /* Missing or damaged preferences use defaults. */ }
    }
    void SavePreferences()
    {
        if (loading || !IPAddress.TryParse(address.Text, out var ip) || !MediaSender.IsLocalAddress(ip)) return;
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(SettingsPath)!);
            var value = new Preferences(ip.ToString(), (int)port.Value, slot.SelectedIndex + 1, quality.SelectedIndex, encoder.SelectedIndex);
            File.WriteAllText(SettingsPath + ".tmp", JsonSerializer.Serialize(value));
            File.Move(SettingsPath + ".tmp", SettingsPath, true);
        }
        catch { status.Text = "偏好暂时无法保存，仍可正常共享。"; }
    }
    void Launch(bool testing)
    {
        if (running is not null) return;
        var hostText = address.Text.Trim();
        // Require canonical dotted IPv4; reject abbreviated/numeric IP spellings.
        if (!IPAddress.TryParse(hostText, out var ip) || !MediaSender.IsLocalAddress(ip) || ip.ToString() != hostText)
        { status.Text = "请填写私网或回环 IPv4 地址，例如 192.168.1.100。"; return; }
        if (secret.Text.Length != 0 && (secret.Text.Length is < 10 or > 64 || secret.Text.Any(c => c < '!' || c > '~' || "&?#%".Contains(c))))
        { status.Text = "口令须为10至64位英文、数字或安全符号，不能含空白及 & ? # %。"; return; }
        if (!testing && screens.SelectedItem is not DesktopOutput) { status.Text = "请选择可共享屏幕。"; return; }
        var modes = new[] { new CastMode(1920,1080,60,8,"1080p 60帧"), new CastMode(1920,1080,30,5,"1080p 30帧"), new CastMode(2560,1440,60,14,"2K 60帧"), new CastMode(2560,1440,30,9,"2K 30帧") };
        var sender = new MediaSender(ip, (int)port.Value + slot.SelectedIndex, modes[quality.SelectedIndex], testing ? null : (DesktopOutput)screens.SelectedItem!, Encoders[encoder.SelectedIndex], secret.Text, testing ? 5 : null);
        SavePreferences(); running = new(); SetBusy(true);
        active = Run(sender, running.Token);
    }
    void SetBusy(bool busy)
    {
        foreach (var c in new Control[] {address, port, slot, screens, quality, encoder, secret, refresh, start, test}) c.Enabled = !busy;
        stop.Enabled = busy;
    }
    async Task Run(MediaSender sender, CancellationToken token)
    {
        try
        {
            await Task.Run(() => sender.RunAsync(message =>
            {
                if (!IsDisposed && IsHandleCreated) BeginInvoke((Action)(() => status.Text = message));
            }, token));
        }
        catch (OperationCanceledException) { status.Text = "共享已停止。"; }
        catch (FileNotFoundException) { status.Text = "未找到同目录 ffmpeg.exe，请完整解压发送端压缩包。"; }
        catch (InvalidOperationException e)
        {
            // Only application-owned messages may cross the UI boundary.
            status.Text = MediaSender.SafeFailure(e);
        }
        catch { status.Text = "无法启动共享，请检查发送端文件、屏幕与系统权限。"; }
        finally { running?.Dispose(); running = null; SetBusy(false); }
    }
}

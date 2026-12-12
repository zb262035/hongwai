namespace HongwaiHotkey;

// This form is shown only when the user opens hongwai-hotkey.exe explicitly.
internal sealed class SettingsForm : Form
{
    private readonly Label endpoint = new() { AutoSize = true, ForeColor = Color.FromArgb(25, 83, 116) };
    private readonly Label state = new() { AutoSize = true };
    private readonly TextBox input = new() { Width = 488, UseSystemPasswordChar = true, MaxLength = 2048 };
    private readonly CheckBox relocate = new() { AutoSize = true, Text = "仅更新已配对设备的导播地址", Visible = false };
    private readonly Label help = new() { AutoSize = true, MaximumSize = new Size(482, 0), Margin = new Padding(3, 10, 3, 6) };
    private readonly Label pin = new() { AutoSize = true, MaximumSize = new Size(488, 0), ForeColor = Color.FromArgb(25, 83, 116) };
    private Pairing? current;
    private readonly Label feedback = new() { AutoSize = true, MaximumSize = new Size(485, 0) };
    private readonly Button save = new() { Text = "验证并保存", Width = 122, Height = 36 };
    private readonly Button remove = new() { Text = "解除本机配对", Width = 135, Height = 36 };
    private readonly Button exit = new() { Text = "退出热键程序", Width = 135, Height = 36 };
    private readonly Action<Pairing?> replace;

    internal SettingsForm(Action<Pairing?> replace, Action stop)
    {
        this.replace = replace;
        Text = "导播热键 · 设备配对";
        StartPosition = FormStartPosition.CenterScreen;
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        AutoScaleMode = AutoScaleMode.Dpi;
        Font = new Font("Microsoft YaHei UI", 10);
        BackColor = Color.White;
        ClientSize = new Size(550, 480);
        var panel = new FlowLayoutPanel {
            Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, WrapContents = false,
            Padding = new Padding(24, 20, 20, 16), AutoScroll = true
        };
        var title = new Label {
            Text = "连接导播台", Font = new Font(Font, FontStyle.Bold), AutoSize = true,
            Margin = new Padding(3, 0, 3, 10)
        };
        var actions = new FlowLayoutPanel { AutoSize = true, Margin = new Padding(0, 10, 0, 10) };
        actions.Controls.AddRange([save, remove, exit]);
        var hint = new Label {
            AutoSize = true, MaximumSize = new Size(482, 0), ForeColor = Color.DimGray,
            Margin = new Padding(3, 16, 3, 0),
            Text = "关闭此窗口后，已配对的热键继续在后台工作。按键由导播台分配，操作结果只在导播台显示。再次双击热键程序可返回这里。"
        };
        panel.Controls.AddRange([title, endpoint, state, relocate, help, input, pin, actions, feedback, hint]);
        Controls.Add(panel);
        save.Click += Save;
        input.TextChanged += (_, _) => Preview();
        relocate.CheckedChanged += (_, _) => ChangeMode();
        ChangeMode();
        remove.Click += Remove;
        exit.Click += (_, _) => stop();
        AcceptButton = save;
    }

    internal void UpdateConnection(Pairing? pairing, string status)
    {
        if (current != pairing)
        {
            current = pairing;
            relocate.Visible = current != null;
            relocate.Checked = false;
            ChangeMode();
        }
        endpoint.Text = pairing == null ? "未设置导播地址" : $"{pairing.Host} · {pairing.Port}    设备 {pairing.DeviceId[..8]}";
        state.Text = status;
        remove.Enabled = pairing != null && save.Enabled;
    }

    private void ChangeMode()
    {
        bool moving = relocate.Checked && current != null;
        input.Clear();
        input.UseSystemPasswordChar = !moving;
        help.Text = moving ? "输入新地址和端口。配对身份和原证书指纹将保持不变。"
                           : "粘贴现场导播提供的完整配对信息，核对下方证书指纹后保存。";
        if (moving) input.Text = $"{current!.Host}:{current.Port}";
        feedback.Text = "";
        Preview();
    }

    private Pairing Candidate() => relocate.Checked && current != null
        ? current.WithEndpoint(input.Text.Trim()) : Pairing.Parse(input.Text.Trim());

    private void Preview()
    {
        try
        {
            var pairing = input.TextLength == 0 ? current : Candidate();
            pin.Text = pairing == null ? "" : $"SHA-256 · {pairing.Fingerprint[..32]}\n{pairing.Fingerprint[32..]}";
        }
        catch (Exception e) when (e is FormatException or System.Text.Json.JsonException)
        {
            pin.Text = "";
        }
    }

    private async void Save(object? sender, EventArgs args)
    {
        save.Enabled = remove.Enabled = relocate.Enabled = input.Enabled = false;
        feedback.ForeColor = Color.FromArgb(25, 83, 116);
        feedback.Text = "正在核对证书和设备授权…";
        try
        {
            var next = Candidate();
            input.Clear();
            using var client = new Connection(next);
            _ = await client.Config();
            if (IsDisposed) return;
            next.Save(HotkeyLauncher.SettingsPath);
            replace(next);
            UpdateConnection(next, "正在同步快捷键");
            feedback.Text = "配对已保存，可以关闭此窗口。";
        }
        catch (FormatException) { Error(relocate.Checked ? "地址格式应为私网 IPv4 加端口，例如 192.168.1.5:35892。" : "配对信息格式不正确，请从导播台重新复制。"); }
        catch (System.Text.Json.JsonException) { Error("请粘贴完整配对信息。"); }
        catch { Error("配对失败。请检查网络、地址、证书指纹及设备授权，原有配对保持不变。"); }
        finally
        {
            if (!IsDisposed)
            {
                if (!relocate.Checked) input.Clear();
                save.Enabled = relocate.Enabled = input.Enabled = true;
                remove.Enabled = current != null;
            }
        }
    }

    private void Remove(object? sender, EventArgs args)
    {
        if (MessageBox.Show(this, "解除后会立即注销本机热键。导播台仍可单独吊销设备授权。",
                "解除配对", MessageBoxButtons.OKCancel) != DialogResult.OK) return;
        try
        {
            File.Delete(HotkeyLauncher.SettingsPath);
            replace(null);
            UpdateConnection(null, "已解除配对");
            input.Clear();
            feedback.Text = "";
        }
        catch { Error("无法删除配对文件，请检查当前用户权限。"); }
    }

    private void Error(string text)
    {
        if (IsDisposed) return;
        feedback.ForeColor = Color.Firebrick;
        feedback.Text = text;
    }
}

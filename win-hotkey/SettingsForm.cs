namespace HongwaiHotkey;

// This form is shown only when the user opens hongwai-hotkey.exe explicitly.
internal sealed class SettingsForm : Form
{
    private readonly Label endpoint = new() { AutoSize = true, ForeColor = Color.FromArgb(25, 83, 116) };
    private readonly Label state = new() { AutoSize = true };
    private readonly TextBox input = new() { Width = 488, UseSystemPasswordChar = true, MaxLength = 2048 };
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
        ClientSize = new Size(550, 400);
        var panel = new FlowLayoutPanel {
            Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, WrapContents = false,
            Padding = new Padding(24, 20, 20, 16), AutoScroll = true
        };
        var title = new Label {
            Text = "连接导播台", Font = new Font(Font, FontStyle.Bold), AutoSize = true,
            Margin = new Padding(3, 0, 3, 10)
        };
        var help = new Label {
            Text = "粘贴导播台生成的完整配对信息。仅接受来自现场导播的配对信息。",
            AutoSize = true, MaximumSize = new Size(482, 0), Margin = new Padding(3, 20, 3, 6)
        };
        var actions = new FlowLayoutPanel { AutoSize = true, Margin = new Padding(0, 10, 0, 10) };
        actions.Controls.AddRange([save, remove, exit]);
        var hint = new Label {
            AutoSize = true, MaximumSize = new Size(482, 0), ForeColor = Color.DimGray,
            Margin = new Padding(3, 16, 3, 0),
            Text = "关闭此窗口后，已配对的热键继续在后台工作。按键由导播台分配，操作结果只在导播台显示。再次双击热键程序可返回这里。"
        };
        panel.Controls.AddRange([title, endpoint, state, help, input, actions, feedback, hint]);
        Controls.Add(panel);
        save.Click += Save;
        remove.Click += Remove;
        exit.Click += (_, _) => stop();
        AcceptButton = save;
    }

    internal void UpdateConnection(Pairing? pairing, string status)
    {
        endpoint.Text = pairing == null ? "未设置导播地址" : $"{pairing.Host} · {pairing.Port}    设备 {pairing.DeviceId[..8]}";
        state.Text = status;
        remove.Enabled = pairing != null && save.Enabled;
    }

    private async void Save(object? sender, EventArgs args)
    {
        string payload = input.Text.Trim();
        input.Clear();
        save.Enabled = remove.Enabled = false;
        feedback.ForeColor = Color.FromArgb(25, 83, 116);
        feedback.Text = "正在核对证书和设备授权…";
        try
        {
            var next = Pairing.Parse(payload);
            using var client = new Connection(next);
            _ = await client.Config();
            if (IsDisposed) return;
            next.Save(HotkeyLauncher.SettingsPath);
            replace(next);
            feedback.Text = "配对已保存，可以关闭此窗口。";
            UpdateConnection(next, "正在同步快捷键");
        }
        catch (FormatException) { Error("配对信息格式不正确，请从导播台重新复制。"); }
        catch (System.Text.Json.JsonException) { Error("请粘贴完整配对信息。"); }
        catch { Error("配对失败。请检查网络、地址、证书指纹及设备授权，原有配对保持不变。"); }
        finally { if (!IsDisposed) save.Enabled = true; }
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

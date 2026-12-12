using System.Diagnostics;
using System.Net;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.IO.Pipes;
using System.Security.Principal;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Runtime.InteropServices;
using Microsoft.Win32;

namespace HongwaiSenderTray;

static class Program
{
    [STAThread] static void Main(string[] args)
    {
        ApplicationConfiguration.Initialize();
        HotkeyLauncher.StartIfPaired();
        var name = "HongwaiSenderTray-" + WindowsIdentity.GetCurrent().User!.Value;
        using var mutex = new Mutex(true, @"Global\" + name, out bool first);
        if (!first) { try { using var pipe = new NamedPipeClientStream(".", name, PipeDirection.Out); pipe.Connect(2500); pipe.WriteByte(1); } catch { } return; }
        using var form = new TrayForm(args.Contains("--minimized"));
        _ = form.Handle;
        var cancel = new CancellationTokenSource();
        _ = Task.Run(async () => { while (!cancel.IsCancellationRequested) { try { using var pipe = new NamedPipeServerStream(name, PipeDirection.In, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly); await pipe.WaitForConnectionAsync(cancel.Token); var command = new byte[1]; if (await pipe.ReadAsync(command, cancel.Token) == 1 && command[0] == 1) form.BeginInvoke(form.Reveal); } catch (OperationCanceledException) { break; } catch { await Task.Delay(500); } } });
        Application.Run(form); cancel.Cancel(); mutex.ReleaseMutex();
    }
}

record Settings(int port = 21128, bool rememberPassword = true);

// Closing this handle kills every member, including descendants, even if the UI crashes.
sealed class SenderJob : IDisposable
{
    IntPtr handle;
    [StructLayout(LayoutKind.Sequential)] struct Basic { public long a,b; public uint flags; public UIntPtr min,max; public uint active; public UIntPtr affinity; public uint priority,scheduling; }
    [StructLayout(LayoutKind.Sequential)] struct Io { public ulong a,b,c,d,e,f; }
    [StructLayout(LayoutKind.Sequential)] struct Extended { public Basic basic; public Io io; public UIntPtr a,b,c,d; }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern IntPtr CreateJobObject(IntPtr attributes, string? name);
    [DllImport("kernel32.dll")] static extern bool SetInformationJobObject(IntPtr job, int type, ref Extended info, uint size);
    [DllImport("kernel32.dll")] static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    public SenderJob(Process process) { handle = CreateJobObject(IntPtr.Zero,null); var info = new Extended(); info.basic.flags = 0x2000; if (handle == IntPtr.Zero || !SetInformationJobObject(handle,9,ref info,(uint)Marshal.SizeOf<Extended>()) || !AssignProcessToJobObject(handle,process.Handle)) { Dispose(); throw new InvalidOperationException("无法建立进程保活边界"); } }
    public void Dispose() { if (handle != IntPtr.Zero) { CloseHandle(handle); handle=IntPtr.Zero; } }
}

sealed class SenderService : IDisposable
{
    public event Action<string>? Line;
    public Process? Child { get; private set; }
    SenderJob? job;
    public static bool PortBusy(int port) => IPGlobalProperties.GetIPGlobalProperties().GetActiveTcpListeners().Any(x=>x.Port==port);
    public void Start(int port, string password)
    {
        if (PortBusy(port)) throw new InvalidOperationException($"端口 {port} 已被其他程序占用，请修改端口；已停止自动重试。");
        var p = new Process { StartInfo = new ProcessStartInfo(Path.Combine(AppContext.BaseDirectory,"hongwai-sender.exe")) { Arguments=$"--port {port} --password-stdin", WorkingDirectory=AppContext.BaseDirectory, CreateNoWindow=true, UseShellExecute=false, RedirectStandardInput=true, RedirectStandardOutput=true, RedirectStandardError=true, StandardInputEncoding=new UTF8Encoding(false), StandardOutputEncoding=Encoding.UTF8, StandardErrorEncoding=Encoding.UTF8 } };
        Child=p;
        // No raw child output is persisted: only recognized, non-secret status fields reach the UI.
        p.OutputDataReceived += (_,e)=> { if(e.Data!=null) Line?.Invoke(e.Data); };
        p.ErrorDataReceived += (_,e)=> { if(e.Data!=null) Line?.Invoke(e.Data); };
        try { p.Start(); job=new SenderJob(p); p.BeginOutputReadLine(); p.BeginErrorReadLine(); p.StandardInput.Write(password+"\n"); p.StandardInput.Close(); }
        catch { Dispose(); throw; }
    }
    public void Dispose() { var p=Child; Child=null; if(p!=null) { try { if(!p.HasExited) { p.CloseMainWindow(); if(!p.WaitForExit(300)) p.Kill(true); p.WaitForExit(3000); } } catch { } finally { job?.Dispose(); job=null; p.Dispose(); } } }
}

sealed class TrayForm : Form
{
    readonly string directory=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"HongwaiSenderTray");
    const string RunKey=@"Software\Microsoft\Windows\CurrentVersion\Run";
    readonly NumericUpDown port=new() { Minimum=1,Maximum=65535,Value=21128,Width=180 };
    readonly TextBox password=new() { UseSystemPasswordChar=true,Width=330,MaxLength=128 };
    readonly CheckBox remember=new() { Text="记住密码（开机自动启动与断线自愈需要）",Checked=true,AutoSize=true };
    readonly CheckBox autorun=new() { Text="开机自动启动",AutoSize=true };
    readonly Label status=new() { AutoSize=true }, address=new() { AutoSize=true,Text="等待发送服务报告局域网地址" }, display=new() { AutoSize=true,Text="远端屏幕编号：等待连接" };
    readonly NotifyIcon tray=new() { Icon=SystemIcons.Application,Visible=true };
    readonly ToolStripMenuItem menuStatus=new() { Enabled=false }, menuAuto=new("开机自动启动") { CheckOnClick=true };
    readonly System.Windows.Forms.Timer timer=new() { Interval=250 };
    SenderService? service;
    bool wanted, exiting, hiddenNotice, ready, starting, loading=true;
    int failures, activePort;
    string activePassword="", lan="";
    DateTime started, retryAt;
    public TrayForm(bool minimized)
    {
        Text="鸿外发送端 · 状态与设置"; ClientSize=new(520,390); FormBorderStyle=FormBorderStyle.FixedDialog; MaximizeBox=false;
        var layout=new FlowLayoutPanel { Dock=DockStyle.Fill,FlowDirection=FlowDirection.TopDown,WrapContents=false,Padding=new Padding(20),AutoScroll=true };
        Controls.Add(layout);
        foreach(Control c in new Control[]{status,address,Button("一键复制",CopyAddress),display,new Label {Text="监听端口（1～65535）",AutoSize=true},port,new Label {Text="连接密码（至少 6 位，不含换行）",AutoSize=true},password,remember,autorun,Button("保存并启动 / 重启",SaveStart),Button("停止发送",Stop),Button("隐藏到托盘",HideTray)}) layout.Controls.Add(c);
        var menu=new ContextMenuStrip(); menu.Items.Add(menuStatus); menu.Items.Add("显示状态与设置",null,(_,_)=>Reveal()); menu.Items.Add("复制本机地址",null,(_,_)=>CopyAddress()); menu.Items.Add("重启发送服务",null,(_,_)=>SaveStart()); menu.Items.Add(menuAuto); menu.Items.Add("安全退出",null,(_,_)=>ExitSafely()); tray.ContextMenuStrip=menu; tray.DoubleClick+=(_,_)=>Reveal();
        autorun.CheckedChanged+=(_,_)=> { if(!loading) SetAuto(autorun.Checked); }; menuAuto.CheckedChanged+=(_,_)=> { if(!loading) SetAuto(menuAuto.Checked); };
        remember.CheckedChanged+=(_,_)=> { if(!loading && !remember.Checked) { try { File.Delete(SecretPath); Directory.CreateDirectory(directory); File.WriteAllText(ConfigPath,JsonSerializer.Serialize(new Settings((int)port.Value,false))); } catch { MessageBox.Show("无法删除已保存密码，请检查文件权限。"); } } };
        try { var config=JsonSerializer.Deserialize<Settings>(File.ReadAllText(ConfigPath)); if(config!=null) { if(config.port is >=1 and <=65535) port.Value=config.port; remember.Checked=config.rememberPassword; } if(remember.Checked && File.Exists(SecretPath)) { var clear=ProtectedData.Unprotect(File.ReadAllBytes(SecretPath),null,DataProtectionScope.CurrentUser); try { password.Text=Encoding.UTF8.GetString(clear); } finally { CryptographicOperations.ZeroMemory(clear); } } } catch { }
        using(var key=Registry.CurrentUser.OpenSubKey(RunKey)) autorun.Checked=menuAuto.Checked=key?.GetValue("HongwaiSenderTray") is string;
        loading=false; SetStatus("已停止");
        Resize+=(_,_)=> { if(WindowState==FormWindowState.Minimized) HideTray(); };
        FormClosing+=(_,e)=> { if(!exiting) { e.Cancel=true; HideTray(); } };
        Shown+=(_,_)=> { if(minimized && ValidPassword(password.Text)) { HideTray(); Opacity=1; SaveStart(); } else if(minimized) { Reveal(); MessageBox.Show(this,"请先输入并保存连接密码，才能在后台自动启动。","首次设置"); } };
        timer.Tick+=(_,_)=>TickService(); timer.Start();
    }
    string ConfigPath=>Path.Combine(directory,"config.json"); string SecretPath=>Path.Combine(directory,"secret.dpapi");
    static bool ValidPassword(string value)=>value.EnumerateRunes().Count() is >=6 and <=128 && !value.Contains('\n') && !value.Contains('\r');
    static Button Button(string text,Action action) { var b=new Button {Text=text,AutoSize=true}; b.Click+=(_,_)=>action(); return b; }
    public void Reveal() { Opacity=1; ShowInTaskbar=true; Show(); WindowState=FormWindowState.Normal; Activate(); }
    void HideTray() { ShowInTaskbar=false; Hide(); if(!hiddenNotice) { hiddenNotice=true; Balloon("已隐藏到右下角托盘，发送服务继续运行。双击托盘图标可打开设置。"); } }
    void Balloon(string text)=>tray.ShowBalloonTip(4000,"鸿外发送端",text,ToolTipIcon.Info);
    void SetStatus(string text) { status.Text=menuStatus.Text="状态："+text; tray.Text=menuStatus.Text[..Math.Min(63,menuStatus.Text.Length)]; }
    void CopyAddress() { if(lan.Length>0) Clipboard.SetText(lan); else MessageBox.Show(this,"尚未解析到局域网地址，请先启动服务。"); }
    void SetAuto(bool enabled) { try { using var key=Registry.CurrentUser.CreateSubKey(RunKey); if(enabled) key.SetValue("HongwaiSenderTray",$"\"{Environment.ProcessPath}\" --minimized"); else key.DeleteValue("HongwaiSenderTray",false); loading=true; autorun.Checked=menuAuto.Checked=enabled; loading=false; } catch { MessageBox.Show(this,"开机自启设置失败，请检查当前用户注册表权限。"); } }
    void SaveStart()
    {
        if(!ValidPassword(password.Text)) { Reveal(); MessageBox.Show(this,"密码至少 6 位，且不能包含换行符。"); return; }
        try { Directory.CreateDirectory(directory); if(remember.Checked) { var bytes=Encoding.UTF8.GetBytes(password.Text); try { File.WriteAllBytes(SecretPath,ProtectedData.Protect(bytes,null,DataProtectionScope.CurrentUser)); } finally { CryptographicOperations.ZeroMemory(bytes); } } else File.Delete(SecretPath); File.WriteAllText(ConfigPath,JsonSerializer.Serialize(new Settings((int)port.Value,remember.Checked))); }
        catch { MessageBox.Show(this,"保存设置失败，请检查当前用户目录权限。"); return; }
        Stop(); activePort=(int)port.Value; activePassword=password.Text; failures=0; wanted=true; StartService();
    }
    void Stop() { wanted=false; service?.Dispose(); service=null; activePassword=""; ready=false; lan=""; address.Text="等待发送服务报告局域网地址"; display.Text="远端屏幕编号：等待连接"; SetStatus("已停止"); }
    void StartService()
    {
        if(!wanted || starting) return; starting=true;
        try { if(SenderService.PortBusy(activePort)) { wanted=false; SetStatus("异常"); Balloon($"端口 {activePort} 已被其他程序占用，已停止重试，请修改端口。"); return; }
            service=new SenderService(); var current=service; ready=false; lan=""; SetStatus("正在启动…");
            service.Line+=line=> { try { BeginInvoke(()=> { if(service!=current) return; var match=Regex.Match(line,@"LAN\s+(\d{1,3}(?:\.\d{1,3}){3}):(\d+)"); if(match.Success && int.TryParse(match.Groups[2].Value,out int parsed) && parsed==activePort && IPAddress.TryParse(match.Groups[1].Value,out var ip) && !IPAddress.IsLoopback(ip)) { if(lan.Length==0) { lan=$"{ip}:{activePort}"; address.Text="本机局域网地址："+lan; } } var remote=Regex.Match(line,@"remote_display=([\w.-]{1,80})"); if(remote.Success) display.Text="远端屏幕编号："+remote.Groups[1].Value; }); } catch { } };
            service.Start(activePort,activePassword); started=DateTime.UtcNow;
        } catch { service?.Dispose(); service=null; ScheduleRetry(); } finally { starting=false; }
    }
    void ScheduleRetry() { if(!wanted) return; if(failures>=5) { wanted=false; SetStatus("异常"); Balloon("发送服务连续恢复失败，已停止重试。请检查端口与程序文件，再手动启动。"); return; } int[] delay={2,4,8,15,30}; retryAt=DateTime.UtcNow.AddSeconds(delay[failures++]); SetStatus("正在自动恢复…"); }
    void TickService()
    {
        if(!wanted || starting) return;
        if(service?.Child is Process child) {
            if(child.HasExited || (!ready && DateTime.UtcNow-started>TimeSpan.FromSeconds(20))) { service.Dispose(); service=null; ScheduleRetry(); return; }
            if(!ready && lan.Length>0 && SenderService.PortBusy(activePort)) { ready=true; SetStatus($"运行中（端口 {activePort}）"); Balloon(failures>0?"发送服务已自动恢复。":"发送服务已就绪。"); }
            if(ready && DateTime.UtcNow-started>=TimeSpan.FromSeconds(60)) failures=0;
        } else if(DateTime.UtcNow>=retryAt) StartService();
    }
    void ExitSafely() { if(MessageBox.Show(this,"确定安全退出并停止发送服务？","安全退出",MessageBoxButtons.YesNo,MessageBoxIcon.Question)!=DialogResult.Yes) return; exiting=true; Stop(); Close(); }
    protected override void Dispose(bool disposing) { if(disposing) { wanted=false; timer.Stop(); timer.Dispose(); service?.Dispose(); tray.Visible=false; tray.Dispose(); } base.Dispose(disposing); }
}

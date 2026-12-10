using System.IO.Pipes;
using System.Security.Principal;

namespace HongwaiStudio;

internal static class Program
{
    [STAThread]
    static void Main(string[] args)
    {
        Application.SetHighDpiMode(HighDpiMode.PerMonitorV2);
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException);
        Application.ThreadException += (_, _) => FriendlyError();
        AppDomain.CurrentDomain.UnhandledException += (_, _) => FriendlyError();
        string identity = WindowsIdentity.GetCurrent().User!.Value;
        string name = "HongwaiStudio-" + identity;
        using var mutex = new Mutex(true, @"Local\" + name, out bool first);
        if (!first)
        {
            try
            {
                using var client = new NamedPipeClientStream(".", name, PipeDirection.Out, PipeOptions.CurrentUserOnly);
                client.Connect(2000);
                using var writer = new StreamWriter(client);
                writer.WriteLine("activate");
            }
            catch { MessageBox.Show("主控台已启动，但暂时无法激活窗口。请从托盘打开。", "声纹智能导播一体台"); }
            return;
        }
        using var form = new MainForm(args.Contains("--minimized", StringComparer.OrdinalIgnoreCase));
        using var cancel = new CancellationTokenSource();
        var activation = Task.Run(async () =>
        {
            while (!cancel.IsCancellationRequested)
            {
                try
                {
                    using var server = new NamedPipeServerStream(name, PipeDirection.In, 1,
                        PipeTransmissionMode.Byte, PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly);
                    await server.WaitForConnectionAsync(cancel.Token);
                    using var reader = new StreamReader(server);
                    var buffer = new char[9];
                    int count = await reader.ReadAsync(buffer.AsMemory(), cancel.Token).AsTask().WaitAsync(TimeSpan.FromSeconds(2));
                    if (new string(buffer, 0, count).Trim() == "activate" && form.IsHandleCreated)
                        form.BeginInvoke(form.ShowConsole);
                }
                catch (OperationCanceledException) { break; }
                catch { }
            }
        });
        Application.Run(form);
        cancel.Cancel();
    }

    static void FriendlyError() => MessageBox.Show("程序发生异常，请安全退出后重试，并查看日志目录。", "声纹智能导播一体台", MessageBoxButtons.OK, MessageBoxIcon.Error);
}

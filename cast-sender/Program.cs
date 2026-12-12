namespace HongwaiCast;
internal static class Program
{
    [STAThread]
    static void Main()
    {
        ApplicationConfiguration.Initialize();
        // Launch before the capture job. Both sender apps share the companion.
        HotkeyLauncher.StartIfPaired();
        Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException);
        Application.ThreadException += (_, _) => MessageBox.Show("操作未能完成，请关闭发送端后重新打开。", "高速投屏发送端");
        try { WorkerJob.ProtectLifetime(); Application.Run(new SenderForm()); }
        catch { MessageBox.Show("发送端无法启动，请检查系统权限后重新打开。", "高速投屏发送端"); }
    }
}

using System.Diagnostics;
using System.Security.Principal;

// Shared by the two sender entry points. The companion never receives their
// screen, connection passwords, or capture job handles.
internal static class HotkeyLauncher
{
    internal static string MutexName => @"Local\HongwaiHotkey.v1." + WindowsIdentity.GetCurrent().User!.Value;
    internal static string SettingsPath => Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        "HongwaiHotkey", "pairing.dpapi");

    internal static void StartIfPaired()
    {
        try
        {
            var exe = Path.Combine(AppContext.BaseDirectory, "hongwai-hotkey.exe");
            if (!File.Exists(SettingsPath) || !File.Exists(exe)) return;
            if (Mutex.TryOpenExisting(MutexName, out var existing))
            {
                existing.Dispose();
                return;
            }
            using var process = Process.Start(new ProcessStartInfo(exe, "--background")
            {
                UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = AppContext.BaseDirectory
            });
        }
        catch
        {
            // Screen sharing remains independent of optional hotkey pairing.
        }
    }
}

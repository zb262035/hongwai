using System.Diagnostics;
using System.IO.Pipes;
using System.Net;
using System.Net.Http.Json;
using System.Net.NetworkInformation;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text.Json;

namespace HongwaiStudio;

internal sealed class ServiceHost : IDisposable
{
    public const string Origin = "http://127.0.0.1:35889";
    public static readonly string AppRoot = ResolveAppRoot();
    public static string Root => AppRoot;
    public string DataRoot { get; } = Environment.GetEnvironmentVariable("HONGWAI_DESKTOP_DATA_DIR") is string custom && !string.IsNullOrWhiteSpace(custom)
        ? Path.GetFullPath(custom)
        : string.Equals(AppRoot, @"C:\hongwai-next", StringComparison.OrdinalIgnoreCase)
            ? AppRoot : Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "HongwaiStudio");
    public string LogDirectory => Path.Combine(DataRoot, "logs", "desktop-shell");
    static string ResolveAppRoot()
    {
        for (DirectoryInfo? dir = new DirectoryInfo(AppContext.BaseDirectory); dir != null; dir = dir.Parent)
            if (File.Exists(Path.Combine(dir.FullName, "scripts", "run_director_stack.py"))) return dir.FullName;
        throw new InvalidOperationException("无法定位应用目录：缺少 scripts/run_director_stack.py，请完整解压或重新安装主程序。");
    }
    static string ResolvePython()
    {
        foreach (string path in new[] { Path.Combine(AppRoot, "python-env", "python.exe"), @"C:\hongwai-next-tools\python-env\python.exe" })
            if (File.Exists(path)) return path;
        throw new InvalidOperationException("未找到 Python 解释器，请安装包含 python-env/python.exe 的完整发行包。");
    }
    string pipe = "HongwaiShutdown-" + Guid.NewGuid().ToString("N");
    readonly CookieContainer cookies = new();
    readonly HttpClient http;
    Process? process;
    IntPtr job;
    string? control, operatorToken;
    bool stopping;
    int recognitionPid;
    readonly SemaphoreSlim lifecycleGate = new(1);
    readonly SemaphoreSlim authGate = new(1);
    public bool ModelsMissing => !Directory.Exists(Path.Combine(Root, "models"));
    public string? Session => cookies.GetCookies(new Uri(Origin))["hongwai_next_session"]?.Value;
    public bool HasExited => process == null || process.HasExited;

    public ServiceHost()
    {
        Directory.CreateDirectory(LogDirectory);
        http = new HttpClient(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false, CookieContainer = cookies })
        { Timeout = TimeSpan.FromSeconds(3) };
        http.DefaultRequestHeaders.Add("Origin", Origin);
    }
    public void Log(string message) { try { File.AppendAllText(Path.Combine(LogDirectory, "shell.log"), DateTime.Now.ToString("s") + " " + message + Environment.NewLine); } catch { } }

    public async Task StartAsync()
    {
        await lifecycleGate.WaitAsync();
        try { await StartCoreAsync(); }
        catch { await StopCoreAsync(); throw; }
        finally { lifecycleGate.Release(); }
    }
    public async Task RestartAsync()
    {
        await lifecycleGate.WaitAsync();
        try
        {
            await StopCoreAsync();
            process?.Dispose(); process = null;
            stopping = false; recognitionPid = 0;
            pipe = "HongwaiShutdown-" + Guid.NewGuid().ToString("N");
            await StartCoreAsync();
        }
        catch { await StopCoreAsync(); throw; }
        finally { lifecycleGate.Release(); }
    }
    async Task StartCoreAsync()
    {
        var listeners = IPGlobalProperties.GetIPGlobalProperties().GetActiveTcpListeners();
        var occupied = listeners.Where(x => new[] {35888,35889,35890,35891}.Contains(x.Port)).Select(x => x.Port).Distinct().ToArray();
        if (occupied.Length > 0) throw new InvalidOperationException("端口已被现有服务占用：" + string.Join("、", occupied) + "。请先自行确认并关闭冲突服务；程序不会终止外部进程。");
        job = CreateJobObject(IntPtr.Zero, null);
        if (job == IntPtr.Zero) throw new InvalidOperationException("无法创建服务进程保护对象。");
        var limits = new JobLimits(); limits.Basic.LimitFlags = 0x2000;
        if (!SetInformationJobObject(job, 9, ref limits, (uint)Marshal.SizeOf<JobLimits>())) throw new InvalidOperationException("无法配置服务进程保护对象。");
        control = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));
        operatorToken = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));
        string? bridge = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));
        string python = ResolvePython();
        var info = new ProcessStartInfo(python)
        { WorkingDirectory = Root, UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true,
          RedirectStandardOutput = true, RedirectStandardError = true };
        foreach (string key in info.Environment.Keys.Where(k => k.StartsWith("HONGWAI_", StringComparison.OrdinalIgnoreCase)).ToArray()) info.Environment.Remove(key);
        foreach (string key in new[] { "HONGWAI_CAST_FFMPEG", "HONGWAI_CAST_LISTEN", "HONGWAI_OUTPUT_FPS" })
            if (Environment.GetEnvironmentVariable(key) is string value) info.Environment[key] = value;
        string castFfmpeg = Path.Combine(AppRoot, "dist", "cast-tools", "ffmpeg.exe");
        if (!info.Environment.ContainsKey("HONGWAI_CAST_FFMPEG") && File.Exists(castFfmpeg))
            info.Environment["HONGWAI_CAST_FFMPEG"] = castFfmpeg;
        info.Environment["HONGWAI_DESKTOP_DATA_DIR"] = DataRoot;
        info.Environment["PYTHONIOENCODING"] = "utf-8";
        foreach (var arg in new[] { "-m", "scripts.run_director_stack", "--tokens-from-stdin", "--restart-director", "--shutdown-pipe", pipe,
            "--python-exe", python, "--director-bin", Path.Combine(Root,"director-runtime","target","release","hongwai-director.exe"),
            "--state-dir", Path.Combine(DataRoot,"data","director"), "--deck-root", Path.Combine(DataRoot,"data","decks"),
            "--log-dir", Path.Combine(DataRoot,"logs","director-stack"), "--receiver-backend", "rustdesk", "--rustdesk-dll", Path.Combine(Root,"rustdesk-p0","target","release","librustdesk.dll"),
            "--rustdesk-profile-dir", Path.Combine(DataRoot,"data","field-rustdesk-profile") }) info.ArgumentList.Add(arg);
        if (!ModelsMissing && Environment.GetEnvironmentVariable("HONGWAI_PRELOAD_MODELS") != "0") info.ArgumentList.Add("--preload-models");
        process = Process.Start(info) ?? throw new InvalidOperationException("无法启动监督进程。");
        // Children cannot be spawned until stdin EOF. Assign job before provisioning.
        if (!AssignProcessToJobObject(job, process.Handle))
        { process.Kill(true); throw new InvalidOperationException("无法保护服务进程树，已中止启动。"); }
        process.OutputDataReceived += (_, _) => { }; process.ErrorDataReceived += (_, _) => { };
        process.BeginOutputReadLine(); process.BeginErrorReadLine();
        try { await process.StandardInput.WriteAsync(JsonSerializer.Serialize(new { control, @operator = operatorToken, bridge })); }
        finally { bridge = null; process.StandardInput.Close(); }
        for (int i = 0; i < 180; i++)
        {
            if (process.HasExited) throw new InvalidOperationException("服务启动失败，请查看 logs/director-stack/supervisor.log。");
            try { await LoginAsync(); return; } catch (HttpRequestException) { } catch (TaskCanceledException) { }
            await Task.Delay(500);
        }
        throw new InvalidOperationException("服务启动超时，请查看日志。");
    }

    public async Task LoginAsync()
    {
        await authGate.WaitAsync();
        try
        {
            if (stopping || HasExited || control == null) throw new InvalidOperationException("服务尚未就绪。");
            int owner = OwnedListener(35889);
            OwnedListener(35890);
            using var response = await http.PostAsJsonAsync(Origin + "/auth/session", new { token = control, operator_token = operatorToken });
            response.EnsureSuccessStatusCode();
            using var body = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
            if (Session == null || (body.RootElement.TryGetProperty("director_error", out var error) && error.ValueKind != JsonValueKind.Null))
                throw new HttpRequestException("服务身份或导播登录验证失败。");
            recognitionPid = owner;
        }
        finally { authGate.Release(); }
    }

    // An authenticated probe distinguishes a restarted Recognition session registry
    // from an explicit browser logout. An explicit logout is observed by MainForm.
    public Task<bool> SessionLostAsync()
    {
        if (HasExited || stopping) return Task.FromResult(false);
        int owner = OwnedListener(35889);
        return Task.FromResult(recognitionPid != 0 && owner != recognitionPid);
    }
    public async Task StopAsync()
    {
        await lifecycleGate.WaitAsync();
        try { await StopCoreAsync(); }
        finally { lifecycleGate.Release(); }
    }
    async Task StopCoreAsync()
    {
        if (stopping) return;
        stopping = true;
        await authGate.WaitAsync();
        try
        {
            if (process != null && !process.HasExited)
            {
                foreach (var path in new[] { "/api/director/control/disarm", "/auth/logout" })
                {
                    try { using var r = await http.PostAsJsonAsync(Origin + path, new { }); r.EnsureSuccessStatusCode(); Log(path + " 成功"); }
                    catch { Log(path + " 失败，未确认成功"); }
                }
                try
                {
                    using var client = new NamedPipeClientStream(".", pipe, PipeDirection.InOut, PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly);
                    await client.ConnectAsync(2000);
                    await client.WriteAsync("shutdown\n"u8.ToArray());
                    using var reader = new StreamReader(client);
                    string? ack = await reader.ReadLineAsync().WaitAsync(TimeSpan.FromSeconds(25));
                    Log(ack == "ok" ? "监督进程确认优雅停机" : "监督进程未确认停机");
                    await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(5));
                }
                catch { Log("优雅停机超时或失败，清理本程序拥有的进程树"); }
            }
        }
        finally
        {
            if (job != IntPtr.Zero) { CloseHandle(job); job = IntPtr.Zero; }
            if (process != null && !process.HasExited) { try { process.Kill(true); } catch { Log("进程树清理失败"); } }
            control = operatorToken = null;
            foreach (Cookie c in cookies.GetCookies(new Uri(Origin))) c.Expired = true;
            authGate.Release();
        }
    }
    public void Dispose() { if (job != IntPtr.Zero) CloseHandle(job); control = operatorToken = null; http.Dispose(); process?.Dispose(); }

    int OwnedListener(int port)
    {
        int size = 0;
        GetExtendedTcpTable(IntPtr.Zero, ref size, true, 2, 3, 0);
        IntPtr table = Marshal.AllocHGlobal(size);
        try
        {
            if (GetExtendedTcpTable(table, ref size, true, 2, 3, 0) != 0) throw new HttpRequestException("无法核验本地服务。");
            int count = Marshal.ReadInt32(table);
            for (int i = 0; i < count; i++)
            {
                IntPtr row = IntPtr.Add(table, 4 + i * 24);
                int networkPort = Marshal.ReadInt32(row, 8);
                int localPort = ((networkPort & 255) << 8) | ((networkPort >> 8) & 255);
                if (localPort != port || Marshal.ReadInt32(row) != 2) continue;
                int pid = Marshal.ReadInt32(row, 20);
                using var owner = Process.GetProcessById(pid);
                if (!IsProcessInJob(owner.Handle, job, out bool member) || !member)
                    throw new InvalidOperationException("端口被外部进程占用，已拒绝传送登录凭据。");
                return pid;
            }
            throw new HttpRequestException("本程序服务尚未监听。");
        }
        finally { Marshal.FreeHGlobal(table); }
    }
    [DllImport("iphlpapi.dll")] static extern uint GetExtendedTcpTable(IntPtr table, ref int size, bool order, int family, int tableClass, uint reserved);
    [DllImport("kernel32.dll")] static extern bool IsProcessInJob(IntPtr process, IntPtr job, out bool member);

    [StructLayout(LayoutKind.Sequential)] struct BasicLimits { public long ProcessTime, JobTime; public uint LimitFlags; public UIntPtr Min, Max; public uint Active; public UIntPtr Affinity; public uint Priority, Scheduling; }
    [StructLayout(LayoutKind.Sequential)] struct IoCounters { public ulong A,B,C,D,E,F; }
    [StructLayout(LayoutKind.Sequential)] struct JobLimits { public BasicLimits Basic; public IoCounters Io; public UIntPtr ProcessMemory, JobMemory, PeakProcess, PeakJob; }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern IntPtr CreateJobObject(IntPtr attributes, string? name);
    [DllImport("kernel32.dll")] static extern bool SetInformationJobObject(IntPtr job, int type, ref JobLimits limits, uint size);
    [DllImport("kernel32.dll")] static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
}

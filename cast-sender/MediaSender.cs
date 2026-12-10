using System.Diagnostics;
using System.Net;
using System.Net.Sockets;

namespace HongwaiCast;

internal sealed record CastMode(int Width, int Height, int Fps, int Mbps, string Label)
{
    public override string ToString() => Label;
}

internal sealed record MediaSender(IPAddress Receiver, int Port, CastMode Mode,
    DesktopOutput? Output, string Encoder, string Passphrase = "", int? DurationSeconds = null)
{
    private class SenderFailureException(string message) : InvalidOperationException(message);
    private sealed class EncoderUnavailableException(string message) : SenderFailureException(message);
    public static string SafeFailure(InvalidOperationException error) => error is SenderFailureException
        ? error.Message : "无法启动共享，请检查发送端文件、屏幕与系统权限。";

    public static string FindFfmpeg()
    {
        var file = Path.GetFullPath(Environment.GetEnvironmentVariable("HONGWAI_CAST_FFMPEG")
            ?? Path.Combine(AppContext.BaseDirectory, "ffmpeg.exe"));
        if (!File.Exists(file))
            throw new FileNotFoundException("请把支持 ddagrab、H.264 和 SRT 的 ffmpeg.exe 放到发送程序同一目录。");
        return file;
    }

    public static bool IsLocalAddress(IPAddress address)
    {
        if (address.AddressFamily != AddressFamily.InterNetwork) return false;
        var octet = address.GetAddressBytes();
        return !address.Equals(IPAddress.Broadcast) && (IPAddress.IsLoopback(address)
            || octet[0] == 10 || (octet[0] == 172 && octet[1] is >= 16 and <= 31)
            || (octet[0] == 192 && octet[1] == 168));
    }

    public async Task RunAsync(Action<string> status, CancellationToken cancellationToken)
    {
        if (Encoder != "auto")
        {
            await RunEncoderAsync(status, cancellationToken);
            return;
        }

        string[] encoders = Output?.VendorId switch
        {
            0x10de => ["h264_nvenc", "h264_mf", "libx264"],
            0x8086 => ["h264_qsv", "h264_mf", "libx264"],
            0x1002 => ["h264_amf", "h264_mf", "libx264"],
            _ => ["h264_mf", "libx264"]
        };
        for (int index = 0; index < encoders.Length; index++)
        {
            var sender = this with { Encoder = encoders[index] };
            try
            {
                await sender.RunEncoderAsync(status, cancellationToken);
                return;
            }
            catch (EncoderUnavailableException) when (index + 1 < encoders.Length)
            {
                status("当前显卡硬编不可用，已自动切换至下一编码方案。");
                await Task.Delay(750, cancellationToken);
            }
        }
    }

    private async Task RunEncoderAsync(Action<string> status, CancellationToken cancellationToken)
    {
        var ffmpeg = FindFfmpeg();
        using var job = new WorkerJob();
        bool testing = Output is null && DurationSeconds is not null;
        status(testing ? $"正在向 {Receiver}:{Port} 发送测试画面…" : $"正在连接接收端 {Receiver}:{Port}…");
        {
            bool sentFrames = false, capability = false, network = false, authentication = false;
            object gate = new();
            using var worker = CreateEncoder(ffmpeg, () =>
            {
                lock (gate) sentFrames = true;
                status(testing ? "本机已开始编码发送测试画面，请在导播台确认画面。"
                    : "本机已开始编码发送，请在导播台确认画面。");
            }, line =>
            {
                // Inspect only; never retain or expose stderr, URLs or credentials.
                lock (gate)
                {
                    authentication |= ContainsAny(line, "bad secret", "incorrect passphrase", "password", "wrong secret", "unsecure", "encryption", "crypto", "reject reason: 1010");
                    network |= ContainsAny(line, "srt://", "[srt", "connection", "timed out", "network", "no route", "broken pipe", "i/o error");
                    capability |= ContainsAny(line, "no capable devices", "cannot load", "unknown encoder", "encoder not found", "no such filter", "failed to create", "failed to initialize", "error initializing", "unsupported", "not supported", "no device", "access lost", "cannot init", "cannot open", "does not support", "failed to open", "codec not supported", "invalid argument", "common format", "error while opening encoder", "could not open encoder", "error reinitializing filters", "could not set output type");
                }
            });
            cancellationToken.ThrowIfCancellationRequested();
            // Inherited lifetime job covers creation; per-run job owns cleanup.
            job.Start(worker);
            try
            {
                worker.BeginErrorReadLine();
                worker.BeginOutputReadLine();
                await worker.WaitForExitAsync(cancellationToken);
                worker.WaitForExit(); // drain redirected callbacks before classifying
                cancellationToken.ThrowIfCancellationRequested();
                lock (gate)
                {
                    if (worker.ExitCode == 0 && sentFrames)
                    {
                        status(testing ? "5秒测试已结束，请在导播台确认是否收到测试画面。" : "共享已结束。");
                        return;
                    }
                    if (authentication) throw new SenderFailureException("投屏口令不匹配，请核对主控台口令。");
                    if (!sentFrames && capability && !authentication) throw new EncoderUnavailableException("当前采集或编码能力不可用，请尝试其他编码器或刷新屏幕。");
                    if (network) throw new SenderFailureException("连接接收机超时或中断，请检查地址、端口与防火墙；如已设置口令，请同时核对口令。");
                    throw new SenderFailureException("未能发送画面，请检查所选屏幕及编码器，并在导播台确认机位已开启。");
                }
            }
            finally
            {
                if (!worker.HasExited) await StopEncoderAsync(worker);
            }
        }
    }

    private static bool ContainsAny(string line, params string[] patterns) =>
        patterns.Any(p => line.Contains(p, StringComparison.OrdinalIgnoreCase));

    private static async Task StopEncoderAsync(Process worker)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromMilliseconds(900));
        try
        {
            await worker.StandardInput.WriteLineAsync("q".AsMemory(), deadline.Token);
            await worker.StandardInput.FlushAsync(deadline.Token);
            await worker.WaitForExitAsync(deadline.Token);
        }
        catch (Exception error) when (error is IOException or InvalidOperationException or OperationCanceledException)
        {
            if (!worker.HasExited) worker.Kill(entireProcessTree: true);
            await worker.WaitForExitAsync();
        }
    }

    private Process CreateEncoder(string ffmpeg, Action started, Action<string> error)
    {
        var start = new ProcessStartInfo(ffmpeg)
        {
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardError = true,
            RedirectStandardOutput = true
        };
        void Add(params string[] arguments)
        {
            foreach (var argument in arguments) start.ArgumentList.Add(argument);
        }

        Add("-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1", "-abort_on", "empty_output");
        if (Output is { } screen)
        {
            Add("-init_hw_device", $"d3d11va=screen:{screen.Adapter}", "-filter_hw_device", "screen");
            var filter = $"ddagrab=output_idx={screen.Index}:framerate={Mode.Fps}:draw_mouse=1";
            bool nativeSize = screen.Width == Mode.Width && screen.Height == Mode.Height;
            if (Encoder != "h264_nvenc" || !nativeSize)
            {
                filter += ",hwdownload,format=bgra";
                if (!nativeSize)
                    filter += $",scale={Mode.Width}:{Mode.Height}:force_original_aspect_ratio=decrease,pad={Mode.Width}:{Mode.Height}:(ow-iw)/2:(oh-ih)/2";
                string pixelFormat = Encoder == "libx264" ? "yuv420p" : "nv12";
                filter += $",scale=out_color_matrix=bt709:out_range=tv,format={pixelFormat}";
            }
            Add("-filter_complex", filter);
        }
        else
        {
            Add("-re", "-f", "lavfi", "-i", $"testsrc2=size={Mode.Width}x{Mode.Height}:rate={Mode.Fps}");
        }

        Add("-an", "-c:v", Encoder, "-color_range", "tv", "-colorspace", "bt709",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-g", (Mode.Fps / 2).ToString(), "-bf", "0",
            "-b:v", $"{Mode.Mbps}M", "-maxrate", $"{Mode.Mbps}M", "-bufsize", $"{Mode.Mbps * 1000 / 30}k");
        switch (Encoder)
        {
            case "h264_nvenc":
                Add("-preset", "p2", "-tune", "ull", "-rc", "cbr", "-rc-lookahead", "0", "-delay", "0", "-zerolatency", "1");
                break;
            case "h264_mf":
                Add("-scenario", "video_conference");
                break;
            case "h264_amf":
                Add("-usage", "ultralowlatency", "-quality", "speed", "-rc", "cbr");
                break;
            case "libx264":
                Add("-preset", "ultrafast", "-tune", "zerolatency", "-threads", "3");
                break;
        }
        if (DurationSeconds is int seconds)
            Add("-t", seconds.ToString(System.Globalization.CultureInfo.InvariantCulture));
        if (Output is null) Add("-pix_fmt", Encoder == "libx264" ? "yuv420p" : "nv12");
        Add("-fps_mode", "cfr", "-r", Mode.Fps.ToString(),
            "-muxdelay", "0", "-muxpreload", "0", "-flush_packets", "1", "-f", "mpegts");
        if (Passphrase.Length != 0)
        {
            // FFmpeg CLI accepts SRT crypto options as protocol args (never embedded in the URL string);
            // protects LAN wire encryption/auth within this zero-external-library offline baseline.
            Add("-passphrase", Passphrase, "-pbkeylen", "16", "-enforced_encryption", "1");
        }
        Add($"srt://{Receiver}:{Port}?mode=caller&transtype=live&latency=20000&connect_timeout=6000&timeout=5000000&pkt_size=1316");

        var worker = new Process { StartInfo = start };
        worker.ErrorDataReceived += (_, e) => { if (e.Data is { Length: > 0 } details) error(details); };
        bool announced = false;
        worker.OutputDataReceived += (_, e) =>
        {
            if (announced || e.Data is null || !e.Data.StartsWith("frame=", StringComparison.Ordinal)) return;
            if (!int.TryParse(e.Data.AsSpan(6), out int frames) || frames == 0) return;
            announced = true;
            started();
        };
        return worker;
    }
}

using System.Globalization;
using System.Net;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace HongwaiHotkey;

internal sealed class Pairing
{
    public required string Host { get; init; }
    public required int Port { get; init; }
    public required string Fingerprint { get; init; }
    public required string DeviceId { get; init; }
    public required string Secret { get; init; }

    internal static Pairing Parse(string text)
    {
        if (text.Length > 2048) throw new FormatException();
        using var doc = JsonDocument.Parse(text);
        if (doc.RootElement.ValueKind != JsonValueKind.Object) throw new FormatException();
        var expected = new HashSet<string> { "host", "port", "fingerprint", "device_id", "secret" };
        foreach (var field in doc.RootElement.EnumerateObject())
            if (!expected.Remove(field.Name)) throw new FormatException();
        if (expected.Count != 0) throw new FormatException();
        var p = doc.RootElement.Deserialize<Pairing>(Connection.Json) ?? throw new FormatException();
        return p.Validate();
    }

    internal Pairing WithEndpoint(string text)
    {
        var address = text.Split(':');
        if (address.Length != 2 || !int.TryParse(address[1], NumberStyles.None, CultureInfo.InvariantCulture, out int port))
            throw new FormatException();
        // Relocation must never replace the original pinned certificate or device identity.
        return new Pairing { Host = address[0], Port = port, Fingerprint = Fingerprint,
            DeviceId = DeviceId, Secret = Secret }.Validate();
    }

    private Pairing Validate()
    {
        static bool IsHex(string? s, int n) => s?.Length == n && s.All(Uri.IsHexDigit);
        if (!IsHex(DeviceId, 32) || !IsHex(Secret, 64) || !IsHex(Fingerprint, 64) ||
            Port is < 1024 or > 65535 || !IPAddress.TryParse(Host, out var ip) ||
            ip.ToString() != Host || ip.GetAddressBytes() is not
                ([10, _, _, _] or [172, >= 16 and <= 31, _, _] or [192, 168, _, _] or [127, 0, 0, 1]))
            throw new FormatException();
        return this;
    }

    internal static Pairing? Read(string path)
    {
        if (!File.Exists(path)) return null;
        var clear = ProtectedData.Unprotect(File.ReadAllBytes(path), null, DataProtectionScope.CurrentUser);
        try { return Parse(System.Text.Encoding.UTF8.GetString(clear)); }
        finally { CryptographicOperations.ZeroMemory(clear); }
    }

    internal void Save(string path)
    {
        var clear = JsonSerializer.SerializeToUtf8Bytes(this, Connection.Json);
        string temp = path + "." + Guid.NewGuid().ToString("N");
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(path)!);
            File.WriteAllBytes(temp, ProtectedData.Protect(clear, null, DataProtectionScope.CurrentUser));
            File.Move(temp, path, true);
        }
        finally
        {
            CryptographicOperations.ZeroMemory(clear);
            File.Delete(temp);
        }
    }
}

internal sealed record Binding(string Id, uint Modifiers, uint Vk, string Action, string? SourceId);
internal sealed record Registration(string Id, bool Registered, int Error);
internal sealed record Snapshot(string BootEpoch, long ServerMs, long Version, long LastSeq,
    long ProgramManualGeneration, Binding[]? Bindings);
internal sealed record Press(string DeviceId, string RequestId, long Seq, string BootEpoch,
    long IssuedMs, long Version, string BindingId, string Action, string? SourceId,
    long? ExpectedManualGeneration);
internal sealed record Receipt(string Status, string Reason, long ProgramManualGeneration);

internal sealed class Connection : IDisposable
{
    internal static readonly JsonSerializerOptions Json = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull
    };
    private readonly HttpClient client;
    internal string DeviceId { get; }

    internal Connection(Pairing pairing)
    {
        var pin = Convert.FromHexString(pairing.Fingerprint);
        DeviceId = pairing.DeviceId;
        var handler = new HttpClientHandler
        {
            AllowAutoRedirect = false, UseProxy = false, UseCookies = false,
            MaxConnectionsPerServer = 2,
            ServerCertificateCustomValidationCallback = (_, certificate, _, _) =>
                certificate != null && CryptographicOperations.FixedTimeEquals(pin,
                    certificate.GetCertHash(HashAlgorithmName.SHA256))
        };
        client = new HttpClient(handler)
        {
            BaseAddress = new Uri($"https://{pairing.Host}:{pairing.Port.ToString(CultureInfo.InvariantCulture)}/hk/v1/"),
            MaxResponseContentBufferSize = 128 * 1024, Timeout = TimeSpan.FromMilliseconds(1500)
        };
        client.DefaultRequestHeaders.Authorization = new AuthenticationHeaderValue("Bearer", pairing.Secret);
        client.DefaultRequestHeaders.Add("X-Hotkey-Device", DeviceId);
    }

    private async Task<T> Request<T>(string path, object? body = null, int timeoutMs = 1500)
    {
        using var budget = new CancellationTokenSource(timeoutMs);
        using var req = new HttpRequestMessage(body == null ? HttpMethod.Get : HttpMethod.Post, path)
        {
            Version = HttpVersion.Version11, VersionPolicy = HttpVersionPolicy.RequestVersionExact
        };
        if (body != null)
        {
            req.Content = new ByteArrayContent(JsonSerializer.SerializeToUtf8Bytes(body, Json));
            req.Content.Headers.ContentType = new MediaTypeHeaderValue("application/json");
        }
        using var result = await client.SendAsync(req, budget.Token).ConfigureAwait(false);
        if (result.StatusCode != HttpStatusCode.OK)
            throw new HttpRequestException("request_failed", null, result.StatusCode);
        var bytes = await result.Content.ReadAsByteArrayAsync(budget.Token).ConfigureAwait(false);
        return JsonSerializer.Deserialize<T>(bytes, Json) ?? throw new InvalidDataException();
    }

    internal Task<Snapshot> State() => Request<Snapshot>("state");
    internal Task<Snapshot> Config() => Request<Snapshot>("config");
    internal Task Report(Snapshot s, Registration[] keys) => Request<JsonElement>("registration_report",
        new { s.BootEpoch, s.Version, keys });
    internal Task<Receipt> Send(Press p, int budget) => Request<Receipt>("action", p, budget);
    public void Dispose() => client.Dispose();
}

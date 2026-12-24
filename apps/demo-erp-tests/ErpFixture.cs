using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using EnterpriseDemoErp.Data;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.DependencyInjection.Extensions;
using Npgsql;

namespace EnterpriseDemoErp.Tests;

public sealed class FixedClock(DateTimeOffset now) : TimeProvider
{
    public DateTimeOffset Now { get; set; } = now;
    public override DateTimeOffset GetUtcNow() => Now;
}

/// <summary>
/// 以真實 PostgreSQL 啟動 ERP。必須設定 ERP_TEST_CONNECTION（可建立資料庫的拋棄式伺服器）；
/// 未設定時直接失敗而不略過，避免把沒有執行的測試當成通過。
/// </summary>
public sealed class ErpFixture : IAsyncLifetime
{
    public static readonly DateTimeOffset AsOf = new(2026, 12, 24, 10, 0, 0, TimeSpan.Zero);
    public string Key { get; } = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));
    public FixedClock Clock { get; } = new(AsOf);
    public string Connection { get; private set; } = "";
    public WebApplicationFactory<Program> App { get; private set; } = null!;
    public HttpClient Client { get; private set; } = null!;

    public static string AdminConnection => Environment.GetEnvironmentVariable("ERP_TEST_CONNECTION")
        ?? throw new InvalidOperationException("必須設定 ERP_TEST_CONNECTION（拋棄式 PostgreSQL）。");

    public static async Task<string> CreateDatabaseAsync()
    {
        var name = $"erp_{Guid.NewGuid():N}";
        await using var admin = new NpgsqlConnection(AdminConnection);
        await admin.OpenAsync();
        await using var command = new NpgsqlCommand($"CREATE DATABASE {name}", admin);
        await command.ExecuteNonQueryAsync();
        return new NpgsqlConnectionStringBuilder(AdminConnection) { Database = name }.ConnectionString;
    }

    public static WebApplicationFactory<Program> CreateApp(
        string connection, string key, TimeProvider clock, string environment = "Development") =>
        new WebApplicationFactory<Program>().WithWebHostBuilder(host =>
        {
            host.UseEnvironment(environment);
            host.UseSetting("ConnectionStrings:ErpDb", connection);
            host.UseSetting("ERP_SERVICE_SIGNING_KEY", key);
            host.ConfigureServices(services => services.Replace(ServiceDescriptor.Singleton(clock)));
        });

    public static ErpDbContext CreateContext(string connection) =>
        new(new DbContextOptionsBuilder<ErpDbContext>().UseNpgsql(connection).Options);

    public async Task InitializeAsync()
    {
        Connection = await CreateDatabaseAsync();
        App = CreateApp(Connection, Key, Clock);
        Client = App.CreateClient();
        await SeedAsync();
    }

    public async Task SeedAsync()
    {
        await using var db = CreateContext(Connection);
        await DemoSeed.RunAsync(db, AsOf);
    }

    public async Task DisposeAsync() => await App.DisposeAsync();

    public Dictionary<string, object?> Claims(string tool, string warehouse = "WH-001") => new()
    {
        ["iss"] = "agent-worker", ["aud"] = "demo-erp",
        ["iat"] = Clock.Now.ToUnixTimeSeconds(), ["exp"] = Clock.Now.ToUnixTimeSeconds() + 60,
        ["jti"] = Guid.NewGuid().ToString(), ["tenant_id"] = Guid.NewGuid().ToString(),
        ["run_id"] = Guid.NewGuid().ToString(), ["tool"] = tool, ["warehouse"] = warehouse,
    };

    /// <summary>手工組出權杖，才能產生套件不允許的錯誤組合。</summary>
    public static string Sign(object claims, string key, string type = "erp-service+jwt", string algorithm = "HS256")
    {
        static string Encode(byte[] bytes) => Convert.ToBase64String(bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_');
        var content = Encode(JsonSerializer.SerializeToUtf8Bytes(new { alg = algorithm, typ = type })) + "."
            + Encode(JsonSerializer.SerializeToUtf8Bytes(claims));
        return content + "." + (algorithm == "none" ? ""
            : Encode(HMACSHA256.HashData(Encoding.UTF8.GetBytes(key), Encoding.UTF8.GetBytes(content))));
    }

    public Task<HttpResponseMessage> SendAsync(string url, string? token, HttpClient? client = null)
    {
        var request = new HttpRequestMessage(HttpMethod.Get, url);
        if (token is not null) request.Headers.TryAddWithoutValidation("Authorization", $"Bearer {token}");
        return (client ?? Client).SendAsync(request);
    }

    public Task<HttpResponseMessage> CallAsync(string tool, string query, string warehouse = "WH-001") =>
        SendAsync($"{Paths[tool]}?warehouse_code={warehouse}{query}", Sign(Claims(tool, warehouse), Key));

    public async Task<JsonElement> ReadAsync(string tool, string query = "", string warehouse = "WH-001")
    {
        var response = await CallAsync(tool, query, warehouse);
        var body = await response.Content.ReadAsStringAsync();
        Assert.True(response.IsSuccessStatusCode, $"{(int)response.StatusCode} {body}");
        return JsonDocument.Parse(body).RootElement.Clone();
    }

    public static readonly IReadOnlyDictionary<string, string> Paths = new Dictionary<string, string>
    {
        ["inventory.get_snapshot"] = "/internal/inventory/snapshot",
        ["sales.get_summary"] = "/internal/sales/summary",
        ["purchase.get_open_orders"] = "/internal/purchases/open",
        ["replenishment.get_inputs"] = "/internal/replenishment/inputs",
    };
}

[CollectionDefinition("erp")]
public sealed class ErpCollection : ICollectionFixture<ErpFixture>;

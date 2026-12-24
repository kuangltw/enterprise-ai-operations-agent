using System.Globalization;
using System.Text.Json;
using EnterpriseDemoErp.Data;
using EnterpriseDemoErp.Internal;
using Microsoft.EntityFrameworkCore;

var builder = WebApplication.CreateBuilder(args);
var connectionString = builder.Configuration.GetConnectionString("ErpDb")
    ?? throw new InvalidOperationException("尚未設定 ERP 資料庫連線。");

builder.Services.AddDbContext<ErpDbContext>(options =>
    options.UseNpgsql(connectionString));

builder.Services.AddHealthChecks().AddDbContextCheck<ErpDbContext>();
builder.Services.AddSingleton(TimeProvider.System);
builder.Services.AddSingleton<ServiceTokenValidator>();
builder.Services.AddScoped<ErpReadService>();
builder.Services.AddOpenApi();
builder.Services.ConfigureHttpJsonOptions(options =>
    options.SerializerOptions.PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower);

var app = builder.Build();

// Migration 在啟動時套用，正式環境應改由 CI/CD 獨立 Migration Job 執行。
using (var scope = app.Services.CreateScope())
{
    var database = scope.ServiceProvider.GetRequiredService<ErpDbContext>();
    await database.Database.MigrateAsync();

    // 合成資料只由明確指令建立，完成後結束，不啟動 HTTP 服務。
    if (args is ["seed-demo", ..])
    {
        var asOf = args switch
        {
            [_] => DateTimeOffset.UtcNow,
            [_, "--as-of", var value] => DateTimeOffset.Parse(value, CultureInfo.InvariantCulture,
                DateTimeStyles.AssumeUniversal).ToUniversalTime(),
            _ => throw new ArgumentException("用法：seed-demo [--as-of <ISO 時間>]"),
        };
        await DemoSeed.RunAsync(database, asOf);
        Console.WriteLine("合成資料已建立。");
        return;
    }
}

app.UseRouting();
app.UseMiddleware<ServiceAuthMiddleware>();

// 僅供容器健康檢查探針匿名存取；端點不回傳敏感設定或業務資料。
app.MapGet("/health/live", () => Results.Ok(new
{
    status = "ok",
    service = "demo-erp"
})).AllowAnonymous();

app.MapHealthChecks("/health/ready").AllowAnonymous();
app.MapInternalEndpoints();
// 契約文件只在開發環境提供；正式環境不公開內部端點清單。
if (app.Environment.IsDevelopment()) app.MapOpenApi();
ServiceAuthMiddleware.RequireToolMetadata(app);

app.Run();

// 開放 partial class 供整合測試（WebApplicationFactory）載入進入點組件。
public partial class Program { }

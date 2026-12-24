using System.Net;
using EnterpriseDemoErp.Internal;
using Microsoft.AspNetCore.Builder;

namespace EnterpriseDemoErp.Tests;

[Collection("erp")]
public sealed class ServiceAuthTests(ErpFixture erp)
{
    private const string Tool = "inventory.get_snapshot";
    private const string Url = "/internal/inventory/snapshot?warehouse_code=WH-001";

    public static TheoryData<string, string, object?> InvalidClaims => new()
    {
        { "簽發者不符", "iss", "agent-api" }, { "對象不符", "aud", "agent-web" },
        { "缺少識別碼", "jti", null }, { "執行識別不是 UUID", "run_id", "abc" },
        { "租戶識別不是 UUID", "tenant_id", 5 }, { "缺少工具", "tool", null },
        { "缺少倉庫", "warehouse", null }, { "倉庫是清單", "warehouse", new[] { "WH-001" } },
        { "倉庫過長", "warehouse", new string('W', 51) }, { "缺少期限", "exp", null },
        { "缺少簽發時間", "iat", null },
    };

    [Theory, MemberData(nameof(InvalidClaims))]
    public async Task Invalid_claim_is_rejected(string reason, string name, object? value)
    {
        var claims = erp.Claims(Tool);
        if (value is null) claims.Remove(name); else claims[name] = value;
        var response = await erp.SendAsync(Url, ErpFixture.Sign(claims, erp.Key));
        Assert.True(response.StatusCode == HttpStatusCode.Unauthorized, reason);
    }

    [Theory]
    [InlineData(-66, -6, 401)] // 過期 6 秒，超過 5 秒容許差
    [InlineData(-64, -4, 200)] // 過期 4 秒，仍在容許差內
    [InlineData(6, 60, 401)]   // 簽發時間在未來 6 秒
    [InlineData(0, 61, 401)]   // 有效期超過 60 秒
    [InlineData(0, 0, 401)]
    public async Task Lifetime_is_limited(int issued, int expires, int status)
    {
        var now = erp.Clock.Now.ToUnixTimeSeconds();
        var claims = erp.Claims(Tool);
        (claims["iat"], claims["exp"]) = (now + issued, now + expires);
        Assert.Equal(status, (int)(await erp.SendAsync(Url, ErpFixture.Sign(claims, erp.Key))).StatusCode);
    }

    [Fact]
    public async Task Forged_or_foreign_tokens_are_rejected()
    {
        var claims = erp.Claims(Tool);
        string?[] tokens =
        [
            null, "", "not-a-token",
            ErpFixture.Sign(claims, new string('x', 64)),
            ErpFixture.Sign(claims, erp.Key, type: "JWT"),
            ErpFixture.Sign(claims, erp.Key, algorithm: "none"),
            ErpFixture.Sign(claims, erp.Key, algorithm: "HS512"),
        ];
        foreach (var token in tokens)
            Assert.Equal(HttpStatusCode.Unauthorized, (await erp.SendAsync(Url, token)).StatusCode);
    }

    [Fact]
    public async Task Tool_and_warehouse_must_match_and_unknown_warehouse_is_indistinguishable()
    {
        var wrongTool = await erp.SendAsync(Url, ErpFixture.Sign(erp.Claims("sales.get_summary"), erp.Key));
        var wrongWarehouse = await erp.SendAsync(Url.Replace("WH-001", "WH-900"), ErpFixture.Sign(erp.Claims(Tool), erp.Key));
        var missing = await erp.CallAsync(Tool, "", "WH-404");
        foreach (var response in new[] { wrongTool, wrongWarehouse, missing })
        {
            Assert.Equal(HttpStatusCode.Forbidden, response.StatusCode);
            var body = await response.Content.ReadAsStringAsync();
            Assert.Contains("\"code\":\"FORBIDDEN\"", body);
            Assert.DoesNotContain("WH-", body);
        }
    }

    [Fact]
    public async Task Authentication_runs_before_parameter_handling_and_covers_unknown_paths()
    {
        foreach (var url in new[] { "/internal/inventory/snapshot?limit=abc", "/internal/unknown", "/INTERNAL/inventory/snapshot" })
            Assert.Equal(HttpStatusCode.Unauthorized, (await erp.SendAsync(url, null)).StatusCode);
        Assert.Equal(HttpStatusCode.NotFound,
            (await erp.SendAsync("/internal/unknown", ErpFixture.Sign(erp.Claims(Tool), erp.Key))).StatusCode);
    }

    [Theory]
    [InlineData("")]
    [InlineData("too-short")]
    [InlineData("change-this-placeholder-value-0123456789abcdef")]
    public async Task Missing_or_placeholder_key_disables_internal_api_but_not_health(string key)
    {
        await using var app = ErpFixture.CreateApp(erp.Connection, key, erp.Clock);
        var client = app.CreateClient();
        Assert.Equal(HttpStatusCode.ServiceUnavailable,
            (await erp.SendAsync(Url, ErpFixture.Sign(erp.Claims(Tool), key.Length == 0 ? "x" : key), client)).StatusCode);
        Assert.Equal(HttpStatusCode.OK, (await client.GetAsync("/health/ready")).StatusCode);
    }

    [Fact]
    public async Task Production_does_not_publish_openapi()
    {
        await using var app = ErpFixture.CreateApp(erp.Connection, erp.Key, erp.Clock, "Production");
        Assert.Equal(HttpStatusCode.NotFound, (await app.CreateClient().GetAsync("/openapi/v1.json")).StatusCode);
    }

    [Fact]
    public void Internal_endpoint_without_tool_declaration_stops_startup()
    {
        var app = WebApplication.CreateBuilder().Build();
        app.MapGet("/internal/forgotten", () => "x");
        Assert.Throws<InvalidOperationException>(() => ServiceAuthMiddleware.RequireToolMetadata(app));
    }
}

using System.Text;
using System.Text.Json;
using Microsoft.IdentityModel.JsonWebTokens;
using Microsoft.IdentityModel.Tokens;

namespace EnterpriseDemoErp.Internal;

/// <summary>已驗證的服務呼叫範圍：單一執行、單一工具、單一倉庫。</summary>
public sealed record ServiceGrant(Guid TokenId, Guid TenantId, Guid RunId, string Tool, string Warehouse);

/// <summary>
/// 驗證 Agent Worker 簽發的短效權杖。
/// 權杖型別、簽發者、對象與密鑰都和使用者 JWT 不同，使用者憑證不能用來呼叫 ERP。
/// </summary>
/// <remarks>不防重放：端點全部唯讀且權杖最長 60 秒。新增寫入端點前必須重新評估。</remarks>
public sealed class ServiceTokenValidator(IConfiguration configuration, TimeProvider clock)
{
    public const string TokenType = "erp-service+jwt";
    public const string Issuer = "agent-worker";
    public const string Audience = "demo-erp";
    private const long MaxLifetimeSeconds = 60;
    private const long ClockSkewSeconds = 5;

    private static readonly JsonWebTokenHandler Handler = new();
    private readonly SymmetricSecurityKey? _key = LoadKey(configuration["ERP_SERVICE_SIGNING_KEY"]);

    /// <summary>密鑰缺少、過短或仍是範例值時為 false；呼叫端必須拒絕所有內部請求。</summary>
    public bool IsConfigured => _key is not null;

    private static SymmetricSecurityKey? LoadKey(string? value) =>
        string.IsNullOrWhiteSpace(value) || value.StartsWith("change-", StringComparison.OrdinalIgnoreCase)
            || Encoding.UTF8.GetByteCount(value) < 32
            ? null : new SymmetricSecurityKey(Encoding.UTF8.GetBytes(value));

    /// <summary>任何宣告缺漏、型別不符或過期都回傳 null，不透露是哪一項。</summary>
    public async Task<ServiceGrant?> ValidateAsync(string token)
    {
        if (_key is null) return null;
        var result = await Handler.ValidateTokenAsync(token, new TokenValidationParameters
        {
            IssuerSigningKey = _key,
            ValidAlgorithms = [SecurityAlgorithms.HmacSha256],
            ValidTypes = [TokenType],
            ValidIssuer = Issuer,
            ValidAudience = Audience,
            // 期限改由下方以注入的時鐘檢查，才能同時限制最長有效時間並以固定時鐘測試。
            ValidateLifetime = false,
        });
        if (!result.IsValid || result.SecurityToken is not JsonWebToken jwt) return null;

        // 直接檢查 JSON 型別：套件的取值函式會把陣列、數字等自動轉成字串，無法拒絕型別錯誤的宣告。
        using var payload = JsonDocument.Parse(Base64UrlEncoder.Decode(jwt.EncodedPayload));
        var claims = payload.RootElement;
        if (!TryNumber(claims, "iat", out var issued) || !TryNumber(claims, "exp", out var expires)) return null;
        var now = clock.GetUtcNow().ToUnixTimeSeconds();
        if (expires <= issued || expires - issued > MaxLifetimeSeconds
            || issued > now + ClockSkewSeconds || expires <= now - ClockSkewSeconds) return null;

        if (!Guid.TryParseExact(Text(claims, "jti"), "D", out var tokenId)
            || !Guid.TryParseExact(Text(claims, "tenant_id"), "D", out var tenantId)
            || !Guid.TryParseExact(Text(claims, "run_id"), "D", out var runId)
            || Text(claims, "tool") is not { Length: > 0 } tool
            || Text(claims, "warehouse") is not { Length: >= 1 and <= 50 } warehouse) return null;
        return new ServiceGrant(tokenId, tenantId, runId, tool, warehouse);
    }

    private static string? Text(JsonElement claims, string name) =>
        claims.TryGetProperty(name, out var value) && value.ValueKind == JsonValueKind.String ? value.GetString() : null;

    private static bool TryNumber(JsonElement claims, string name, out long result)
    {
        result = 0;
        return claims.TryGetProperty(name, out var value) && value.ValueKind == JsonValueKind.Number
            && value.TryGetInt64(out result);
    }
}

using System.Data.Common;
using System.Diagnostics;

namespace EnterpriseDemoErp.Internal;

/// <summary>標示端點對應的工具；權杖只能呼叫同名工具。</summary>
public sealed record ErpToolMetadata(string Name);

/// <summary>統一錯誤格式；訊息固定，不含 SQL、例外內容或拒絕的細部原因。</summary>
public static class ErpErrors
{
    public sealed record Body(string Code, string Message, IReadOnlyDictionary<string, string> Details, string TraceId);
    public sealed record Envelope(Body Error);

    public static IResult InvalidRequest(HttpContext context) => Create(context, 400, "INVALID_REQUEST", "請求參數不符規定");
    public static IResult Forbidden(HttpContext context) => Create(context, 403, "FORBIDDEN", "不允許存取此資源");

    public static IResult Create(HttpContext context, int status, string code, string message) =>
        Results.Json(new Envelope(new Body(code, message, new Dictionary<string, string>(), context.TraceIdentifier)),
            statusCode: status);
}

/// <summary>
/// 在路由之後、參數繫結之前驗證服務權杖。
/// 不使用 Endpoint Filter：Filter 在參數繫結後才執行，未驗證的請求會先得到參數錯誤。
/// </summary>
public sealed class ServiceAuthMiddleware(
    RequestDelegate next, ServiceTokenValidator validator, ILogger<ServiceAuthMiddleware> logger)
{
    public async Task InvokeAsync(HttpContext context)
    {
        var tool = context.GetEndpoint()?.Metadata.GetMetadata<ErpToolMetadata>();
        // 不存在的內部路徑也先驗證，避免未授權者探測有哪些端點。
        if (tool is null && !context.Request.Path.StartsWithSegments("/internal"))
        {
            await next(context);
            return;
        }

        context.Response.Headers.CacheControl = "no-store";
        if (!validator.IsConfigured)
        {
            await ErpErrors.Create(context, 503, "SERVICE_AUTH_NOT_CONFIGURED", "內部服務驗證尚未設定").ExecuteAsync(context);
            return;
        }

        var grant = ReadBearer(context.Request) is { } token ? await validator.ValidateAsync(token) : null;
        if (grant is null)
        {
            await ErpErrors.Create(context, 401, "UNAUTHENTICATED", "服務憑證無效").ExecuteAsync(context);
            return;
        }

        var started = Stopwatch.GetTimestamp();
        try
        {
            if (tool is not null && !string.Equals(tool.Name, grant.Tool, StringComparison.Ordinal))
                await ErpErrors.Forbidden(context).ExecuteAsync(context);
            else
            {
                context.Items[typeof(ServiceGrant)] = grant;
                await next(context);
            }
        }
        catch (Exception exception) when (!context.Response.HasStarted && !context.RequestAborted.IsCancellationRequested)
        {
            // 只記例外類別：訊息可能含 SQL 或連線資訊。資料庫錯誤回 503，讓呼叫端可有限重試。
            logger.LogError("ERP 內部查詢失敗 run={RunId} type={ErrorType}", grant.RunId, exception.GetType().Name);
            var unavailable = exception is DbException or TimeoutException
                || exception.InnerException is DbException or TimeoutException;
            await (unavailable
                ? ErpErrors.Create(context, 503, "SERVICE_UNAVAILABLE", "服務暫時無法使用")
                : ErpErrors.Create(context, 500, "INTERNAL_ERROR", "內部錯誤")).ExecuteAsync(context);
        }
        finally
        {
            logger.LogInformation("ERP 工具呼叫 run={RunId} jti={TokenId} tool={Tool} status={Status} ms={Elapsed}",
                grant.RunId, grant.TokenId, tool?.Name ?? "-", context.Response.StatusCode,
                (long)Stopwatch.GetElapsedTime(started).TotalMilliseconds);
        }
    }

    private static string? ReadBearer(HttpRequest request)
    {
        const string prefix = "Bearer ";
        var values = request.Headers.Authorization;
        if (values.Count != 1 || values[0] is not { } header
            || !header.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) return null;
        var token = header[prefix.Length..];
        return token.Length is > 0 and <= 4096 && !token.Contains(' ') ? token : null;
    }

    /// <summary>啟動檢查：任何內部端點漏標工具名稱就拒絕啟動，避免權杖的工具限制失效。</summary>
    public static void RequireToolMetadata(IEndpointRouteBuilder app)
    {
        foreach (var endpoint in app.DataSources.SelectMany(source => source.Endpoints).OfType<RouteEndpoint>())
        {
            var path = "/" + endpoint.RoutePattern.RawText?.TrimStart('/');
            if (path.StartsWith("/internal", StringComparison.OrdinalIgnoreCase)
                && endpoint.Metadata.GetMetadata<ErpToolMetadata>() is null)
                throw new InvalidOperationException("內部端點缺少工具宣告。");
        }
    }
}

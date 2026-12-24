using System.Globalization;
using System.Text.RegularExpressions;

namespace EnterpriseDemoErp.Internal;

/// <summary>內部唯讀端點與參數檢查。</summary>
public static partial class InternalEndpoints
{
    private static readonly string[] CommonParameters = ["warehouse_code", "sku", "cursor", "limit", "as_of"];

    [GeneratedRegex(@"\A[A-Za-z0-9][A-Za-z0-9._-]{0,79}\z")]
    private static partial Regex SkuPattern();

    public static void MapInternalEndpoints(this IEndpointRouteBuilder app)
    {
        var group = app.MapGroup("/internal").WithTags("ERP 內部唯讀 API")
            .ProducesProblemEnvelope(400, 401, 403, 503);

        group.MapGet("/inventory/snapshot", (HttpContext context, ErpReadService service, TimeProvider clock,
                string? warehouse_code, string[]? sku, string? cursor, string? limit, string? as_of) =>
                Handle(context, clock, false, service.SnapshotAsync))
            .WithMetadata(new ErpToolMetadata("inventory.get_snapshot")).WithName("inventory.get_snapshot")
            .Produces<Page<SnapshotItem>>();

        group.MapGet("/sales/summary", (HttpContext context, ErpReadService service, TimeProvider clock,
                string? warehouse_code, string[]? sku, string? cursor, string? limit, string? as_of, string? period_days) =>
                Handle(context, clock, true, service.SalesAsync))
            .WithMetadata(new ErpToolMetadata("sales.get_summary")).WithName("sales.get_summary")
            .Produces<Page<SalesSummaryItem>>();

        group.MapGet("/purchases/open", (HttpContext context, ErpReadService service, TimeProvider clock,
                string? warehouse_code, string[]? sku, string? cursor, string? limit, string? as_of) =>
                Handle(context, clock, false, service.OpenOrdersAsync))
            .WithMetadata(new ErpToolMetadata("purchase.get_open_orders")).WithName("purchase.get_open_orders")
            .Produces<Page<OpenOrderItem>>();

        group.MapGet("/replenishment/inputs", (HttpContext context, ErpReadService service, TimeProvider clock,
                string? warehouse_code, string[]? sku, string? cursor, string? limit, string? as_of, string? period_days) =>
                Handle(context, clock, true, service.ReplenishmentInputsAsync))
            .WithMetadata(new ErpToolMetadata("replenishment.get_inputs")).WithName("replenishment.get_inputs")
            .Produces<Page<ReplenishmentInputItem>>();
    }

    private static RouteGroupBuilder ProducesProblemEnvelope(this RouteGroupBuilder group, params int[] statuses)
    {
        foreach (var status in statuses)
            group.WithMetadata(new ProducesResponseTypeMetadata(status, typeof(ErpErrors.Envelope), ["application/json"]));
        return group;
    }

    private static async Task<IResult> Handle<T>(HttpContext context, TimeProvider clock, bool allowPeriod,
        Func<ErpQuery, CancellationToken, Task<Page<T>?>> read)
    {
        if (Parse(context.Request.Query, clock.GetUtcNow(), allowPeriod) is not { } query)
            return ErpErrors.InvalidRequest(context);
        // 權杖只授權單一倉庫；與「倉庫不存在」使用相同回應，避免探測其他租戶的倉庫。
        var grant = (ServiceGrant)context.Items[typeof(ServiceGrant)]!;
        if (!string.Equals(grant.Warehouse, query.Warehouse, StringComparison.Ordinal)) return ErpErrors.Forbidden(context);
        return await read(query, context.RequestAborted) is { } page ? Results.Ok(page) : ErpErrors.Forbidden(context);
    }

    /// <summary>
    /// 直接讀取查詢字串：未知參數與重複的單值參數都視為錯誤，不讓拼錯的條件被忽略而擴大查詢範圍。
    /// </summary>
    internal static ErpQuery? Parse(IQueryCollection values, DateTimeOffset now, bool allowPeriod)
    {
        foreach (var (name, value) in values)
            if ((!CommonParameters.Contains(name) && !(allowPeriod && name == "period_days"))
                || (name != "sku" && value.Count != 1)) return null;

        var warehouse = values["warehouse_code"].ToString();
        if (warehouse.Length is < 1 or > 50 || warehouse.Trim() != warehouse) return null;

        string[]? skus = null;
        if (values.TryGetValue("sku", out var requested))
        {
            skus = requested.Select(item => item ?? "").ToArray();
            if (skus.Length > 50 || skus.Distinct(StringComparer.Ordinal).Count() != skus.Length
                || !skus.All(item => SkuPattern().IsMatch(item))) return null;
        }

        string? cursor = values.TryGetValue("cursor", out var after) ? after.ToString() : null;
        if (cursor is not null && !SkuPattern().IsMatch(cursor)) return null;
        if (!TryInt(values, "limit", 1, 200, 200, out var limit)
            || !TryInt(values, "period_days", 7, 90, 30, out var period)) return null;

        // 截到毫秒，使回應的 as_of 帶回後能得到完全相同的期間。
        var asOf = DateTimeOffset.FromUnixTimeMilliseconds(now.ToUnixTimeMilliseconds());
        if (values.TryGetValue("as_of", out var fixedTime))
        {
            if (!DateTimeOffset.TryParseExact(fixedTime.ToString(), "yyyy-MM-dd'T'HH:mm:ss.fff'Z'",
                    CultureInfo.InvariantCulture, DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal,
                    out var parsed)
                // 容許晚 5 秒：主機時鐘可能在兩次請求之間倒退。
                || parsed > asOf.AddSeconds(5) || parsed < asOf.AddMinutes(-5)) return null;
            asOf = parsed;
        }
        return new ErpQuery(warehouse, skus, cursor, limit, asOf, period);
    }

    private static bool TryInt(IQueryCollection values, string name, int low, int high, int fallback, out int result)
    {
        result = fallback;
        return !values.TryGetValue(name, out var text)
            || (int.TryParse(text.ToString(), NumberStyles.None, CultureInfo.InvariantCulture, out result)
                && result >= low && result <= high);
    }
}

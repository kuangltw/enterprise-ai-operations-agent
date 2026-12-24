using System.Data;
using System.Globalization;
using EnterpriseDemoErp.Data;
using Microsoft.EntityFrameworkCore;

namespace EnterpriseDemoErp.Internal;

/// <summary>已驗證的查詢條件；倉庫必須先通過權杖比對。</summary>
public sealed record ErpQuery(
    string Warehouse, string[]? Skus, string? Cursor, int Limit, DateTimeOffset AsOf, int PeriodDays);

public sealed record Page<T>(string AsOf, string WarehouseCode, IReadOnlyList<T> Items, string? NextCursor);

public sealed record SnapshotItem(string Sku, string Name, string Unit, string OnHand, string Reserved,
    string Backordered, string Available, long RowVersion);

public sealed record SalesSummaryItem(string Sku, string Name, string Unit, string Quantity);

public sealed record OpenOrderItem(string Sku, string Name, string Unit, string OpenQuantity, int OrderCount);

public sealed record PolicyItem(string SupplierName, int LeadTimeDays, string SafetyStock, string TargetStock,
    string Moq, string PackSize);

public sealed record ReplenishmentInputItem(string Sku, string Name, string Unit, string OnHand, string Reserved,
    string Backordered, string OpenIncoming, string SoldQuantity, long RowVersion, PolicyItem? Policy);

/// <summary>
/// 唯讀查詢。每次請求使用單一 REPEATABLE READ 唯讀交易，且同一商品的全部輸入在同一列取得，
/// 因此查詢期間發生收貨時，同一批貨不會同時計入庫存與未到貨。
/// </summary>
public sealed class ErpReadService(ErpDbContext db)
{
    private sealed record SnapshotRow(string Sku, string Name, string Unit, decimal OnHand, decimal Reserved,
        decimal BackOrdered, long RowVersion);
    private sealed record SalesRow(string Sku, string Name, string Unit, decimal Quantity);
    private sealed record OpenRow(string Sku, string Name, string Unit, decimal OpenQuantity, int OrderCount);
    private sealed record InputRow(string Sku, string Name, string Unit, decimal OnHand, decimal Reserved,
        decimal BackOrdered, long RowVersion, decimal OpenIncoming, decimal SoldQuantity, string? SupplierName,
        int? LeadTimeDays, decimal? SafetyStock, decimal? TargetStock, decimal? Moq, decimal? PackSize);

    // SKU 一律以 C 定序排序與比較，使分頁順序不受資料庫語系影響，也與 Python 的字串比較一致。
    public Task<Page<SnapshotItem>?> SnapshotAsync(ErpQuery q, CancellationToken token) => ReadAsync(q, id => db.Database
        .SqlQuery<SnapshotRow>($"""
            SELECT p."Sku", p."Name", p."Unit", i."OnHand", i."Reserved", i."BackOrdered", i."RowVersion"
            FROM erp_inventory i JOIN erp_products p ON p."Id" = i."ProductId"
            WHERE i."WarehouseId" = {id} AND p."IsActive"
              AND ({q.Skus}::text[] IS NULL OR p."Sku" = ANY({q.Skus}::text[]))
              AND ({q.Cursor}::text IS NULL OR p."Sku" COLLATE "C" > {q.Cursor}::text)
            ORDER BY p."Sku" COLLATE "C" LIMIT {q.Limit + 1}
            """), row => row.Sku, row => new SnapshotItem(row.Sku, row.Name, row.Unit, Text(row.OnHand),
                Text(row.Reserved), Text(row.BackOrdered), Text(row.OnHand - row.Reserved), row.RowVersion), token);

    public Task<Page<SalesSummaryItem>?> SalesAsync(ErpQuery q, CancellationToken token)
    {
        var from = q.AsOf.AddDays(-q.PeriodDays);
        return ReadAsync(q, id => db.Database.SqlQuery<SalesRow>($"""
            SELECT p."Sku", p."Name", p."Unit", sum(si."Quantity") AS "Quantity"
            FROM erp_sales_orders so
            JOIN erp_sales_items si ON si."SalesOrderId" = so."Id"
            JOIN erp_products p ON p."Id" = si."ProductId"
            WHERE so."WarehouseId" = {id} AND so."Status" = 'shipped'
              AND so."ShippedAt" >= {from} AND so."ShippedAt" < {q.AsOf}
              AND ({q.Skus}::text[] IS NULL OR p."Sku" = ANY({q.Skus}::text[]))
              AND ({q.Cursor}::text IS NULL OR p."Sku" COLLATE "C" > {q.Cursor}::text)
            GROUP BY p."Id" ORDER BY p."Sku" COLLATE "C" LIMIT {q.Limit + 1}
            """), row => row.Sku,
            row => new SalesSummaryItem(row.Sku, row.Name, row.Unit, Text(row.Quantity)), token);
    }

    public Task<Page<OpenOrderItem>?> OpenOrdersAsync(ErpQuery q, CancellationToken token) => ReadAsync(q, id => db.Database
        .SqlQuery<OpenRow>($"""
            SELECT p."Sku", p."Name", p."Unit", sum(pi."OrderedQty" - pi."ReceivedQty") AS "OpenQuantity",
                   count(*)::int AS "OrderCount"
            FROM erp_purchase_orders po
            JOIN erp_purchase_items pi ON pi."PurchaseOrderId" = po."Id"
            JOIN erp_products p ON p."Id" = pi."ProductId"
            WHERE po."WarehouseId" = {id} AND po."Status" IN ('open', 'partially_received')
              AND pi."OrderedQty" > pi."ReceivedQty"
              AND ({q.Skus}::text[] IS NULL OR p."Sku" = ANY({q.Skus}::text[]))
              AND ({q.Cursor}::text IS NULL OR p."Sku" COLLATE "C" > {q.Cursor}::text)
            GROUP BY p."Id" ORDER BY p."Sku" COLLATE "C" LIMIT {q.Limit + 1}
            """), row => row.Sku,
            row => new OpenOrderItem(row.Sku, row.Name, row.Unit, Text(row.OpenQuantity), row.OrderCount), token);

    public Task<Page<ReplenishmentInputItem>?> ReplenishmentInputsAsync(ErpQuery q, CancellationToken token)
    {
        var from = q.AsOf.AddDays(-q.PeriodDays);
        return ReadAsync(q, id => db.Database.SqlQuery<InputRow>($"""
            SELECT p."Sku", p."Name", p."Unit", coalesce(i."OnHand", 0) AS "OnHand",
                   coalesce(i."Reserved", 0) AS "Reserved", coalesce(i."BackOrdered", 0) AS "BackOrdered",
                   coalesce(i."RowVersion", 0) AS "RowVersion",
                   coalesce(incoming.quantity, 0) AS "OpenIncoming", coalesce(sold.quantity, 0) AS "SoldQuantity",
                   s."Name" AS "SupplierName", s."LeadTimeDays", r."SafetyStock", r."TargetStock", r."Moq", r."PackSize"
            FROM erp_products p
            LEFT JOIN erp_inventory i ON i."ProductId" = p."Id" AND i."WarehouseId" = {id}
            LEFT JOIN erp_replenishment_policies r ON r."ProductId" = p."Id" AND r."WarehouseId" = {id}
            LEFT JOIN erp_suppliers s ON s."Id" = r."SupplierId"
            LEFT JOIN LATERAL (
                SELECT sum(pi."OrderedQty" - pi."ReceivedQty") AS quantity
                FROM erp_purchase_items pi JOIN erp_purchase_orders po ON po."Id" = pi."PurchaseOrderId"
                WHERE pi."ProductId" = p."Id" AND po."WarehouseId" = {id}
                  AND po."Status" IN ('open', 'partially_received')) incoming ON true
            LEFT JOIN LATERAL (
                SELECT sum(si."Quantity") AS quantity
                FROM erp_sales_items si JOIN erp_sales_orders so ON so."Id" = si."SalesOrderId"
                WHERE si."ProductId" = p."Id" AND so."WarehouseId" = {id} AND so."Status" = 'shipped'
                  AND so."ShippedAt" >= {from} AND so."ShippedAt" < {q.AsOf}) sold ON true
            WHERE p."IsActive" AND (i."ProductId" IS NOT NULL OR r."ProductId" IS NOT NULL)
              AND ({q.Skus}::text[] IS NULL OR p."Sku" = ANY({q.Skus}::text[]))
              AND ({q.Cursor}::text IS NULL OR p."Sku" COLLATE "C" > {q.Cursor}::text)
            ORDER BY p."Sku" COLLATE "C" LIMIT {q.Limit + 1}
            """), row => row.Sku, row => new ReplenishmentInputItem(row.Sku, row.Name, row.Unit, Text(row.OnHand),
                Text(row.Reserved), Text(row.BackOrdered), Text(row.OpenIncoming), Text(row.SoldQuantity),
                row.RowVersion, row.SupplierName is null ? null : new PolicyItem(row.SupplierName,
                    row.LeadTimeDays!.Value, Text(row.SafetyStock!.Value), Text(row.TargetStock!.Value),
                    Text(row.Moq!.Value), Text(row.PackSize!.Value))), token);
    }

    /// <summary>倉庫不存在時回傳 null，由端點以與未授權相同的錯誤回應。</summary>
    private async Task<Page<TItem>?> ReadAsync<TRow, TItem>(ErpQuery q, Func<Guid, IQueryable<TRow>> query,
        Func<TRow, string> sku, Func<TRow, TItem> map, CancellationToken token)
    {
        await using var transaction = await db.Database.BeginTransactionAsync(IsolationLevel.RepeatableRead, token);
        // 必須是交易的第一個語句；唯讀由資料庫強制，逾時短於呼叫端的 5 秒。
        await db.Database.ExecuteSqlRawAsync("SET TRANSACTION READ ONLY; SET LOCAL statement_timeout = '4s'", token);
        var warehouse = await db.Warehouses.Where(w => w.Code == q.Warehouse)
            .Select(w => (Guid?)w.Id).SingleOrDefaultAsync(token);
        if (warehouse is null) return null;
        var rows = await query(warehouse.Value).ToListAsync(token);
        await transaction.CommitAsync(token);

        var hasMore = rows.Count > q.Limit;
        if (hasMore) rows.RemoveAt(rows.Count - 1);
        return new Page<TItem>(FormatTime(q.AsOf), q.Warehouse, rows.Select(map).ToList(),
            hasMore ? sku(rows[^1]) : null);
    }

    public static string FormatTime(DateTimeOffset value) =>
        value.UtcDateTime.ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'", CultureInfo.InvariantCulture);

    // 以字串傳輸並固定三位小數，避免 JSON 浮點誤差與主機語系的小數符號。
    private static string Text(decimal value) => value.ToString("F3", CultureInfo.InvariantCulture);
}

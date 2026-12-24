using EnterpriseDemoErp.Domain;
using Microsoft.EntityFrameworkCore;

namespace EnterpriseDemoErp.Data;

/// <summary>
/// 建立固定的合成資料。只動到固定 ID 的資料，不刪除主檔；代碼已被其他資料使用時由唯一約束中止並回滾。
/// </summary>
public static class DemoSeed
{
    private const int SalesOrderBase = 400_000, PurchaseOrderBase = 500_000, OrderRange = 1_000;

    public static Guid Id(int number) => new($"00000000-0000-4000-8000-{number:D12}");
    private static Guid ProductId(int sku) => Id(100_000 + sku);
    private static Guid WarehouseId(int code) => Id(200_000 + code);

    /// <summary>以 <paramref name="asOf"/> 為基準重建；同一時間點的內容每次相同。</summary>
    public static async Task RunAsync(ErpDbContext db, DateTimeOffset asOf, CancellationToken token = default)
    {
        db.ChangeTracker.Clear();
        await using var transaction = await db.Database.BeginTransactionAsync(token);
        var salesIds = Enumerable.Range(SalesOrderBase, OrderRange).Select(Id).ToArray();
        var purchaseIds = Enumerable.Range(PurchaseOrderBase, OrderRange).Select(Id).ToArray();
        int[] skus = [1, 2, 3, 4, 5, 6, 7, 8], warehouses = [1, 2, 900];
        var productIds = skus.Select(ProductId).ToArray();
        var warehouseIds = warehouses.Select(WarehouseId).ToArray();

        await db.SalesItems.Where(e => salesIds.Contains(e.SalesOrderId)).ExecuteDeleteAsync(token);
        await db.SalesOrders.Where(e => salesIds.Contains(e.Id)).ExecuteDeleteAsync(token);
        await db.PurchaseItems.Where(e => purchaseIds.Contains(e.PurchaseOrderId)).ExecuteDeleteAsync(token);
        await db.PurchaseOrders.Where(e => purchaseIds.Contains(e.Id)).ExecuteDeleteAsync(token);
        await db.ReplenishmentPolicies.Where(e => warehouseIds.Contains(e.WarehouseId) && productIds.Contains(e.ProductId))
            .ExecuteDeleteAsync(token);
        await db.Inventories.Where(e => warehouseIds.Contains(e.WarehouseId) && productIds.Contains(e.ProductId))
            .ExecuteDeleteAsync(token);

        string[] names = ["標準紙箱", "封箱膠帶", "防撞泡棉", "標籤貼紙", "棧板束帶", "溫度貼片", "停售收納盒", "緩衝氣泡袋"];
        foreach (var sku in skus)
            await UpsertAsync(db, db.Products, ProductId(sku), new Product
            {
                Id = ProductId(sku), Sku = $"SKU-{10_000 + sku}", Name = $"合成商品：{names[sku - 1]}",
                IsActive = sku != 7,
            }, token);
        foreach (var code in warehouses)
            await UpsertAsync(db, db.Warehouses, WarehouseId(code), new Warehouse
            {
                Id = WarehouseId(code), Code = $"WH-{code:D3}", Name = $"合成倉庫 {code:D3}",
            }, token);
        Supplier fast = new() { Id = Id(300_001), Name = "合成供應商甲", LeadTimeDays = 7 };
        Supplier slow = new() { Id = Id(300_002), Name = "合成供應商乙", LeadTimeDays = 14 };
        await UpsertAsync(db, db.Suppliers, fast.Id, fast, token);
        await UpsertAsync(db, db.Suppliers, slow.Id, slow, token);
        await db.SaveChangesAsync(token);

        // WH-001 涵蓋規格 §3.3 的三個案例，以及資料不足、設定矛盾、缺貨、停售與臨界值。
        Stock(db, 1, 1, 120, 35, 0); Stock(db, 1, 2, 60, 10, 5); Stock(db, 1, 3, 120, 35, 0);
        Stock(db, 1, 4, 25, 0, 0); Stock(db, 1, 5, 20, 0, 0); Stock(db, 1, 6, 8, 8, 4);
        Stock(db, 1, 7, 50, 0, 0); Stock(db, 1, 8, 95, 35, 0);
        Stock(db, 2, 1, 10, 0, 0); Stock(db, 2, 2, 500, 0, 0); Stock(db, 900, 1, 999, 0, 0);
        foreach (var sku in new[] { 1, 2, 3, 8 }) Policy(db, 1, sku, fast, 30, 160, 50, 12);
        Policy(db, 1, 5, fast, 30, 15, 0, 1);
        Policy(db, 1, 6, slow, 10, 60, 0, 1);
        Policy(db, 2, 1, fast, 30, 160, 50, 12); Policy(db, 2, 2, fast, 30, 160, 50, 12);

        var order = SalesOrderBase;
        // 十張單、最遠 20 天前：遠離 30 天邊界，執行當下的時間流逝不會改變結果。
        for (var i = 1; i <= 10; i++)
        {
            var id = Sale(db, order++, 1, SalesOrder.Shipped, asOf.AddDays(-2 * i));
            foreach (var sku in new[] { 1, 2, 8 }) SaleItem(db, id, sku, 30);
            SaleItem(db, id, 6, 6);
            SaleItem(db, Sale(db, order++, 2, SalesOrder.Shipped, asOf.AddDays(-2 * i)), 1, 9);
        }
        SaleItem(db, Sale(db, order++, 1, SalesOrder.Shipped, asOf.AddDays(-45)), 1, 77);
        SaleItem(db, Sale(db, order++, 1, SalesOrder.Pending, null), 1, 500);
        SaleItem(db, Sale(db, order++, 1, SalesOrder.Cancelled, null), 1, 500);

        var purchase = PurchaseOrderBase;
        Purchase(db, purchase++, 1, fast, PurchaseOrder.Open, asOf, (1, 40, 0), (3, 40, 0), (8, 40, 0));
        Purchase(db, purchase++, 1, fast, PurchaseOrder.PartiallyReceived, asOf, (2, 50, 30));
        Purchase(db, purchase++, 1, fast, PurchaseOrder.Received, asOf, (1, 70, 70));
        Purchase(db, purchase, 1, slow, PurchaseOrder.Cancelled, asOf, (1, 80, 0));
        await db.SaveChangesAsync(token);
        await transaction.CommitAsync(token);
    }

    private static async Task UpsertAsync<T>(ErpDbContext db, DbSet<T> set, Guid id, T value, CancellationToken token)
        where T : class
    {
        if (await set.FindAsync([id], token) is { } current) db.Entry(current).CurrentValues.SetValues(value);
        else set.Add(value);
    }

    private static void Stock(ErpDbContext db, int warehouse, int sku, decimal onHand, decimal reserved, decimal back) =>
        db.Inventories.Add(new Inventory
        {
            WarehouseId = WarehouseId(warehouse), ProductId = ProductId(sku),
            OnHand = onHand, Reserved = reserved, BackOrdered = back, RowVersion = 1,
        });

    private static void Policy(ErpDbContext db, int warehouse, int sku, Supplier supplier, decimal safety,
        decimal target, decimal moq, decimal pack) => db.ReplenishmentPolicies.Add(new ReplenishmentPolicy
        {
            WarehouseId = WarehouseId(warehouse), ProductId = ProductId(sku), SupplierId = supplier.Id,
            SafetyStock = safety, TargetStock = target, Moq = moq, PackSize = pack,
        });

    private static Guid Sale(ErpDbContext db, int number, int warehouse, string status, DateTimeOffset? shippedAt)
    {
        db.SalesOrders.Add(new SalesOrder
        {
            Id = Id(number), WarehouseId = WarehouseId(warehouse), Status = status, ShippedAt = shippedAt,
        });
        return Id(number);
    }

    private static void SaleItem(ErpDbContext db, Guid order, int sku, decimal quantity) =>
        db.SalesItems.Add(new SalesItem { SalesOrderId = order, ProductId = ProductId(sku), Quantity = quantity });

    private static void Purchase(ErpDbContext db, int number, int warehouse, Supplier supplier, string status,
        DateTimeOffset asOf, params (int Sku, decimal Ordered, decimal Received)[] items)
    {
        db.PurchaseOrders.Add(new PurchaseOrder
        {
            Id = Id(number), WarehouseId = WarehouseId(warehouse), SupplierId = supplier.Id, Status = status,
            OrderedAt = asOf.AddDays(-3),
        });
        foreach (var (sku, ordered, received) in items)
            db.PurchaseItems.Add(new PurchaseItem
            {
                PurchaseOrderId = Id(number), ProductId = ProductId(sku), OrderedQty = ordered, ReceivedQty = received,
            });
    }
}

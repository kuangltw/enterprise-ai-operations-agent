using System.Net;
using System.Text.Json;
using EnterpriseDemoErp.Domain;
using Microsoft.EntityFrameworkCore;

namespace EnterpriseDemoErp.Tests;

[Collection("erp")]
public sealed class ErpReadTests(ErpFixture erp)
{
    private static JsonElement Item(JsonElement page, string sku) =>
        page.GetProperty("items").EnumerateArray().Single(e => e.GetProperty("sku").GetString() == sku);

    private static string[] Skus(JsonElement page) =>
        page.GetProperty("items").EnumerateArray().Select(e => e.GetProperty("sku").GetString()!).ToArray();

    private static string[] Values(JsonElement item, params string[] names) =>
        names.Select(name => item.GetProperty(name).GetString()!).ToArray();

    [Fact]
    public async Task Snapshot_returns_only_active_products_of_the_warehouse()
    {
        var page = await erp.ReadAsync("inventory.get_snapshot");
        Assert.Equal("2026-12-24T10:00:00.000Z", page.GetProperty("as_of").GetString());
        Assert.Equal("WH-001", page.GetProperty("warehouse_code").GetString());
        Assert.Equal(["SKU-10001", "SKU-10002", "SKU-10003", "SKU-10004", "SKU-10005", "SKU-10006", "SKU-10008"], Skus(page));
        Assert.Equal(["120.000", "35.000", "0.000", "85.000"],
            Values(Item(page, "SKU-10001"), "on_hand", "reserved", "backordered", "available"));
        Assert.Equal(JsonValueKind.Null, page.GetProperty("next_cursor").ValueKind);
    }

    [Theory]
    [InlineData(7, "90.000")]
    [InlineData(30, "300.000")]
    [InlineData(60, "377.000")]
    public async Task Sales_count_only_shipped_orders_in_the_period(int days, string expected) =>
        Assert.Equal(expected, Item(await erp.ReadAsync("sales.get_summary", $"&period_days={days}"), "SKU-10001")
            .GetProperty("quantity").GetString());

    [Fact]
    public async Task Sales_period_includes_start_and_excludes_end()
    {
        await using var db = ErpFixture.CreateContext(erp.Connection);
        var product = await db.Products.SingleAsync(e => e.Sku == "SKU-10004");
        var warehouse = await db.Warehouses.SingleAsync(e => e.Code == "WH-001");
        var added = new List<Guid>();
        foreach (var (at, quantity) in new[]
        {
            (ErpFixture.AsOf.AddDays(-30), 1m), (ErpFixture.AsOf.AddDays(-30).AddMilliseconds(-1), 10m),
            (ErpFixture.AsOf.AddMilliseconds(-1), 100m), (ErpFixture.AsOf, 1000m),
        })
        {
            var order = new SalesOrder { Id = Guid.NewGuid(), WarehouseId = warehouse.Id, Status = "shipped", ShippedAt = at };
            db.Add(order);
            db.Add(new SalesItem { SalesOrderId = order.Id, ProductId = product.Id, Quantity = quantity });
            added.Add(order.Id);
        }
        await db.SaveChangesAsync();
        try
        {
            Assert.Equal("101.000", Item(await erp.ReadAsync("sales.get_summary"), "SKU-10004").GetProperty("quantity").GetString());
        }
        finally
        {
            await db.SalesItems.Where(e => added.Contains(e.SalesOrderId)).ExecuteDeleteAsync();
            await db.SalesOrders.Where(e => added.Contains(e.Id)).ExecuteDeleteAsync();
        }
    }

    [Fact]
    public async Task Open_orders_exclude_received_and_cancelled_quantities()
    {
        var page = await erp.ReadAsync("purchase.get_open_orders");
        Assert.Equal(["SKU-10001", "SKU-10002", "SKU-10003", "SKU-10008"], Skus(page));
        Assert.Equal("40.000", Item(page, "SKU-10001").GetProperty("open_quantity").GetString());
        Assert.Equal("20.000", Item(page, "SKU-10002").GetProperty("open_quantity").GetString());
    }

    [Fact]
    public async Task Replenishment_inputs_match_the_reference_case()
    {
        var page = await erp.ReadAsync("replenishment.get_inputs");
        var item = Item(page, "SKU-10002");
        Assert.Equal(["60.000", "10.000", "5.000", "20.000", "300.000"],
            Values(item, "on_hand", "reserved", "backordered", "open_incoming", "sold_quantity"));
        var policy = item.GetProperty("policy");
        Assert.Equal(7, policy.GetProperty("lead_time_days").GetInt32());
        Assert.Equal(["30.000", "160.000", "50.000", "12.000"],
            Values(policy, "safety_stock", "target_stock", "moq", "pack_size"));
        Assert.Equal(JsonValueKind.Null, Item(page, "SKU-10004").GetProperty("policy").ValueKind);
        Assert.DoesNotContain("SKU-10007", Skus(page));
    }

    [Fact]
    public async Task Pages_follow_ordinal_order_without_gaps_and_keep_the_same_period()
    {
        var expected = Skus(await erp.ReadAsync("replenishment.get_inputs"));
        var seen = new List<string>();
        string query = "&limit=2", next = "";
        do
        {
            var page = await erp.ReadAsync("replenishment.get_inputs", query + next);
            seen.AddRange(Skus(page));
            next = page.GetProperty("next_cursor").GetString() is { } cursor
                ? $"&cursor={cursor}&as_of={page.GetProperty("as_of").GetString()}" : "";
        } while (next.Length > 0);
        Assert.Equal(expected, seen);
    }

    [Fact]
    public async Task Sku_filter_does_not_reveal_products_held_elsewhere()
    {
        var page = await erp.ReadAsync("inventory.get_snapshot", "&sku=SKU-10003&sku=SKU-10001&sku=SKU-99999", "WH-002");
        Assert.Equal(["SKU-10001"], Skus(page));
    }

    [Theory]
    [InlineData("&limit=0")] [InlineData("&limit=201")] [InlineData("&limit=1&limit=2")] [InlineData("&limit=")]
    [InlineData("&unknown=1")] [InlineData("&period_days=30")] [InlineData("&sku=")] [InlineData("&sku=a%20b")]
    [InlineData("&sku=SKU-1&sku=SKU-1")] [InlineData("&sku=SKU-1%0A")] [InlineData("&cursor=%27")]
    [InlineData("&as_of=2026-12-24")] [InlineData("&as_of=2026-12-24T10:00:05.001Z")]
    [InlineData("&as_of=2026-12-24T09:54:59.999Z")] [InlineData("&warehouse_code=WH-002")]
    public async Task Malformed_or_unknown_parameters_are_rejected(string query)
    {
        var response = await erp.CallAsync("inventory.get_snapshot", query);
        Assert.Equal(HttpStatusCode.BadRequest, response.StatusCode);
        Assert.Contains("INVALID_REQUEST", await response.Content.ReadAsStringAsync());
    }

    [Theory]
    [InlineData("2026-12-24T10:00:05.000Z")]
    [InlineData("2026-12-24T09:55:00.000Z")]
    public async Task As_of_tolerates_clock_step_back(string asOf) => Assert.Equal(asOf,
        (await erp.ReadAsync("inventory.get_snapshot", $"&as_of={asOf}")).GetProperty("as_of").GetString());

    [Fact]
    public async Task More_than_fifty_skus_is_rejected()
    {
        string Query(int count) => string.Concat(Enumerable.Range(0, count).Select(i => $"&sku=S{i}"));
        Assert.Equal(HttpStatusCode.OK, (await erp.CallAsync("inventory.get_snapshot", Query(50))).StatusCode);
        Assert.Equal(HttpStatusCode.BadRequest, (await erp.CallAsync("inventory.get_snapshot", Query(51))).StatusCode);
    }

    [Fact]
    public async Task Concurrent_receiving_never_counts_the_same_goods_twice()
    {
        using var stop = new CancellationTokenSource(TimeSpan.FromSeconds(4));
        // 持續在單一交易內「收貨 5 個／退回 5 個」：任何一致的快照，庫存加未到貨都必須是 80。
        var writer = Task.Run(async () =>
        {
            await using var db = ErpFixture.CreateContext(erp.Connection);
            var moves = 0;
            while (!stop.IsCancellationRequested || moves % 2 != 0)
            {
                var delta = moves % 2 == 0 ? 5m : -5m;
                await using var transaction = await db.Database.BeginTransactionAsync();
                await db.Database.ExecuteSqlAsync($"""
                    UPDATE erp_inventory SET "OnHand" = "OnHand" + {delta}
                    WHERE "WarehouseId" = (SELECT "Id" FROM erp_warehouses WHERE "Code" = 'WH-001')
                      AND "ProductId" = (SELECT "Id" FROM erp_products WHERE "Sku" = 'SKU-10002')
                    """);
                await db.Database.ExecuteSqlAsync($"""
                    UPDATE erp_purchase_items SET "ReceivedQty" = "ReceivedQty" + {delta}
                    WHERE "OrderedQty" = 50 AND "ProductId" = (SELECT "Id" FROM erp_products WHERE "Sku" = 'SKU-10002')
                    """);
                await transaction.CommitAsync();
                moves++;
            }
            return moves;
        });
        var states = new HashSet<string>();
        while (!writer.IsCompleted)
        {
            var item = Item(await erp.ReadAsync("replenishment.get_inputs", "&sku=SKU-10002"), "SKU-10002");
            var values = Values(item, "on_hand", "open_incoming");
            states.Add(values[0]);
            Assert.Equal(80m, decimal.Parse(values[0]) + decimal.Parse(values[1]));
        }
        Assert.True(await writer > 2);
        Assert.Equal(2, states.Count); // 確認讀取期間真的看到收貨前後兩種狀態
    }

    [Fact]
    public async Task Database_failure_returns_retryable_error_without_details()
    {
        await using var db = ErpFixture.CreateContext(erp.Connection);
        await using var transaction = await db.Database.BeginTransactionAsync();
        await db.Database.ExecuteSqlRawAsync("LOCK TABLE erp_inventory IN ACCESS EXCLUSIVE MODE");
        var response = await erp.CallAsync("inventory.get_snapshot", "");
        var body = await response.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.ServiceUnavailable, response.StatusCode);
        Assert.DoesNotContain("erp_inventory", body);
        Assert.DoesNotContain("statement", body);
    }
}

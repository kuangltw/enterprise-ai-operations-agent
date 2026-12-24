using System.Text.Json.Nodes;
using EnterpriseDemoErp.Data;
using Microsoft.EntityFrameworkCore;
using Microsoft.EntityFrameworkCore.Infrastructure;
using Microsoft.EntityFrameworkCore.Migrations;
using Npgsql;

namespace EnterpriseDemoErp.Tests;

[Collection("erp")]
public sealed class SchemaAndContractTests(ErpFixture erp)
{
    private const string Initial = "202611120001_InitialErp";

    [Fact]
    public async Task Existing_m1_data_is_preserved_by_upgrade()
    {
        await using var db = ErpFixture.CreateContext(await ErpFixture.CreateDatabaseAsync());
        await MigrateToInitialAsync(db);
        await InsertLegacyAsync(db, "OLD-1", 10, 4);
        await db.Database.MigrateAsync();
        var row = await db.Inventories.SingleAsync();
        Assert.Equal((10m, 4m, 0m, 7L), (row.OnHand, row.Reserved, row.BackOrdered, row.RowVersion));
        Assert.Equal("PCS", (await db.Products.SingleAsync()).Unit);
    }

    [Theory]
    [InlineData("OLD-1", 3, 4)]
    [InlineData("含 空白", 10, 4)]
    public async Task Upgrade_stops_and_rolls_back_when_existing_data_breaks_the_contract(string sku, int onHand, int reserved)
    {
        await using var db = ErpFixture.CreateContext(await ErpFixture.CreateDatabaseAsync());
        await MigrateToInitialAsync(db);
        await InsertLegacyAsync(db, sku, onHand, reserved);
        await Assert.ThrowsAsync<PostgresException>(() => db.Database.MigrateAsync());
        Assert.Equal([Initial], await db.Database.GetAppliedMigrationsAsync());
    }

    // M1 的 ID 前綴只有 12 位數，EF Core 無法以完整 ID 指定目標；該 ID 已套用於既有資料庫，不能更改，
    // 因此改用 EF Core 自己推導的名稱指定。
    private static Task MigrateToInitialAsync(ErpDbContext db) =>
        db.GetService<IMigrator>().MigrateAsync(db.GetService<IMigrationsIdGenerator>().GetName(Initial));

    private static Task InsertLegacyAsync(ErpDbContext db, string sku, int onHand, int reserved) =>
        db.Database.ExecuteSqlAsync($"""
            WITH p AS (INSERT INTO erp_products VALUES (gen_random_uuid(), {sku}, 'x', true) RETURNING "Id"),
                 w AS (INSERT INTO erp_warehouses VALUES (gen_random_uuid(), 'OLD', 'x') RETURNING "Id")
            INSERT INTO erp_inventory SELECT w."Id", p."Id", {onHand}, {reserved}, 7 FROM p, w
            """);

    [Theory]
    [InlineData("UPDATE erp_inventory SET \"Reserved\" = \"OnHand\" + 1")]
    [InlineData("UPDATE erp_inventory SET \"BackOrdered\" = -1")]
    [InlineData("UPDATE erp_replenishment_policies SET \"PackSize\" = 0")]
    [InlineData("UPDATE erp_purchase_items SET \"ReceivedQty\" = \"OrderedQty\" + 1")]
    [InlineData("UPDATE erp_sales_items SET \"Quantity\" = 0")]
    [InlineData("UPDATE erp_sales_orders SET \"ShippedAt\" = NULL WHERE \"Status\" = 'shipped'")]
    [InlineData("UPDATE erp_sales_orders SET \"ShippedAt\" = now() WHERE \"Status\" = 'pending'")]
    [InlineData("UPDATE erp_purchase_orders SET \"Status\" = 'unknown'")]
    [InlineData("DELETE FROM erp_warehouses")]
    [InlineData("DELETE FROM erp_products")]
    public async Task Database_rejects_invalid_state(string sql)
    {
        await using var db = ErpFixture.CreateContext(erp.Connection);
        var error = await Assert.ThrowsAsync<PostgresException>(() => db.Database.ExecuteSqlRawAsync(sql));
        Assert.StartsWith("23", error.SqlState);
    }

    [Fact]
    public async Task Seed_is_repeatable_and_keeps_unrelated_data()
    {
        await using var db = ErpFixture.CreateContext(await ErpFixture.CreateDatabaseAsync());
        await db.Database.MigrateAsync();
        await DemoSeed.RunAsync(db, ErpFixture.AsOf);
        var own = new Domain.Warehouse { Id = Guid.NewGuid(), Code = "OWN", Name = "自建倉庫" };
        db.Add(own);
        db.Add(new Domain.Inventory { WarehouseId = own.Id, ProductId = (await db.Products.FirstAsync()).Id, OnHand = 3 });
        await db.SaveChangesAsync();
        var before = await DumpAsync(db);
        await DemoSeed.RunAsync(db, ErpFixture.AsOf);
        Assert.Equal(before, await DumpAsync(db));
    }

    private static async Task<string> DumpAsync(ErpDbContext db)
    {
        var result = "";
        foreach (var table in db.Model.GetEntityTypes().Select(e => e.GetTableName()!).Order())
#pragma warning disable EF1002 // 資料表名稱來自模型，不是外部輸入
            result += (await db.Database.SqlQueryRaw<string>(
                $"SELECT coalesce(string_agg(t::text, E'\\n' ORDER BY t::text), '') AS \"Value\" FROM {table} t").ToListAsync())[0];
#pragma warning restore EF1002
        return result;
    }

    [Fact]
    public async Task Openapi_matches_the_committed_contract()
    {
        var actual = JsonNode.Parse(await erp.Client.GetStringAsync("/openapi/v1.json"))!;
        actual.AsObject().Remove("servers"); // 測試主機位址不屬於契約
        var text = actual.ToJsonString(new() { WriteIndented = true, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping }).ReplaceLineEndings("\n") + "\n";
        var path = Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "../../../../../docs/api/erp-openapi.json"));
        // 只有明確要求時才更新基準；一般測試與 CI 發現差異就失敗。
        if (Environment.GetEnvironmentVariable("UPDATE_ERP_OPENAPI") == "1") await File.WriteAllTextAsync(path, text);
        Assert.Equal((await File.ReadAllTextAsync(path)).ReplaceLineEndings("\n"), text);
    }
}

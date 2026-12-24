using EnterpriseDemoErp.Domain;
using Microsoft.EntityFrameworkCore;

namespace EnterpriseDemoErp.Data;

/// <summary>Demo ERP 專用資料庫上下文；數量與狀態的不變條件由資料庫約束強制。</summary>
public sealed class ErpDbContext(DbContextOptions<ErpDbContext> options) : DbContext(options)
{
    public DbSet<Product> Products => Set<Product>();
    public DbSet<Warehouse> Warehouses => Set<Warehouse>();
    public DbSet<Inventory> Inventories => Set<Inventory>();
    public DbSet<Supplier> Suppliers => Set<Supplier>();
    public DbSet<ReplenishmentPolicy> ReplenishmentPolicies => Set<ReplenishmentPolicy>();
    public DbSet<SalesOrder> SalesOrders => Set<SalesOrder>();
    public DbSet<SalesItem> SalesItems => Set<SalesItem>();
    public DbSet<PurchaseOrder> PurchaseOrders => Set<PurchaseOrder>();
    public DbSet<PurchaseItem> PurchaseItems => Set<PurchaseItem>();

    // 所有數量統一精度；金額欄位留待 M4 採購寫入時定義。
    protected override void ConfigureConventions(ModelConfigurationBuilder configuration) =>
        configuration.Properties<decimal>().HavePrecision(14, 3);

    protected override void OnModelCreating(ModelBuilder modelBuilder)
    {
        modelBuilder.Entity<Product>(entity =>
        {
            // SKU 會交給模型並用於分頁比對，因此限制格式，排除空白與可夾帶指令的文字。
            entity.ToTable("erp_products", table => table.HasCheckConstraint(
                "CK_erp_products_Sku", "\"Sku\" ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$'"));
            entity.HasKey(e => e.Id);
            entity.Property(e => e.Sku).HasMaxLength(80).IsRequired();
            entity.Property(e => e.Name).HasMaxLength(200).IsRequired();
            entity.Property(e => e.Unit).HasMaxLength(20).HasDefaultValue("PCS").IsRequired();
            entity.HasIndex(e => e.Sku).IsUnique();
        });

        modelBuilder.Entity<Warehouse>(entity =>
        {
            entity.ToTable("erp_warehouses");
            entity.HasKey(e => e.Id);
            entity.Property(e => e.Code).HasMaxLength(50).IsRequired();
            entity.Property(e => e.Name).HasMaxLength(200).IsRequired();
            entity.HasIndex(e => e.Code).IsUnique();
        });

        // 外鍵一律 RESTRICT：刪除主檔不得無聲帶走庫存或交易。
        modelBuilder.Entity<Inventory>(entity =>
        {
            entity.ToTable("erp_inventory", table => table.HasCheckConstraint("CK_erp_inventory_Quantities",
                "\"OnHand\" >= 0 AND \"Reserved\" >= 0 AND \"BackOrdered\" >= 0 AND \"Reserved\" <= \"OnHand\""));
            entity.HasKey(e => new { e.WarehouseId, e.ProductId });
            entity.Property(e => e.BackOrdered).HasDefaultValue(0m);
            entity.Property(e => e.RowVersion).IsConcurrencyToken();
            entity.HasOne<Warehouse>().WithMany().HasForeignKey(e => e.WarehouseId).OnDelete(DeleteBehavior.Restrict);
            entity.HasOne<Product>().WithMany().HasForeignKey(e => e.ProductId).OnDelete(DeleteBehavior.Restrict);
        });

        modelBuilder.Entity<Supplier>(entity =>
        {
            entity.ToTable("erp_suppliers", table => table.HasCheckConstraint(
                "CK_erp_suppliers_LeadTime", "\"LeadTimeDays\" BETWEEN 0 AND 365"));
            entity.HasKey(e => e.Id);
            entity.Property(e => e.Name).HasMaxLength(200).IsRequired();
        });

        modelBuilder.Entity<ReplenishmentPolicy>(entity =>
        {
            entity.ToTable("erp_replenishment_policies", table => table.HasCheckConstraint(
                "CK_erp_replenishment_policies_Quantities",
                "\"SafetyStock\" >= 0 AND \"TargetStock\" >= 0 AND \"Moq\" >= 0 AND \"PackSize\" > 0"));
            entity.HasKey(e => new { e.WarehouseId, e.ProductId });
            entity.HasOne<Warehouse>().WithMany().HasForeignKey(e => e.WarehouseId).OnDelete(DeleteBehavior.Restrict);
            entity.HasOne<Product>().WithMany().HasForeignKey(e => e.ProductId).OnDelete(DeleteBehavior.Restrict);
            entity.HasOne<Supplier>().WithMany().HasForeignKey(e => e.SupplierId).OnDelete(DeleteBehavior.Restrict);
        });

        modelBuilder.Entity<SalesOrder>(entity =>
        {
            entity.ToTable("erp_sales_orders", table =>
            {
                table.HasCheckConstraint("CK_erp_sales_orders_Status",
                    "\"Status\" IN ('pending', 'shipped', 'cancelled')");
                table.HasCheckConstraint("CK_erp_sales_orders_ShippedAt",
                    "(\"Status\" = 'shipped') = (\"ShippedAt\" IS NOT NULL)");
            });
            entity.HasKey(e => e.Id);
            entity.Property(e => e.Status).HasMaxLength(20).IsRequired();
            entity.HasIndex(e => new { e.WarehouseId, e.ShippedAt });
            entity.HasOne<Warehouse>().WithMany().HasForeignKey(e => e.WarehouseId).OnDelete(DeleteBehavior.Restrict);
        });

        modelBuilder.Entity<SalesItem>(entity =>
        {
            entity.ToTable("erp_sales_items", table => table.HasCheckConstraint(
                "CK_erp_sales_items_Quantity", "\"Quantity\" > 0"));
            entity.HasKey(e => new { e.SalesOrderId, e.ProductId });
            entity.HasOne<SalesOrder>().WithMany().HasForeignKey(e => e.SalesOrderId).OnDelete(DeleteBehavior.Restrict);
            entity.HasOne<Product>().WithMany().HasForeignKey(e => e.ProductId).OnDelete(DeleteBehavior.Restrict);
        });

        modelBuilder.Entity<PurchaseOrder>(entity =>
        {
            entity.ToTable("erp_purchase_orders", table => table.HasCheckConstraint("CK_erp_purchase_orders_Status",
                "\"Status\" IN ('open', 'partially_received', 'received', 'cancelled')"));
            entity.HasKey(e => e.Id);
            entity.Property(e => e.Status).HasMaxLength(20).IsRequired();
            entity.HasIndex(e => new { e.WarehouseId, e.Status });
            entity.HasOne<Warehouse>().WithMany().HasForeignKey(e => e.WarehouseId).OnDelete(DeleteBehavior.Restrict);
            entity.HasOne<Supplier>().WithMany().HasForeignKey(e => e.SupplierId).OnDelete(DeleteBehavior.Restrict);
        });

        modelBuilder.Entity<PurchaseItem>(entity =>
        {
            entity.ToTable("erp_purchase_items", table => table.HasCheckConstraint("CK_erp_purchase_items_Quantities",
                "\"OrderedQty\" > 0 AND \"ReceivedQty\" >= 0 AND \"ReceivedQty\" <= \"OrderedQty\""));
            entity.HasKey(e => new { e.PurchaseOrderId, e.ProductId });
            entity.HasOne<PurchaseOrder>().WithMany().HasForeignKey(e => e.PurchaseOrderId).OnDelete(DeleteBehavior.Restrict);
            entity.HasOne<Product>().WithMany().HasForeignKey(e => e.ProductId).OnDelete(DeleteBehavior.Restrict);
        });
    }
}

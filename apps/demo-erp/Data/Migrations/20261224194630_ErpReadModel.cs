using System;
using Microsoft.EntityFrameworkCore.Migrations;

#nullable disable

namespace EnterpriseDemoErp.Data.Migrations
{
    /// <inheritdoc />
    public partial class ErpReadModel : Migration
    {
        /// <inheritdoc />
        protected override void Up(MigrationBuilder migrationBuilder)
        {
            migrationBuilder.DropForeignKey(
                name: "FK_erp_inventory_erp_products_ProductId",
                table: "erp_inventory");

            migrationBuilder.DropForeignKey(
                name: "FK_erp_inventory_erp_warehouses_WarehouseId",
                table: "erp_inventory");

            migrationBuilder.AddColumn<string>(
                name: "Unit",
                table: "erp_products",
                type: "character varying(20)",
                maxLength: 20,
                nullable: false,
                defaultValue: "PCS");

            migrationBuilder.AddColumn<decimal>(
                name: "BackOrdered",
                table: "erp_inventory",
                type: "numeric(14,3)",
                precision: 14,
                scale: 3,
                nullable: false,
                defaultValue: 0m);

            migrationBuilder.CreateTable(
                name: "erp_sales_orders",
                columns: table => new
                {
                    Id = table.Column<Guid>(type: "uuid", nullable: false),
                    WarehouseId = table.Column<Guid>(type: "uuid", nullable: false),
                    Status = table.Column<string>(type: "character varying(20)", maxLength: 20, nullable: false),
                    ShippedAt = table.Column<DateTimeOffset>(type: "timestamp with time zone", nullable: true)
                },
                constraints: table =>
                {
                    table.PrimaryKey("PK_erp_sales_orders", x => x.Id);
                    table.CheckConstraint("CK_erp_sales_orders_ShippedAt", "(\"Status\" = 'shipped') = (\"ShippedAt\" IS NOT NULL)");
                    table.CheckConstraint("CK_erp_sales_orders_Status", "\"Status\" IN ('pending', 'shipped', 'cancelled')");
                    table.ForeignKey(
                        name: "FK_erp_sales_orders_erp_warehouses_WarehouseId",
                        column: x => x.WarehouseId,
                        principalTable: "erp_warehouses",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Restrict);
                });

            migrationBuilder.CreateTable(
                name: "erp_suppliers",
                columns: table => new
                {
                    Id = table.Column<Guid>(type: "uuid", nullable: false),
                    Name = table.Column<string>(type: "character varying(200)", maxLength: 200, nullable: false),
                    LeadTimeDays = table.Column<int>(type: "integer", nullable: false)
                },
                constraints: table =>
                {
                    table.PrimaryKey("PK_erp_suppliers", x => x.Id);
                    table.CheckConstraint("CK_erp_suppliers_LeadTime", "\"LeadTimeDays\" BETWEEN 0 AND 365");
                });

            migrationBuilder.CreateTable(
                name: "erp_sales_items",
                columns: table => new
                {
                    SalesOrderId = table.Column<Guid>(type: "uuid", nullable: false),
                    ProductId = table.Column<Guid>(type: "uuid", nullable: false),
                    Quantity = table.Column<decimal>(type: "numeric(14,3)", precision: 14, scale: 3, nullable: false)
                },
                constraints: table =>
                {
                    table.PrimaryKey("PK_erp_sales_items", x => new { x.SalesOrderId, x.ProductId });
                    table.CheckConstraint("CK_erp_sales_items_Quantity", "\"Quantity\" > 0");
                    table.ForeignKey(
                        name: "FK_erp_sales_items_erp_products_ProductId",
                        column: x => x.ProductId,
                        principalTable: "erp_products",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Restrict);
                    table.ForeignKey(
                        name: "FK_erp_sales_items_erp_sales_orders_SalesOrderId",
                        column: x => x.SalesOrderId,
                        principalTable: "erp_sales_orders",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Restrict);
                });

            migrationBuilder.CreateTable(
                name: "erp_purchase_orders",
                columns: table => new
                {
                    Id = table.Column<Guid>(type: "uuid", nullable: false),
                    WarehouseId = table.Column<Guid>(type: "uuid", nullable: false),
                    SupplierId = table.Column<Guid>(type: "uuid", nullable: false),
                    Status = table.Column<string>(type: "character varying(20)", maxLength: 20, nullable: false),
                    OrderedAt = table.Column<DateTimeOffset>(type: "timestamp with time zone", nullable: false)
                },
                constraints: table =>
                {
                    table.PrimaryKey("PK_erp_purchase_orders", x => x.Id);
                    table.CheckConstraint("CK_erp_purchase_orders_Status", "\"Status\" IN ('open', 'partially_received', 'received', 'cancelled')");
                    table.ForeignKey(
                        name: "FK_erp_purchase_orders_erp_suppliers_SupplierId",
                        column: x => x.SupplierId,
                        principalTable: "erp_suppliers",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Restrict);
                    table.ForeignKey(
                        name: "FK_erp_purchase_orders_erp_warehouses_WarehouseId",
                        column: x => x.WarehouseId,
                        principalTable: "erp_warehouses",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Restrict);
                });

            migrationBuilder.CreateTable(
                name: "erp_replenishment_policies",
                columns: table => new
                {
                    WarehouseId = table.Column<Guid>(type: "uuid", nullable: false),
                    ProductId = table.Column<Guid>(type: "uuid", nullable: false),
                    SupplierId = table.Column<Guid>(type: "uuid", nullable: false),
                    SafetyStock = table.Column<decimal>(type: "numeric(14,3)", precision: 14, scale: 3, nullable: false),
                    TargetStock = table.Column<decimal>(type: "numeric(14,3)", precision: 14, scale: 3, nullable: false),
                    Moq = table.Column<decimal>(type: "numeric(14,3)", precision: 14, scale: 3, nullable: false),
                    PackSize = table.Column<decimal>(type: "numeric(14,3)", precision: 14, scale: 3, nullable: false)
                },
                constraints: table =>
                {
                    table.PrimaryKey("PK_erp_replenishment_policies", x => new { x.WarehouseId, x.ProductId });
                    table.CheckConstraint("CK_erp_replenishment_policies_Quantities", "\"SafetyStock\" >= 0 AND \"TargetStock\" >= 0 AND \"Moq\" >= 0 AND \"PackSize\" > 0");
                    table.ForeignKey(
                        name: "FK_erp_replenishment_policies_erp_products_ProductId",
                        column: x => x.ProductId,
                        principalTable: "erp_products",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Restrict);
                    table.ForeignKey(
                        name: "FK_erp_replenishment_policies_erp_suppliers_SupplierId",
                        column: x => x.SupplierId,
                        principalTable: "erp_suppliers",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Restrict);
                    table.ForeignKey(
                        name: "FK_erp_replenishment_policies_erp_warehouses_WarehouseId",
                        column: x => x.WarehouseId,
                        principalTable: "erp_warehouses",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Restrict);
                });

            migrationBuilder.CreateTable(
                name: "erp_purchase_items",
                columns: table => new
                {
                    PurchaseOrderId = table.Column<Guid>(type: "uuid", nullable: false),
                    ProductId = table.Column<Guid>(type: "uuid", nullable: false),
                    OrderedQty = table.Column<decimal>(type: "numeric(14,3)", precision: 14, scale: 3, nullable: false),
                    ReceivedQty = table.Column<decimal>(type: "numeric(14,3)", precision: 14, scale: 3, nullable: false)
                },
                constraints: table =>
                {
                    table.PrimaryKey("PK_erp_purchase_items", x => new { x.PurchaseOrderId, x.ProductId });
                    table.CheckConstraint("CK_erp_purchase_items_Quantities", "\"OrderedQty\" > 0 AND \"ReceivedQty\" >= 0 AND \"ReceivedQty\" <= \"OrderedQty\"");
                    table.ForeignKey(
                        name: "FK_erp_purchase_items_erp_products_ProductId",
                        column: x => x.ProductId,
                        principalTable: "erp_products",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Restrict);
                    table.ForeignKey(
                        name: "FK_erp_purchase_items_erp_purchase_orders_PurchaseOrderId",
                        column: x => x.PurchaseOrderId,
                        principalTable: "erp_purchase_orders",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Restrict);
                });

            migrationBuilder.AddCheckConstraint(
                name: "CK_erp_products_Sku",
                table: "erp_products",
                sql: "\"Sku\" ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$'");

            migrationBuilder.AddCheckConstraint(
                name: "CK_erp_inventory_Quantities",
                table: "erp_inventory",
                sql: "\"OnHand\" >= 0 AND \"Reserved\" >= 0 AND \"BackOrdered\" >= 0 AND \"Reserved\" <= \"OnHand\"");

            migrationBuilder.CreateIndex(
                name: "IX_erp_purchase_items_ProductId",
                table: "erp_purchase_items",
                column: "ProductId");

            migrationBuilder.CreateIndex(
                name: "IX_erp_purchase_orders_SupplierId",
                table: "erp_purchase_orders",
                column: "SupplierId");

            migrationBuilder.CreateIndex(
                name: "IX_erp_purchase_orders_WarehouseId_Status",
                table: "erp_purchase_orders",
                columns: new[] { "WarehouseId", "Status" });

            migrationBuilder.CreateIndex(
                name: "IX_erp_replenishment_policies_ProductId",
                table: "erp_replenishment_policies",
                column: "ProductId");

            migrationBuilder.CreateIndex(
                name: "IX_erp_replenishment_policies_SupplierId",
                table: "erp_replenishment_policies",
                column: "SupplierId");

            migrationBuilder.CreateIndex(
                name: "IX_erp_sales_items_ProductId",
                table: "erp_sales_items",
                column: "ProductId");

            migrationBuilder.CreateIndex(
                name: "IX_erp_sales_orders_WarehouseId_ShippedAt",
                table: "erp_sales_orders",
                columns: new[] { "WarehouseId", "ShippedAt" });

            migrationBuilder.AddForeignKey(
                name: "FK_erp_inventory_erp_products_ProductId",
                table: "erp_inventory",
                column: "ProductId",
                principalTable: "erp_products",
                principalColumn: "Id",
                onDelete: ReferentialAction.Restrict);

            migrationBuilder.AddForeignKey(
                name: "FK_erp_inventory_erp_warehouses_WarehouseId",
                table: "erp_inventory",
                column: "WarehouseId",
                principalTable: "erp_warehouses",
                principalColumn: "Id",
                onDelete: ReferentialAction.Restrict);
        }

        /// <inheritdoc />
        protected override void Down(MigrationBuilder migrationBuilder)
        {
            migrationBuilder.DropForeignKey(
                name: "FK_erp_inventory_erp_products_ProductId",
                table: "erp_inventory");

            migrationBuilder.DropForeignKey(
                name: "FK_erp_inventory_erp_warehouses_WarehouseId",
                table: "erp_inventory");

            migrationBuilder.DropTable(
                name: "erp_purchase_items");

            migrationBuilder.DropTable(
                name: "erp_replenishment_policies");

            migrationBuilder.DropTable(
                name: "erp_sales_items");

            migrationBuilder.DropTable(
                name: "erp_purchase_orders");

            migrationBuilder.DropTable(
                name: "erp_sales_orders");

            migrationBuilder.DropTable(
                name: "erp_suppliers");

            migrationBuilder.DropCheckConstraint(
                name: "CK_erp_products_Sku",
                table: "erp_products");

            migrationBuilder.DropCheckConstraint(
                name: "CK_erp_inventory_Quantities",
                table: "erp_inventory");

            migrationBuilder.DropColumn(
                name: "Unit",
                table: "erp_products");

            migrationBuilder.DropColumn(
                name: "BackOrdered",
                table: "erp_inventory");

            migrationBuilder.AddForeignKey(
                name: "FK_erp_inventory_erp_products_ProductId",
                table: "erp_inventory",
                column: "ProductId",
                principalTable: "erp_products",
                principalColumn: "Id",
                onDelete: ReferentialAction.Cascade);

            migrationBuilder.AddForeignKey(
                name: "FK_erp_inventory_erp_warehouses_WarehouseId",
                table: "erp_inventory",
                column: "WarehouseId",
                principalTable: "erp_warehouses",
                principalColumn: "Id",
                onDelete: ReferentialAction.Cascade);
        }
    }
}

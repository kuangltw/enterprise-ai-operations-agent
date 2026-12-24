namespace EnterpriseDemoErp.Domain;

/// <summary>商品主檔；SKU 的唯一性與格式由資料庫約束。</summary>
public sealed class Product
{
    public Guid Id { get; set; }
    public string Sku { get; set; } = string.Empty;
    public string Name { get; set; } = string.Empty;
    public string Unit { get; set; } = "PCS";
    public bool IsActive { get; set; } = true;
}

/// <summary>ERP 倉庫主檔；與 Agent 租戶的授權對應由另一系統管理。</summary>
public sealed class Warehouse
{
    public Guid Id { get; set; }
    public string Code { get; set; } = string.Empty;
    public string Name { get; set; } = string.Empty;
}

/// <summary>以倉庫及商品識別的庫存資料。</summary>
public sealed class Inventory
{
    public Guid WarehouseId { get; set; }
    public Guid ProductId { get; set; }
    /// <summary>倉庫內實體數量，包含已保留的數量。</summary>
    public decimal OnHand { get; set; }
    /// <summary>已分配給未出貨訂單的數量，不得大於 <see cref="OnHand"/>。</summary>
    public decimal Reserved { get; set; }
    /// <summary>尚無庫存可分配的客戶需求；與 <see cref="Reserved"/> 不重疊，避免計算時重複扣除。</summary>
    public decimal BackOrdered { get; set; }
    /// <summary>EF Core 並行權杖；更新策略須由寫入流程另行維護。</summary>
    public long RowVersion { get; set; }
}

/// <summary>供應商與交期。</summary>
public sealed class Supplier
{
    public Guid Id { get; set; }
    public string Name { get; set; } = string.Empty;
    public int LeadTimeDays { get; set; }
}

/// <summary>每個倉庫與商品的補貨設定；沒有設定時呼叫端必須視為資料不足。</summary>
public sealed class ReplenishmentPolicy
{
    public Guid WarehouseId { get; set; }
    public Guid ProductId { get; set; }
    public Guid SupplierId { get; set; }
    public decimal SafetyStock { get; set; }
    public decimal TargetStock { get; set; }
    public decimal Moq { get; set; }
    public decimal PackSize { get; set; }
}

/// <summary>銷售單；只有已出貨者計入銷量，且必須有出貨時間。</summary>
public sealed class SalesOrder
{
    public const string Pending = "pending";
    public const string Shipped = "shipped";
    public const string Cancelled = "cancelled";

    public Guid Id { get; set; }
    public Guid WarehouseId { get; set; }
    public string Status { get; set; } = Pending;
    public DateTimeOffset? ShippedAt { get; set; }
}

public sealed class SalesItem
{
    public Guid SalesOrderId { get; set; }
    public Guid ProductId { get; set; }
    public decimal Quantity { get; set; }
}

/// <summary>採購單；只有 <see cref="Open"/> 與 <see cref="PartiallyReceived"/> 計入未到貨。</summary>
public sealed class PurchaseOrder
{
    public const string Open = "open";
    public const string PartiallyReceived = "partially_received";
    public const string Received = "received";
    public const string Cancelled = "cancelled";

    public Guid Id { get; set; }
    public Guid WarehouseId { get; set; }
    public Guid SupplierId { get; set; }
    public string Status { get; set; } = Open;
    public DateTimeOffset OrderedAt { get; set; }
}

public sealed class PurchaseItem
{
    public Guid PurchaseOrderId { get; set; }
    public Guid ProductId { get; set; }
    public decimal OrderedQty { get; set; }
    public decimal ReceivedQty { get; set; }
}

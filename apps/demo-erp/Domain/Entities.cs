namespace EnterpriseDemoErp.Domain;

// M1 最小資料模型；不包含採購業務邏輯。
/// <summary>商品主檔；SKU 的唯一性由資料庫模型約束。</summary>
public sealed class Product
{
    public Guid Id { get; set; }
    public string Sku { get; set; } = string.Empty;
    public string Name { get; set; } = string.Empty;
    public bool IsActive { get; set; } = true;
}

/// <summary>ERP 倉庫主檔；與 Agent 租戶的授權對應由另一系統管理。</summary>
public sealed class Warehouse
{
    public Guid Id { get; set; }
    public string Code { get; set; } = string.Empty;
    public string Name { get; set; } = string.Empty;
}

/// <summary>以倉庫及商品識別的庫存資料；尚未包含採購交易邏輯。</summary>
public sealed class Inventory
{
    public Guid WarehouseId { get; set; }
    public Guid ProductId { get; set; }
    public decimal OnHand { get; set; }
    public decimal Reserved { get; set; }
    /// <summary>EF Core 並行權杖；更新策略須由寫入流程另行維護。</summary>
    public long RowVersion { get; set; }
}

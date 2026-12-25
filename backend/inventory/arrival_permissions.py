"""读取角色对群通知表只有按列授权（不给消息正文），就绪检查要逐列查。

不能放进 health.REQUIRED_INVENTORY_COLUMNS：那里用 SELECT * 看表结构，按列授权的角色会直接报错。
"""

GROUP_DELIVERY_TABLE = "inventory_replenishment_group_deliveries"
# 和迁移 0024 里授权的列一致。
GROUP_DELIVERY_READ_COLUMNS = (
    "id", "plan_ids", "target_group_name", "status", "claimed_by", "created_at", "delivered_at",
)


def validate_group_delivery_read(cursor) -> None:
    for column in GROUP_DELIVERY_READ_COLUMNS:
        cursor.execute(
            "SELECT has_column_privilege(current_user,%s,%s,'SELECT')", [GROUP_DELIVERY_TABLE, column])
        if cursor.fetchone()[0] is not True:
            raise ValueError("inventory_reader_group_delivery_columns_missing")

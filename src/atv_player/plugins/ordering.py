"""多插件整体移动的纯顺序计算,供排序对话框与源管理表格共用。

上移/下移:每个选中项与其相邻的未选中项换位(选中项之间不互换),
连选的块整体挪一格,散选的逐项各挪一格,组内相对顺序天然保持。
置顶/置底:选中项按原相对顺序整体挪到队首/队尾。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence


def order_after_step_move(
    plugin_ids: Sequence[int],
    selected_ids: Iterable[int],
    direction: int,
) -> list[int]:
    """direction=-1 上移一位、+1 下移一位,返回移动后的完整新顺序。"""
    order = [int(plugin_id) for plugin_id in plugin_ids]
    selected = {int(plugin_id) for plugin_id in selected_ids}
    if not selected:
        return order
    if direction < 0:
        # 从上往下扫:选中项只要上方是未选中项就换位一次,选中项之间不互相跨越。
        for index in range(1, len(order)):
            if order[index] in selected and order[index - 1] not in selected:
                order[index - 1], order[index] = order[index], order[index - 1]
    else:
        # 下移对称:从下往上扫。
        for index in range(len(order) - 2, -1, -1):
            if order[index] in selected and order[index + 1] not in selected:
                order[index], order[index + 1] = order[index + 1], order[index]
    return order


def order_after_edge_move(
    plugin_ids: Sequence[int],
    selected_ids: Iterable[int],
    top: bool,
) -> list[int]:
    """top=True 置顶、False 置底;选中组内与未选中组内的相对顺序都保持不变。"""
    order = [int(plugin_id) for plugin_id in plugin_ids]
    selected = {int(plugin_id) for plugin_id in selected_ids}
    if not selected:
        return order
    head = [plugin_id for plugin_id in order if (plugin_id in selected) == top]
    tail = [plugin_id for plugin_id in order if (plugin_id in selected) != top]
    return head + tail

from atv_player.plugins.ordering import order_after_edge_move, order_after_step_move


def test_step_move_up_shifts_contiguous_block_as_whole() -> None:
    assert order_after_step_move([1, 2, 3, 4], [2, 3], -1) == [2, 3, 1, 4]


def test_step_move_down_shifts_contiguous_block_as_whole() -> None:
    assert order_after_step_move([1, 2, 3, 4], [2, 3], 1) == [1, 4, 2, 3]


def test_step_move_up_moves_each_scattered_selection_one_slot() -> None:
    assert order_after_step_move([1, 2, 3, 4, 5], [2, 4], -1) == [2, 1, 4, 3, 5]


def test_step_move_down_moves_each_scattered_selection_one_slot() -> None:
    assert order_after_step_move([1, 2, 3, 4, 5], [2, 4], 1) == [1, 3, 2, 5, 4]


def test_step_move_single_selection_matches_adjacent_swap() -> None:
    assert order_after_step_move([1, 2, 3], [2], -1) == [2, 1, 3]
    assert order_after_step_move([1, 2, 3], [2], 1) == [1, 3, 2]


def test_step_move_keeps_order_when_selection_is_pinned_at_edge() -> None:
    assert order_after_step_move([1, 2, 3], [1], -1) == [1, 2, 3]
    assert order_after_step_move([1, 2, 3], [3], 1) == [1, 2, 3]
    assert order_after_step_move([1, 2, 3], [1, 2, 3], -1) == [1, 2, 3]


def test_step_move_with_partial_edge_selection_only_moves_reachable_items() -> None:
    # 行 0 已到顶不动,行 2 的选中项仍可上移一格
    assert order_after_step_move([1, 2, 3], [1, 3], -1) == [1, 3, 2]


def test_step_move_with_empty_selection_keeps_order() -> None:
    assert order_after_step_move([1, 2, 3], [], -1) == [1, 2, 3]
    assert order_after_step_move([1, 2, 3], [], 1) == [1, 2, 3]


def test_edge_move_top_keeps_relative_order_inside_and_outside_selection() -> None:
    assert order_after_edge_move([1, 2, 3, 4, 5], [2, 4], True) == [2, 4, 1, 3, 5]


def test_edge_move_bottom_keeps_relative_order_inside_and_outside_selection() -> None:
    assert order_after_edge_move([1, 2, 3, 4, 5], [2, 4], False) == [1, 3, 5, 2, 4]


def test_edge_move_is_noop_when_selection_already_at_edge() -> None:
    assert order_after_edge_move([1, 2, 3], [1, 2], True) == [1, 2, 3]
    assert order_after_edge_move([1, 2, 3], [2, 3], False) == [1, 2, 3]


def test_edge_move_with_empty_selection_keeps_order() -> None:
    assert order_after_edge_move([1, 2, 3], [], True) == [1, 2, 3]
    assert order_after_edge_move([1, 2, 3], [], False) == [1, 2, 3]

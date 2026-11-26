from ..plug_windows.service import pickup_slots


def usable_windows(slots, budget) -> tuple:
    """只保留恢复后仍有正功率预算的时格。

    budget 是扣除跳闸时格后重新编列的 15 分钟功率表，零值时格视为恢复前不可用。
    """
    return tuple(slot for slot in slots
                 if budget.get((slot.plug.circuit, slot.span.start), 0) > 0)


def recovery_windows(arrival, plugs, feeds, budget, now: int, reserve_minutes: int) -> tuple:
    if reserve_minutes < 0:
        raise ValueError("整备留缓不可为负")
    return usable_windows(pickup_slots(arrival, plugs, feeds, now, reserve_minutes), budget)


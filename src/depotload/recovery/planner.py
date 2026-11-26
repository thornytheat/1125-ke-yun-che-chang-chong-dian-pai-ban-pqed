from collections import defaultdict
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import isfinite

from ..depot_allocation.contracts import Allocation, Order, ShiftPlan
from ..dispatch_recheck.reconciliation import audit_plan
from .contracts import CONTINUE, MANUAL, SWITCH, RecoveryDecision, RecoveryPlan
from .windows import recovery_windows

CENT = Decimal(".01")


def _key(value) -> str:
    return str(value).strip().upper()


def _admitted(receipts, roster, shift_start):
    admitted = {_key(duty) for duty in roster}
    return [row for row in receipts
            if row.start >= shift_start and _key(row.duty) in admitted]


def metered_load(receipts, plug_circuit, shift_start: int, roster) -> dict[tuple[str, int], Decimal]:
    """本班已发生的充电按 15 分钟时格折成功耗。

    每份回执的实收电量（结束减起始读数）就是所在时格的用电；同一份回执重复上报
    只扣一次余量。未验签回执虽不抵缺口，但电量已实际出网，占去的馈线余量不能
    忽略，否则恢复排班会把同一份功率再卖一次。非本班回执不计，避免错误车次的
    读数占掉余量。
    """
    admitted = {_key(duty) for duty in roster}
    seen = set()
    load = defaultdict(Decimal)
    for row in receipts:
        if row.start < shift_start or _key(row.duty) not in admitted or row in seen:
            continue
        seen.add(row)
        circuit = plug_circuit.get(row.bay)
        if circuit:
            _spread(load, circuit, row.start, row.ending, row.delivered)
    return dict(load)


def _spread(load, circuit, start, stop, kwh, step=15):
    """把一段回执的电量按 15 分钟时格摊开，跨格回执不会全压在一格上。"""
    span = stop - start
    if span <= 0:
        return
    cursor = start
    while cursor < stop:
        width = min(step, stop - cursor)
        load[(circuit, cursor)] += kwh * Decimal(width) / Decimal(span)
        cursor += step


def held_load(holding, shift_start: int) -> dict[tuple[str, int], Decimal]:
    """未受跳闸影响、仍按原计划执行的枪账，其电量同样占用馈线余量。"""
    load = defaultdict(Decimal)
    for cell in holding:
        if cell.start >= shift_start:
            load[(cell.circuit, cell.start)] += cell.kwh
    return dict(load)


def residual_budget(feed_kw, load, step=15) -> dict[tuple[str, int], float]:
    """原馈线功率扣除已发生充电后的可用功率，不低于零。"""
    budget = {}
    for key, limit in sorted(feed_kw.items()):
        consumed = load.get(key, Decimal(0)) * Decimal(60) / Decimal(step)
        budget[key] = max(0.0, float(Decimal(str(limit)) - consumed))
    return budget


def _plugged_until(receipts) -> dict[str, int]:
    horizon = {}
    for row in receipts:
        key = _key(row.duty)
        horizon[key] = max(horizon.get(key, 0), row.ending)
    return horizon


def _seed_occupancy(receipts, coach_by_duty, step=15):
    """本班已发生的插枪时格先占住，恢复排班不得把同一枪位或同一车辆再排一次。

    占用按回执覆盖的每个 15 分钟时格计，跨格回执不能只占首格。
    """
    bays = set()
    coaches = set()
    for row in receipts:
        coach = coach_by_duty.get(_key(row.duty))
        if not coach:
            continue
        for cell in range(row.start, row.ending, step):
            bays.add((row.bay, cell))
            coaches.add((coach, cell))
    return bays, coaches


def _attempt(row, slots, preferred, occupied, occupied_coach, feed_kw, committed, selected_kw):
    ordered = sorted(slots, key=lambda item: (item.span.start, item.plug.bay not in preferred,
                                              -item.input_kw, item.plug.bay))
    grid = defaultdict(Decimal)
    grid.update(committed)
    tentative = []
    active_starts = set()
    reasons = set()
    current = row["residual"]
    for slot in ordered:
        start = slot.span.start
        bay_key = (slot.plug.bay, start)
        circuit_key = (slot.plug.circuit, start)
        if start in active_starts or (row["coach"], start) in occupied_coach:
            reasons.add("同一车辆不可双枪充电")
            continue
        if bay_key in occupied:
            reasons.add("充电枪位已被占用")
            continue
        configured = min(feed_kw.get(circuit_key, 0), selected_kw)
        hours = Decimal(slot.span.minutes) / 60
        headroom = Decimal(str(configured)) * hours - grid[circuit_key]
        usable = min(headroom, Decimal(str(slot.input_kw)) * hours, current)
        delivered = usable.quantize(CENT, rounding=ROUND_FLOOR)
        if delivered <= 0:
            reasons.add("同馈线功率不足")
            continue
        tentative.append(Allocation(row["duty"], row["coach"], slot.plug.bay, slot.plug.circuit,
                                    start, slot.span.stop, delivered))
        active_starts.add(start)
        grid[circuit_key] += delivered
        current -= delivered
        if current <= 0:
            break
    if current > 0:
        return None, reasons, current
    return tentative, reasons, Decimal(0)


def _decision(row, assigned, action, used, origin, reasons):
    return RecoveryDecision(row["duty"], row["coach"], row["departure"], row["needed"],
                            row["verified"], row["residual"], assigned, action, used,
                            origin, tuple(reasons))


def plan_recovery(fleets, demand, ledger, plugs, feeds, feed_kw, capacity: int,
                  reserve_minutes: int, affected, receipts=(), planned_bays=None,
                  holding=(), reserved_trips: int = 0, shift_start: int = 0,
                  selected_kw: float = 150.0, config_digest: str = "") -> RecoveryPlan:
    """馈线跳闸中断后的恢复安排。

    * 已核实电量只用于抵扣一次缺口——未验签、非本班回执不抵缺口；已核实覆盖
      剩余缺口的车不续充，直接免补电交班，避免弃电与重复补电；
    * 剩余缺口按离场先后处理：只赶得上一班的车先占恢复窗口，已插枪的同路车
      在不挤占后续车次的前提下续充；
    * 恢复窗口从插枪结束与馈线恢复之后起算，仍守原馈线功率、整备留缓和本班
      剩余车次额度；已发生的充电和未受影响的既有枪账先扣减同格余量；
    * 任一应补车次无法在离场前补齐，该车不签发充电单、转人工；恢复单整体验算
      不通过时全部不签发。
    """
    if type(capacity) is not int or capacity < 0:
        raise ValueError("本班容量配额无效")
    if type(reserved_trips) is not int or reserved_trips < 0 or reserved_trips > capacity:
        raise ValueError("已占用班次额度须在本班配额之内")
    if type(reserve_minutes) is not int or reserve_minutes < 0:
        raise ValueError("整备留缓不可为负")
    if not isfinite(selected_kw) or selected_kw < 0:
        raise ValueError("单枪功率上限无效")
    if type(shift_start) is not int or shift_start < 0:
        raise ValueError("本班开始时点非法")
    affected_keys = {_key(item) for item in affected}
    planned = {_key(k): tuple(v) if isinstance(v, (list, tuple)) else (v,)
               for k, v in (planned_bays or {}).items()}
    plug_circuit = {plug.bay: plug.circuit for plug in plugs}
    coach_by_duty = {_key(row.duty): row.coach for row in fleets}
    demand_by_duty = {_key(k): Decimal(str(v)) for k, v in demand.items()}
    live = _admitted(receipts, [row.duty for row in fleets], shift_start)
    horizon = _plugged_until(live)
    load = metered_load(receipts, plug_circuit, shift_start, [row.duty for row in fleets])
    for key, value in held_load(holding, shift_start).items():
        load[key] = load.get(key, Decimal(0)) + value
    budget = residual_budget(feed_kw, load)

    departures = {}
    rows = []
    settled = []
    for fleet in fleets:
        key = _key(fleet.duty)
        if key not in affected_keys:
            continue
        needed = demand_by_duty.get(key, Decimal(0)).quantize(CENT, rounding=ROUND_CEILING)
        verified = ledger.kwh_for(key).quantize(CENT, rounding=ROUND_FLOOR)
        residual = max(Decimal(0), needed - verified).quantize(CENT, rounding=ROUND_CEILING)
        departures[key] = fleet.departure
        if residual <= 0:
            settled.append(key)
            continue
        rows.append({"fleet": fleet, "duty": key, "coach": fleet.coach,
                     "departure": fleet.departure, "needed": needed,
                     "verified": verified, "residual": residual,
                     "plugged": key in ledger.duties})
    rows.sort(key=lambda item: (item["departure"], not item["fleet"].lift_required,
                                -item["residual"], item["duty"]))
    occupied, occupied_coach = _seed_occupancy(live, coach_by_duty)
    for cell in holding:
        if cell.start >= shift_start:
            occupied.add((cell.bay, cell.start))
            coach = coach_by_duty.get(_key(cell.duty))
            if coach:
                occupied_coach.add((coach, cell.start))
    committed = defaultdict(Decimal)
    decisions, cells, charged = [], [], reserved_trips
    for row in rows:
        key = row["duty"]
        origin = planned.get(key, ())
        actual = ledger.duties[key].bays if row["plugged"] else ()
        preference = actual + tuple(bay for bay in origin if bay not in actual)
        note = (f"已核实补电 {row['verified']} kWh" if row["plugged"]
                else "本班无已核实充电")
        resumed = max(shift_start, horizon.get(key, shift_start))
        slots = recovery_windows(row["fleet"], plugs, feeds, budget, resumed, reserve_minutes)
        if not slots:
            decisions.append(_decision(row, Decimal(0), MANUAL, (), origin,
                                       (note, "恢复后无可用充电窗口", "恢复单未签发")))
            continue
        if charged >= capacity:
            decisions.append(_decision(row, Decimal(0), MANUAL, (), origin,
                                       (note, "本班剩余车次额度已满", "恢复单未签发")))
            continue
        tentative, reasons, missing = _attempt(row, slots, set(preference), occupied,
                                               occupied_coach, budget, committed, selected_kw)
        if tentative is None:
            decisions.append(_decision(row, Decimal(0), MANUAL, (), origin,
                                       (note, f"截至离场仍缺 {missing} kWh",
                                        "恢复窗口对不上剩余缺口", "恢复单未签发")))
            continue
        used = tuple(sorted({cell.bay for cell in tentative}))
        reasons = set(reasons)
        kept = sorted(set(used) & set(actual))
        if kept:
            action = CONTINUE
            reasons.add(f"保留已插枪位 {'、'.join(kept)} 续充，少弃电")
            if len(used) > len(kept):
                reasons.add(f"另补 {'、'.join(bay for bay in used if bay not in kept)}")
        else:
            action = SWITCH
            if actual:
                reasons.add(f"已插枪位 {'、'.join(actual)} 恢复后不可用，改换 {'、'.join(used)}")
            elif origin:
                reasons.add(f"原计划枪位 {'、'.join(origin)} 恢复后不可用，改换 {'、'.join(used)}")
            else:
                reasons.add(f"恢复后改派 {'、'.join(used)}")
        for cell in tentative:
            occupied.add((cell.bay, cell.start))
            occupied_coach.add((cell.coach, cell.start))
            committed[(cell.circuit, cell.start)] += cell.kwh
        charged += 1
        cells.extend(tentative)
        decisions.append(_decision(row, sum((cell.kwh for cell in tentative), Decimal(0)),
                                   action, used, origin, (note,) + tuple(sorted(reasons))))

    released = sum((cell.kwh for cell in cells), Decimal(0))
    orders = tuple(Order(decision.duty, "安排充电" if decision.charging else MANUAL,
                         decision.needed_kwh, decision.assigned_kwh, decision.reasons)
                   for decision in decisions)
    plan = ShiftPlan(orders, tuple(cells), released)
    check = audit_plan(plan, departures, budget, reserve_minutes, config_digest)
    if check.ready:
        return RecoveryPlan(tuple(decisions), tuple(cells), released, True,
                            check.fingerprint, (), tuple(sorted(settled)))
    blocked = tuple(RecoveryDecision(d.duty, d.coach, d.departure, d.needed_kwh, d.verified_kwh,
                                     d.residual_kwh, Decimal(0), MANUAL, (), d.origin_bays,
                                     d.reasons + ("恢复单验算未通过，不签发",))
                    for d in decisions)
    return RecoveryPlan(blocked, (), Decimal(0), False, None, check.issues, tuple(sorted(settled)))

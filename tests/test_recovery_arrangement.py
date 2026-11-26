from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from depotload.depot_allocation.contracts import Allocation, Order, ShiftPlan
from depotload.dispatch_recheck.circuit_incidents import load_events, non_callable, withheld_events
from depotload.dispatch_recheck.energy_receipts import metered
from depotload.plug_windows.contracts import Interval, Plug, Supply
from depotload.recovery.contracts import CONTINUE, MANUAL, SWITCH
from depotload.recovery.planner import plan_recovery, residual_budget
from depotload.recovery.service import recovery_evidence, recover_shift
from depotload.recovery.verified_energy import verify_shift_energy

PLUGS = (Plug("P1", "F", 100, True), Plug("P2", "F", 100, True))
FEEDS = (Supply("F", Interval(0, 240), 100),)
FEED_KW = {("F", m): 100 for m in range(0, 240, 15)}


def receipt(**changes):
    row = {"duty": "A", "bay": "P1", "start": 30, "ending": 45,
           "before_kwh": "100.0", "after_kwh": "110.0", "verified": True}
    row.update(changes)
    return row


def fleet(duty, departure=120, coach=None, lift=False):
    return SimpleNamespace(duty=duty, coach=coach or f"C-{duty}", departure=departure,
                           lift_required=lift, observed=0, received=0)


def windows(reqs, plugs=PLUGS, feeds=FEEDS):
    from depotload.plug_windows.service import available_slots
    from depotload.plug_windows.contracts import Interval as Span
    return {req.duty: available_slots(Span(0, 240), plugs, feeds, req.lift_required)
            for req in reqs}


def signed(raw):
    return metered(raw)


def planner(rows, demand, receipts=(), **kw):
    rows = list(rows)
    raw = signed(receipts)
    ledger = verify_shift_energy(raw, [row.duty for row in rows], kw.pop("shift_start", 0))
    return plan_recovery(rows, demand, ledger, PLUGS, FEEDS, kw.pop("feed_kw", FEED_KW),
                         kw.pop("capacity", 5), kw.pop("reserve_minutes", 7),
                         kw.pop("affected", [row.duty for row in rows]), receipts=raw, **kw)


# --- 已核实电量：只计一次、未验签与非本班不计 ---------------------------------

def test_verified_energy_counts_each_receipt_once_and_ignores_untrusted():
    rows = [receipt(duty="A", start=0, ending=15, before_kwh="100", after_kwh="110"),
            receipt(duty="A", start=15, ending=30, before_kwh="110", after_kwh="125"),
            receipt(duty="A", start=30, ending=45, before_kwh="125", after_kwh="140"),
            receipt(duty="A", start=45, ending=60, before_kwh="140", after_kwh="150",
                    verified=False),
            receipt(duty="OUT", start=0, ending=15)]
    ledger = verify_shift_energy(metered(rows), ["A"], 0)
    assert ledger.duties["A"].kwh == Decimal("40")   # 100 -> 140
    assert ledger.unverified_kwh == Decimal("10")
    assert ledger.kwh_for("OUT") == 0
    reasons = {note.reason for note in ledger.excluded}
    assert reasons == {"未验签回执", "非本班回执"}


def test_verified_energy_sums_each_slot_once_without_double_charge():
    # 每格回执的 before_kwh 是本次补电起点，after 减 before 即该格补入电量；
    # 同一格重复上报只能入账一次，不能因为重排再累加。
    rows = [receipt(duty="A", start=0, ending=15, before_kwh="722.10", after_kwh="739.10"),
            receipt(duty="A", start=15, ending=30, before_kwh="739.00", after_kwh="748.00"),
            receipt(duty="A", start=15, ending=30, before_kwh="739.00", after_kwh="748.00")]
    ledger = verify_shift_energy(metered(rows), ["A"], 0)
    assert ledger.duties["A"].kwh == Decimal("26.00")   # 17.00 + 9.00，重复段只计一次
    assert ledger.duplicates == 1


def test_duplicate_receipt_is_idempotent_and_conflict_isolated():
    base = [receipt(), receipt()]
    assert verify_shift_energy(metered(base), ["A"], 0).duties["A"].kwh == Decimal("10")
    conflict = [receipt(), receipt(after_kwh="112.0")]
    ledger = verify_shift_energy(metered(conflict), ["A"], 0)
    assert truth(ledger) == truth(verify_shift_energy(metered(conflict[::-1]), ["A"], 0))
    assert "A" not in ledger.duties
    assert any(note.reason == "回执冲突" for note in ledger.excluded)


def truth(ledger):
    return {key: (value.kwh, value.bays, value.receipts) for key, value in ledger.duties.items()}, \
           sorted((n.duty, n.bay, n.start, n.reason) for n in ledger.excluded)


# --- 续充 / 换枪 / 转人工 -----------------------------------------------------

def test_verified_energy_settles_trip_without_second_charge():
    plan = planner([fleet("A")], {"A": 10}, receipts=[receipt(**{"after_kwh": "112.0"})])
    assert plan.ready and plan.settled == ("A",) and not plan.cells
    assert "A" not in {decision.duty for decision in plan.decisions}


def test_continue_keeps_plugged_bay_and_avoids_wasted_energy():
    plan = planner([fleet("A")], {"A": 20}, receipts=[receipt(**{"after_kwh": "110.0"})])
    decision = plan.decisions[0]
    assert decision.action == CONTINUE and decision.verified_kwh == Decimal("10")
    assert decision.residual_kwh == Decimal("10") and decision.bays == ("P1",)
    assert plan.ready and plan.released == Decimal("10")


def test_switch_when_plugged_bay_cannot_resume():
    # 原枪 P1 在恢复起点之前被本班已插枪占住到 240，只能改换另一把枪。
    busy = [receipt(duty="A", bay="P1", start=0, ending=15, after_kwh="105.0"),
            receipt(duty="B", bay="P1", start=15, ending=240,
                    before_kwh="105.0", after_kwh="105.0")]
    rows = [fleet("A"), fleet("B", departure=250)]
    plan = planner(rows, {"A": 40, "B": 0}, receipts=busy)
    decision = next(item for item in plan.decisions if item.duty == "A")
    assert decision.action == SWITCH and "P1" not in decision.bays
    assert plan.ready and decision.deficit == 0


def test_manual_when_window_cannot_cover_remaining_gap():
    plan = planner([fleet("A", departure=40)], {"A": 500})
    decision = plan.decisions[0]
    assert decision.action == MANUAL and decision.assigned_kwh == 0
    assert decision.bays == ()          # 未签发，不带枪位
    assert any("恢复窗口对不上" in reason for reason in decision.reasons)
    assert plan.ready and not plan.complete


def test_reserved_shift_quota_blocks_further_recovery():
    plan = planner([fleet("A"), fleet("B")], {"A": 10, "B": 10}, capacity=1, reserved_trips=1)
    assert {decision.action for decision in plan.decisions} == {MANUAL}
    assert not any(decision.charging for decision in plan.decisions)


# --- 恢复单守原馈线功率、整备与优先级 ----------------------------------------

def test_recovery_respects_original_feeder_power_with_metered_load():
    # 本班已发生 60 kWh 于 (F,30)，同格余量已耗尽；恢复排班不得超出原馈线限额。
    used = [receipt(duty="A", bay="P1", start=30, ending=45,
                    before_kwh="100.0", after_kwh="160.0")]
    assert residual_budget({("F", 30): 100}, {("F", 30): Decimal(60)})[("F", 30)] == pytest.approx(0.0)
    plan = planner([fleet("A", departure=60)], {"A": 65}, receipts=used)
    assert plan.decisions[0].action == MANUAL
    assert plan.released == 0


def test_earlier_departure_wins_contested_slot():
    # 两车只赶得上同一 15 分钟窗口，功率只够一辆；早车先占，晚车转人工。
    rows = [fleet("LATE", departure=30), fleet("EARLY", departure=30)]
    plan = planner(rows, {"EARLY": 10, "LATE": 10}, feed_kw={("F", 0): 60})
    by_duty = {decision.duty: decision for decision in plan.decisions}
    assert by_duty["EARLY"].charging
    assert by_duty["LATE"].action == MANUAL
    assert by_duty["LATE"].deficit == Decimal("10")


def test_reserve_minutes_cut_off_late_windows():
    plan = planner([fleet("A", departure=21)], {"A": 5}, reserve_minutes=7)
    assert plan.decisions[0].action == MANUAL
    assert "恢复后无可用充电窗口" in plan.decisions[0].reasons


def test_recovery_cells_always_respect_reserve_clock():
    plan = planner([fleet("A", departure=120)], {"A": 20}, reserve_minutes=7)
    assert plan.ready and plan.signature
    assert all(cell.stop + 7 <= 120 for cell in plan.cells)


def test_no_window_means_no_cell_and_no_signature_for_trip():
    plan = planner([fleet("A", departure=20)], {"A": 20})   # 留整备后不足一格
    assert plan.cells == () and plan.released == 0
    assert plan.decisions[0].action == MANUAL and plan.decisions[0].bays == ()


# --- 晚到故障记录不改已交班旧版 ----------------------------------------------

def test_late_breaker_notice_does_not_rewrite_prior_snapshot():
    events = [{"circuit": "K2", "began": 955, "ended": 985, "type": "计划停供",
               "reported": 910, "trace": "PP-延期"}]
    feeds = {("K2", 945): 113., ("K2", 960): 113.}
    prior, _ = non_callable(feeds, load_events(events, 900))
    assert prior == feeds
    later, rows = non_callable(feeds, load_events(events, 910))
    assert later == {("K2", 945): 0., ("K2", 960): 0.}
    assert [item["trace"] for item in withheld_events(events, 900)] == ["PP-延期"]


# --- 工作台交付 ---------------------------------------------------------------

def test_workbench_reports_verified_energy_and_recovery():
    from depotload.pipeline import run
    batch = run()
    rows = {row["duty"]: row for row in batch["rows"]}
    assert rows["北-321"]["recovery"] == SWITCH
    assert rows["北-321"]["verified"] == pytest.approx(26.89)
    assert rows["北-313"]["recovery"] == "免补电"
    assert rows["北-321"]["recovery_assigned"] == pytest.approx(14.2)
    evidence = batch["stages"][-1]["records"]
    ledgers = {item["duty"]: item for item in evidence if "receipts" in item}
    assert ledgers["北-312"]["verified_kwh"] == pytest.approx(85.8)   # 逐格实收，已剔除未验签
    summary = next(item for item in evidence if "recovery_key" in item)
    assert summary["ready"] and summary["settled_trips"] == 1
    assert any(item.get("excluded") == "未验签回执" for item in evidence)
    assert any(item.get("excluded") == "非本班回执" for item in evidence)
    assert any(item.get("trace") == "PP-延期" for item in evidence)  # 晚到记录单列


def test_early_vehicle_preempts_plugged_late_vehicle_for_scarce_window():
    # 只有一格恢复窗口时，只赶得上一班的早车先占；已插枪的晚车不让路，转人工。
    window = [{"duty": "LATE", "bay": "P1", "start": 0, "ending": 15,
               "before_kwh": "100", "after_kwh": "105", "verified": True}]
    rows = [fleet("LATE", departure=200), fleet("EARLY", departure=30)]
    ledger = verify_shift_energy(metered(window), ["LATE", "EARLY"], 0)
    plan = plan_recovery(rows, {"LATE": 60, "EARLY": 10}, ledger, PLUGS, FEEDS,
                         {("F", 0): 60}, 5, 7, {"LATE", "EARLY"},
                         receipts=metered(window), shift_start=0)
    by_duty = {decision.duty: decision for decision in plan.decisions}
    assert by_duty["EARLY"].charging
    assert by_duty["LATE"].action == MANUAL and by_duty["LATE"].deficit == Decimal("55")

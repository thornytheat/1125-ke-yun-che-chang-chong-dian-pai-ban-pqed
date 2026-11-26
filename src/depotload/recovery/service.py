from .planner import plan_recovery
from .verified_energy import verify_shift_energy


def recover_shift(fleets, demand, receipts, plugs, feeds, feed_kw, capacity, reserve_minutes,
                  affected, roster, planned_bays=None, holding=(), reserved_trips=0,
                  shift_start=0, selected_kw=150.0, config_digest=""):
    ledger = verify_shift_energy(receipts, roster, shift_start)
    plan = plan_recovery(fleets, demand, ledger, plugs, feeds, feed_kw, capacity,
                         reserve_minutes, affected, receipts=receipts,
                         planned_bays=planned_bays, holding=holding,
                         reserved_trips=reserved_trips, shift_start=shift_start,
                         selected_kw=selected_kw, config_digest=config_digest)
    return ledger, plan


def recovery_evidence(ledger, plan, planned_bays=None) -> list[dict]:
    planned_bays = {} if planned_bays is None else {
        str(key).strip().upper(): list(value) if isinstance(value, (list, tuple)) else [value]
        for key, value in planned_bays.items()}
    rows = []
    for duty in sorted(ledger.duties):
        entry = ledger.duties[duty]
        rows.append({"duty": duty, "verified_kwh": float(entry.kwh),
                     "bays": list(entry.bays), "receipts": entry.receipts,
                     "plugged_until": entry.last_ending})
    for note in ledger.excluded:
        rows.append({"duty": note.duty, "bay": note.bay, "start": note.start,
                     "excluded": note.reason})
    if ledger.duplicates:
        rows.append({"duplicates": ledger.duplicates})
    if ledger.unverified_kwh:
        rows.append({"unverified_kwh": float(ledger.unverified_kwh)})
    for decision in plan.decisions:
        rows.append({"duty": decision.duty, "action": decision.action,
                     "verified_kwh": float(decision.verified_kwh),
                     "residual_kwh": float(decision.residual_kwh),
                     "assigned_kwh": float(decision.assigned_kwh),
                     "deficit_kwh": float(decision.deficit),
                     "plugged_bays": list(ledger.duties[decision.duty].bays)
                                     if decision.duty in ledger.duties else [],
                     "planned_bays": planned_bays.get(decision.duty, []),
                     "bays": list(decision.bays),
                     "reasons": "；".join(decision.reasons)})
    for duty in plan.settled:
        entry = ledger.duties.get(duty)
        rows.append({"duty": duty, "action": "免补电",
                     "verified_kwh": float(entry.kwh) if entry else 0.0,
                     "reasons": "已核实电量覆盖剩余缺口，免补电交班"})
    summary = {"ready": plan.ready, "complete": plan.complete,
               "released_kwh": float(plan.released),
               "charging_trips": plan.charging_trips,
               "manual_trips": plan.manual_trips,
               "settled_trips": len(plan.settled)}
    if plan.signature:
        summary["recovery_key"] = plan.signature
    else:
        summary["blocked"] = [f"{item.name}:{'/'.join(item.key)}" for item in plan.issues]
    rows.append(summary)
    return rows

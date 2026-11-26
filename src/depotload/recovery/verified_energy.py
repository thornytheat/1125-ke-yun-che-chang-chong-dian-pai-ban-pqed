from dataclasses import dataclass
from decimal import Decimal

from ..dispatch_recheck.energy_receipts import ChargeTelemetry

CENT = Decimal(".01")


@dataclass(frozen=True, slots=True)
class VerifiedDuty:
    duty: str
    kwh: Decimal
    bays: tuple[str, ...]
    last_ending: int
    receipts: int


@dataclass(frozen=True, slots=True)
class ExcludedReceipt:
    duty: str
    bay: str
    start: int
    reason: str


@dataclass(frozen=True, slots=True)
class VerifiedLedger:
    duties: dict[str, VerifiedDuty]
    excluded: tuple[ExcludedReceipt, ...]
    duplicates: int
    unverified_kwh: Decimal
    plugged_until: dict[str, int]

    def kwh_for(self, duty: str) -> Decimal:
        entry = self.duties.get(_key(duty))
        return entry.kwh if entry else Decimal(0)

    def last_ending(self, duty: str) -> int | None:
        return self.plugged_until.get(_key(duty))

    @property
    def total_kwh(self) -> Decimal:
        return sum((entry.kwh for entry in self.duties.values()), Decimal(0))


def _key(value) -> str:
    return str(value).strip().upper()


def verify_shift_energy(receipts, roster, shift_start: int) -> VerifiedLedger:
    """把已签回执折算成本班已核实电量。

    * 只认本班车次（名册内）且回执开始不早于本班起点的记录，非本班回执不抵缺口；
    * 未验签回执不做电量核实，只单列待核量；它仍占枪位，但不抵缺口；
    * 同一条回执重复上报只计一次，同一车次/枪位/时格读数互相矛盾时整格隔离；
    * 每份回执的实收电量是 ``after_kwh`` 减 ``before_kwh``，对应其所在时格补入的
      电量；已核实电量按车次逐格相加。同一份回执只能入账一次——"只计一次"就是
      防重复上报和重排时再次累加；
    * 已核实电量只在本版抵扣一次缺口，后续重排不得把同一笔电量再补一遍。
    """
    if type(shift_start) is not int or shift_start < 0:
        raise ValueError("本班开始时点非法")
    duty_roster = {_key(duty) for duty in roster}
    excluded: list[ExcludedReceipt] = []
    duplicates = 0
    unverified = Decimal(0)
    seen: set[ChargeTelemetry] = set()
    plugged: dict[str, int] = {}
    groups: dict[tuple[str, str, int], set[ChargeTelemetry]] = {}
    for row in receipts:
        key = _key(row.duty)
        if key not in duty_roster or row.start < shift_start:
            excluded.append(ExcludedReceipt(row.duty, row.bay, row.start, "非本班回执"))
            continue
        plugged[key] = max(plugged.get(key, 0), row.ending)
        if row in seen:
            duplicates += 1
            continue
        seen.add(row)
        if not row.verified:
            unverified += row.delivered
            excluded.append(ExcludedReceipt(row.duty, row.bay, row.start, "未验签回执"))
            continue
        groups.setdefault((key, row.bay, row.start), set()).add(row)
    per_duty: dict[str, list[tuple[str, Decimal, int]]] = {}
    for (duty, bay, start), rows in sorted(groups.items()):
        if len(rows) > 1:
            excluded.append(ExcludedReceipt(duty, bay, start, "回执冲突"))
            continue
        row = next(iter(rows))
        per_duty.setdefault(duty, []).append(
            (bay, max(Decimal(0), row.delivered).quantize(CENT), row.ending))
    duties = {}
    for duty, entries in sorted(per_duty.items()):
        entries.sort()
        duties[duty] = VerifiedDuty(duty, sum((row[1] for row in entries), Decimal(0)),
                                    tuple(sorted({row[0] for row in entries})),
                                    max(row[2] for row in entries), len(entries))
    return VerifiedLedger(duties, tuple(excluded), duplicates, unverified.quantize(CENT),
                          dict(sorted(plugged.items())))

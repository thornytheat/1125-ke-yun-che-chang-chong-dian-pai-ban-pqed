from dataclasses import dataclass
from decimal import Decimal

from ..depot_allocation.contracts import Allocation
from ..dispatch_recheck.contracts import Issue

CONTINUE = "续充"
SWITCH = "换枪"
MANUAL = "转人工"
RECOVERY_ACTIONS = (CONTINUE, SWITCH, MANUAL)


@dataclass(frozen=True, slots=True)
class RecoveryDecision:
    """一辆受影响车次的恢复处置。"""

    duty: str
    coach: str
    departure: int
    needed_kwh: Decimal
    verified_kwh: Decimal
    residual_kwh: Decimal
    assigned_kwh: Decimal
    action: str
    bays: tuple[str, ...]
    origin_bays: tuple[str, ...]
    reasons: tuple[str, ...]

    @property
    def charging(self) -> bool:
        return self.assigned_kwh > 0

    @property
    def deficit(self) -> Decimal:
        return max(Decimal(0), self.needed_kwh - self.verified_kwh - self.assigned_kwh)


@dataclass(frozen=True, slots=True)
class RecoveryPlan:
    decisions: tuple[RecoveryDecision, ...]
    cells: tuple[Allocation, ...]
    released: Decimal
    ready: bool
    signature: str | None
    issues: tuple[Issue, ...]
    settled: tuple[str, ...] = ()

    @property
    def charging_trips(self) -> int:
        return sum(decision.charging for decision in self.decisions)

    @property
    def manual_trips(self) -> int:
        return sum(decision.action == MANUAL for decision in self.decisions)

    @property
    def complete(self) -> bool:
        return self.ready and not self.manual_trips

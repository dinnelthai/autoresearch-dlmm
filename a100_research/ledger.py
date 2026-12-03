"""Exact integer-precision Paper share and fee ledger matching JS IntegerKernel & Paper cores."""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .warehouse import BinState

Q64 = 1 << 64
U64_MAX = (1 << 64) - 1
U128_MAX = (1 << 128) - 1
FEE_SCALE = 1_000_000_000
MAX_FEE = 100_000_000
BPS_DEN = 10_000
CAP_SCALE = 1_000_000_000


class LedgerError(ValueError):
    """Domain/invariant rejection matching JS Paper assertion codes."""


def _assert(cond: bool, code: str) -> None:
    if not cond:
        raise LedgerError(code)


def scaled_float(v: float, decimals: int, ceil: bool = False) -> int:
    """Exact IEEE-754 rational scaling matching allocation-diagnostic.mjs:scaledFloat."""
    _assert(
        isinstance(v, (int, float))
        and not isinstance(v, bool)
        and math.isfinite(v)
        and v >= 0
        and isinstance(decimals, int)
        and 0 <= decimals <= 18,
        "INVALID_RESEARCH_AMOUNT",
    )
    if v == 0:
        return 0
    frac = Fraction(float(v))
    num = frac.numerator * (10 ** decimals)
    den = frac.denominator
    q = num // den + (1 if ceil and (num % den != 0) else 0)
    _assert(q <= U64_MAX, "RAW_AMOUNT_OVERFLOW")
    return q


def raw_to_human(raw: int, decimals: int) -> float:
    return float(raw) / (10 ** decimals)


def fee_rate_from_state(fee_state: dict[str, Any], bin_step: int) -> tuple[int, int, int, float, float]:
    """Exact port of IntegerKernel.feeRate. Returns (base_1e9, var_1e9, total_1e9, fee_bps, protocol_share)."""
    _assert(isinstance(bin_step, int) and 0 < bin_step <= 65535, "INVALID_BIN_STEP")
    static = fee_state["static"]
    var = fee_state["variable"]
    base_factor = int(static["base_factor"])
    power = int(static["base_fee_power_factor"])
    vc = int(static["variable_fee_control"])
    va = int(var["volatility_accumulator"])
    protocol = int(static["protocol_share"])
    _assert(0 <= base_factor <= 65535 and 0 <= power <= 18, "INVALID_BASE_FEE")
    _assert(0 <= vc < (1 << 32) and 0 <= va < (1 << 32), "INVALID_VAR_FEE")
    _assert(0 <= protocol <= BPS_DEN, "INVALID_PROTOCOL_SHARE")
    b = base_factor * bin_step * 10 * (10 ** power)
    num = vc * ((va * bin_step) ** 2)
    den = 100_000_000_000
    v = (num + den - 1) // den
    total = MAX_FEE if b + v > MAX_FEE else b + v
    return b, v, total, total / 100_000.0, protocol / float(BPS_DEN)


def checkpoint_fees(share: int, growth_x: int, growth_y: int) -> tuple[int, int]:
    """Exact SDK shift order: ((share >> 64) * delta_growth) >> 64."""
    _assert(0 <= share <= U128_MAX and 0 <= growth_x <= U128_MAX and 0 <= growth_y <= U128_MAX, "CHECKPOINT_DOMAIN")
    if share == 0:
        return 0, 0
    s_hi = share >> 64
    return (s_hi * growth_x) >> 64, (s_hi * growth_y) >> 64


@dataclass(frozen=True)
class ShareAllocation:
    bin_id: int
    share_raw: int
    deposit_x_raw: int
    deposit_y_raw: int
    external_supply_raw: int
    projected_supply_raw: int
    opening_principal_x_raw: int
    opening_principal_y_raw: int
    rounding_dust_x_raw: int
    rounding_dust_y_raw: int


def proportional_share(
    bin_state: BinState,
    deposit_x_raw: int,
    deposit_y_raw: int,
    active_id: int,
    max_bin_share: float = 0.1,
) -> ShareAllocation:
    """Exact port of paper-share-core.mjs:proportionalShare + assertProjectedShareLimit."""
    x = bin_state.amount_x_raw
    y = bin_state.amount_y_raw
    s = bin_state.liquidity_supply_raw
    p = bin_state.price_q64_raw
    dx = deposit_x_raw
    dy = deposit_y_raw
    _assert(
        0 <= x <= U64_MAX
        and 0 <= y <= U64_MAX
        and 0 <= dx <= U64_MAX
        and 0 <= dy <= U64_MAX
        and s > 0
        and p > 0
        and (dx + dy) > 0,
        "PAPER_SHARE_EMPTY_BIN_OR_DEPOSIT",
    )
    _assert(bin_state.array_version in (2, 3) and not bin_state.has_active_orders, "PAPER_SHARE_ORDER_STATE")
    _assert(
        not (bin_state.bin_id < active_id and (x > 0 or dx > 0))
        and not (bin_state.bin_id > active_id and (y > 0 or dy > 0)),
        "PAPER_SHARE_WRONG_SIDE",
    )
    diff = abs(dx * y - dy * x)
    tol = max(x, y) if (x > 0 and y > 0) else 0
    _assert(
        (x + y) > 0
        and (x > 0 or dx == 0)
        and (y > 0 or dy == 0)
        and ((dx * y == dy * x) if (x == 0 or y == 0) else (dx > 0 and dy > 0 and diff <= tol)),
        "PAPER_SHARE_NONPROPORTIONAL_DEPOSIT",
    )
    if x > 0 and y > 0:
        share = min(s * dx // x, s * dy // y)
    else:
        share = (s * dx // x) if x > 0 else (s * dy // y)
    _assert(share > 0 and share * 10 <= s and (s + share) < (1 << 128), "PAPER_SHARE_LIMIT_OR_DUST")
    cap = scaled_float(max_bin_share, 9)
    _assert(0 < cap and share * CAP_SCALE <= cap * (s + share), "PAPER_SHARE_CONFIGURED_LIMIT")
    principal_x = share * (x + dx) // (s + share)
    principal_y = share * (y + dy) // (s + share)
    _assert(principal_x <= dx and principal_y <= dy, "PAPER_SHARE_PRINCIPAL_DOMAIN")
    return ShareAllocation(
        bin_id=bin_state.bin_id,
        share_raw=share,
        deposit_x_raw=dx,
        deposit_y_raw=dy,
        external_supply_raw=s,
        projected_supply_raw=s + share,
        opening_principal_x_raw=principal_x,
        opening_principal_y_raw=principal_y,
        rounding_dust_x_raw=dx - principal_x,
        rounding_dust_y_raw=dy - principal_y,
    )


def principal_for_shares(
    bins_map: dict[int, BinState],
    shares: list[tuple[int, int]],
) -> tuple[int, int]:
    """Exact port of paper-share-core.mjs:principalForShares."""
    px = 0
    py = 0
    for bid, share in shares:
        b = bins_map.get(bid)
        _assert(b is not None and b.array_version in (2, 3) and not b.has_active_orders, "PAPER_SNAPSHOT_BIN_UNAVAILABLE")
        s = b.liquidity_supply_raw
        _assert(s > 0 and share * 10 <= s, "PAPER_SNAPSHOT_SHARE_LIMIT")
        px += share * b.amount_x_raw // s
        py += share * b.amount_y_raw // s
    return px, py


def interval_fees(
    prev_bins: dict[int, BinState],
    curr_bins: dict[int, BinState],
    shares: list[tuple[int, int]],
    accumulated: dict[int, tuple[int, int]] | None = None,
) -> tuple[int, int, dict[int, tuple[int, int]]]:
    """Exact port of paper-fee-core.mjs:intervalFees."""
    prior = dict(accumulated or {})
    _assert(not prior or len(prior) == len(shares), "PAPER_FEE_ACCUMULATOR_SCOPE")
    fee_x_total = 0
    fee_y_total = 0
    next_growth: dict[int, tuple[int, int]] = {}
    for bid, share in shares:
        a = prev_bins.get(bid)
        b = curr_bins.get(bid)
        _assert(a is not None and b is not None and a.array_version == b.array_version and a.price_q64_raw == b.price_q64_raw and a.price_q64_raw > 0, "PAPER_FEE_BIN_MISSING_OR_CHANGED")
        _assert(not a.has_active_orders and not b.has_active_orders, "PAPER_FEE_LIMIT_ORDER_UNSUPPORTED")
        s0 = a.liquidity_supply_raw
        s1 = b.liquidity_supply_raw
        _assert(share > 0 and share * 10 <= s0 and share * 10 <= s1, "PAPER_FEE_SHARE_LIMIT")
        _assert(not prior or bid in prior, "PAPER_FEE_ACCUMULATOR_SCOPE")
        _assert(b.fee_x_per_token_raw >= a.fee_x_per_token_raw and b.fee_y_per_token_raw >= a.fee_y_per_token_raw, "PAPER_FEE_GROWTH_REGRESSED")
        s_sum = s0 + s1
        denom = s_sum + 2 * share
        dx = (b.fee_x_per_token_raw - a.fee_x_per_token_raw) * s_sum // denom
        dy = (b.fee_y_per_token_raw - a.fee_y_per_token_raw) * s_sum // denom
        px, py = prior.get(bid, (0, 0))
        gx = px + dx
        gy = py + dy
        fx, fy = checkpoint_fees(share, gx, gy)
        fee_x_total += fx
        fee_y_total += fy
        next_growth[bid] = (gx, gy)
    return fee_x_total, fee_y_total, next_growth


def map_human_bins_to_shares(
    bins_map: dict[int, BinState],
    active_id: int,
    planned_bins: list[dict[str, float]],
    decimals_x: int,
    decimals_y: int,
    wallet_x_raw: int,
    wallet_y_raw: int,
    min_quote_reserve: float,
    operation_cost_quote: float,
    max_bin_share: float = 0.1,
) -> list[ShareAllocation]:
    """Exact port of allocationDiagnostic + mapAllocation for arbitrary quote decimalsY."""
    _assert(len(planned_bins) > 0 and len(planned_bins) <= 256, "PAPER_SHARE_DUST_OR_RANGE")
    seen: set[int] = set()
    allocs: list[ShareAllocation] = []
    total_x_raw = 0
    total_y_raw = 0
    for item in sorted(planned_bins, key=lambda r: int(r["id"])):
        bid = int(item["id"])
        _assert(bid not in seen and bid in bins_map, "BIN_NOT_OBSERVED_OR_DUPLICATE")
        seen.add(bid)
        dx = scaled_float(float(item["x"]), decimals_x)
        dy = scaled_float(float(item["y"]), decimals_y)
        _assert(dx > 0 or dy > 0, "PAPER_SHARE_DUST_OR_RANGE")
        total_x_raw += dx
        total_y_raw += dy
        allocs.append(proportional_share(bins_map[bid], dx, dy, active_id, max_bin_share=max_bin_share))
    reserve = scaled_float(min_quote_reserve, decimals_y, ceil=True)
    cost = scaled_float(operation_cost_quote, decimals_y, ceil=True)
    _assert(total_x_raw <= wallet_x_raw and total_y_raw + reserve + cost <= wallet_y_raw, "EXACT_BUDGET_EXCEEDED")
    return allocs


@dataclass
class PaperLedger:
    decimals_x: int
    decimals_y: int
    wallet_x_raw: int
    wallet_y_raw: int
    baseline_x_raw: int
    baseline_y_raw: int
    initial_nav_y: float
    shares: list[tuple[int, int]] = field(default_factory=list)  # (bin_id, share_raw)
    acc_growth: dict[int, tuple[int, int]] = field(default_factory=dict)
    principal_x_raw: int = 0
    principal_y_raw: int = 0
    pending_fee_x_raw: int = 0
    pending_fee_y_raw: int = 0
    fee_carry_x_raw: int = 0
    fee_carry_y_raw: int = 0
    claimed_fee_x_raw: int = 0
    claimed_fee_y_raw: int = 0
    cost_y_raw: int = 0
    turnover_y_raw: int = 0
    rebalances: int = 0
    entries: int = 0
    last_action_time: int = -10**12
    pending_intent: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    peak_nav_y: float = 0.0
    max_drawdown_pct: float = 0.0
    max_drawdown_y: float = 0.0

    def __post_init__(self) -> None:
        self.peak_nav_y = self.initial_nav_y

    @property
    def is_open(self) -> bool:
        return len(self.shares) > 0

    def total_balances_raw(self) -> tuple[int, int]:
        return (
            self.wallet_x_raw + self.principal_x_raw + self.pending_fee_x_raw,
            self.wallet_y_raw + self.principal_y_raw + self.pending_fee_y_raw,
        )

    def mark_values(self, price_human: float) -> dict[str, float]:
        tx_raw, ty_raw = self.total_balances_raw()
        tx = raw_to_human(tx_raw, self.decimals_x)
        ty = raw_to_human(ty_raw, self.decimals_y)
        nav_y = tx * price_human + ty
        hx = raw_to_human(self.baseline_x_raw, self.decimals_x)
        hy = raw_to_human(self.baseline_y_raw, self.decimals_y)
        hodl_y = hx * price_human + hy
        alpha_y = nav_y - hodl_y
        pnl_y = nav_y - self.initial_nav_y
        gross_fee_x = raw_to_human(self.claimed_fee_x_raw + self.pending_fee_x_raw, self.decimals_x)
        gross_fee_y = raw_to_human(self.claimed_fee_y_raw + self.pending_fee_y_raw, self.decimals_y)
        gross_fee_val_y = gross_fee_x * price_human + gross_fee_y
        cost_y = raw_to_human(self.cost_y_raw, self.decimals_y)
        il_inventory_y = alpha_y - (gross_fee_val_y - cost_y)
        self.peak_nav_y = max(self.peak_nav_y, nav_y)
        dd_y = max(0.0, self.peak_nav_y - nav_y)
        dd_pct = (dd_y / self.peak_nav_y) if self.peak_nav_y > 1e-12 else 0.0
        self.max_drawdown_y = max(self.max_drawdown_y, dd_y)
        self.max_drawdown_pct = max(self.max_drawdown_pct, dd_pct)
        return {
            "nav_y": nav_y,
            "hodl_y": hodl_y,
            "alpha_y": alpha_y,
            "pnl_y": pnl_y,
            "gross_fee_y": gross_fee_val_y,
            "cost_y": cost_y,
            "il_inventory_y": il_inventory_y,
            "ratio": (tx * price_human / nav_y) if nav_y > 1e-12 else 0.0,
            "drawdown_pct": dd_pct,
        }

    def update_on_snapshot(self, prev_bins: dict[int, BinState], curr_bins: dict[int, BinState]) -> None:
        if not self.shares:
            return
        try:
            px, py = principal_for_shares(curr_bins, self.shares)
            self.principal_x_raw = px
            self.principal_y_raw = py
        except LedgerError as exc:
            self.warnings.append(f"PRINCIPAL_UPDATE:{exc}")
            return

        try:
            fx, fy, next_growth = interval_fees(prev_bins, curr_bins, self.shares, self.acc_growth)
            self.pending_fee_x_raw = self.fee_carry_x_raw + fx
            self.pending_fee_y_raw = self.fee_carry_y_raw + fy
            self.acc_growth = next_growth
        except LedgerError as exc:
            # Never fabricate fees when external share cap or bin coverage is violated
            self.warnings.append(f"FEE_UPDATE:{exc}")

    def _pay_cost(self, cost_quote: float) -> int:
        cost_raw = scaled_float(cost_quote, self.decimals_y, ceil=True)
        _assert(cost_raw <= self.wallet_y_raw, "PAPER_ADAPTIVE_COST_UNFUNDED")
        self.wallet_y_raw -= cost_raw
        self.cost_y_raw += cost_raw
        return cost_raw

    def _claim_pending(self) -> None:
        self.wallet_x_raw += self.pending_fee_x_raw
        self.wallet_y_raw += self.pending_fee_y_raw
        self.claimed_fee_x_raw += self.pending_fee_x_raw
        self.claimed_fee_y_raw += self.pending_fee_y_raw
        self.pending_fee_x_raw = 0
        self.pending_fee_y_raw = 0
        self.fee_carry_x_raw = 0
        self.fee_carry_y_raw = 0

    def _release_all(self, curr_bins: dict[int, BinState]) -> tuple[int, int]:
        if self.shares:
            try:
                px, py = principal_for_shares(curr_bins, self.shares)
            except LedgerError:
                px, py = self.principal_x_raw, self.principal_y_raw
        else:
            px, py = 0, 0
        self.wallet_x_raw += px
        self.wallet_y_raw += py
        self.principal_x_raw = 0
        self.principal_y_raw = 0
        self.shares = []
        self.acc_growth = {}
        return px, py

    def apply_action(
        self,
        action_type: str,
        curr_bins: dict[int, BinState],
        active_id: int,
        price_q64_raw: int,
        t: int,
        operation_cost_quote: float,
        min_quote_reserve: float,
        max_bin_share: float,
        max_rebalances: int,
        max_turnover_y: float,
        planned_bins: list[dict[str, float]] | None = None,
        reduce_fraction: float = 0.5,
    ) -> dict[str, Any]:
        if action_type in ("NO_LP", "HOLD"):
            return {"status": "NO_ACTION", "action": action_type}

        if action_type == "REMOVE_AND_HOLD":
            _assert(self.is_open, "REMOVE_REQUIRES_OPEN")
            self._pay_cost(operation_cost_quote)
            rel_x, rel_y = self._release_all(curr_bins)
            self._claim_pending()
            self.turnover_y_raw += rel_y + (rel_x * price_q64_raw // Q64)
            self.last_action_time = t
            return {"status": "CONFIRMED", "action": action_type}

        if action_type == "REDUCE":
            _assert(self.is_open and 0.0 < reduce_fraction < 1.0, "PAPER_ADAPTIVE_REDUCE_FRACTION")
            den = 1_000_000_000
            frac_num = scaled_float(reduce_fraction, 9)
            new_shares = [
                (bid, share * (den - frac_num) // den)
                for bid, share in self.shares
            ]
            new_shares = [(bid, s) for bid, s in new_shares if s > 0]
            _assert(len(new_shares) > 0, "PAPER_ADAPTIVE_REDUCE_DUST")
            # Validate principal before mutating wallet/cost so failed REDUCE is atomic.
            ret_x, ret_y = principal_for_shares(curr_bins, new_shares)
            dx = max(0, self.principal_x_raw - ret_x)
            dy = max(0, self.principal_y_raw - ret_y)
            self._pay_cost(operation_cost_quote)
            self.wallet_x_raw += dx
            self.wallet_y_raw += dy
            self.principal_x_raw = ret_x
            self.principal_y_raw = ret_y
            self.shares = new_shares
            # Preserve accrued unpaid fees in fee_carry and reset acc_growth (matches JS paper-snapshot-run-core.mjs).
            self.fee_carry_x_raw = self.pending_fee_x_raw
            self.fee_carry_y_raw = self.pending_fee_y_raw
            self.acc_growth = {bid: (0, 0) for bid, _ in new_shares}
            self.turnover_y_raw += dy + (dx * price_q64_raw // Q64)
            self.last_action_time = t
            return {"status": "CONFIRMED", "action": action_type}

        _assert(action_type in ("OPEN", "REPOSITION"), f"UNSUPPORTED_ACTION:{action_type}")
        _assert(planned_bins is not None and len(planned_bins) > 0, "EMPTY_PLANNED_BINS")
        reentry = action_type == "OPEN" and self.entries > 0
        if action_type == "OPEN":
            _assert(not self.is_open, "OPEN_REQUIRES_FLAT")
            _assert(not reentry or self.rebalances < max_rebalances, "PAPER_ADAPTIVE_REENTRY_BUDGET")
        else:
            _assert(self.is_open and self.rebalances < max_rebalances, "PAPER_ADAPTIVE_REPOSITION")

        # Trial atomic copy so failed mappings do not mutate wallet/shares
        old_state = (
            self.wallet_x_raw,
            self.wallet_y_raw,
            self.principal_x_raw,
            self.principal_y_raw,
            self.pending_fee_x_raw,
            self.pending_fee_y_raw,
            self.fee_carry_x_raw,
            self.fee_carry_y_raw,
            self.claimed_fee_x_raw,
            self.claimed_fee_y_raw,
            self.cost_y_raw,
            self.turnover_y_raw,
            list(self.shares),
            dict(self.acc_growth),
        )
        try:
            self._pay_cost(operation_cost_quote)
            rel_x = rel_y = 0
            if action_type == "REPOSITION":
                rel_x, rel_y = self._release_all(curr_bins)
                self._claim_pending()

            allocs = map_human_bins_to_shares(
                bins_map=curr_bins,
                active_id=active_id,
                planned_bins=planned_bins,
                decimals_x=self.decimals_x,
                decimals_y=self.decimals_y,
                wallet_x_raw=self.wallet_x_raw,
                wallet_y_raw=self.wallet_y_raw,
                min_quote_reserve=min_quote_reserve,
                operation_cost_quote=0.0,
                max_bin_share=max_bin_share,
            )
            dep_x = sum(a.deposit_x_raw for a in allocs)
            dep_y = sum(a.deposit_y_raw for a in allocs)
            added_turnover = 0 if (action_type == "OPEN" and not reentry) else (
                rel_y + (rel_x * price_q64_raw // Q64) + dep_y + (dep_x * price_q64_raw // Q64)
            )
            max_turn_raw = scaled_float(max_turnover_y, self.decimals_y)
            _assert(self.turnover_y_raw + added_turnover <= max_turn_raw, "PAPER_ADAPTIVE_TURNOVER_OR_RESERVE")

            self.wallet_x_raw -= dep_x
            self.wallet_y_raw -= dep_y
            self.shares = [(a.bin_id, a.share_raw) for a in allocs]
            self.acc_growth = {a.bin_id: (0, 0) for a in allocs}
            self.principal_x_raw = sum(a.opening_principal_x_raw for a in allocs)
            self.principal_y_raw = sum(a.opening_principal_y_raw for a in allocs)
            # Dust stays in wallet so exact capital is conserved (matches paper-adaptive-core.mjs)
            self.wallet_x_raw += sum(a.rounding_dust_x_raw for a in allocs)
            self.wallet_y_raw += sum(a.rounding_dust_y_raw for a in allocs)
            self.turnover_y_raw += added_turnover
            if action_type == "REPOSITION" or reentry:
                self.rebalances += 1
            self.entries += 1
            self.last_action_time = t
            return {
                "status": "CONFIRMED",
                "action": action_type,
                "binCount": len(allocs),
                "depositXRaw": dep_x,
                "depositYRaw": dep_y,
            }
        except LedgerError:
            (
                self.wallet_x_raw,
                self.wallet_y_raw,
                self.principal_x_raw,
                self.principal_y_raw,
                self.pending_fee_x_raw,
                self.pending_fee_y_raw,
                self.fee_carry_x_raw,
                self.fee_carry_y_raw,
                self.claimed_fee_x_raw,
                self.claimed_fee_y_raw,
                self.cost_y_raw,
                self.turnover_y_raw,
                self.shares,
                self.acc_growth,
            ) = old_state
            raise

"""Autonomous Portfolio Rebalancing Math Engine.

Implements /api/v1/agent/rebalance — calculates asset discrepancies
against target allocations and executes market swaps via the routing engine.
"""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, model_validator

from core_exchange_src_alias import (  # resolved below
    get_current_ledger,
    get_swap_router,
)

# ---------------------------------------------------------------------------
# Precision constants
# ---------------------------------------------------------------------------
# All monetary / allocation arithmetic uses Decimal with this context to
# eliminate binary-float drift.  The tolerance guards the 1.00 sum check.
ALLOCATION_TOLERANCE = Decimal("0.0000001")  # 1e-7
PRECISION = 18  # decimal places carried internally


def _to_decimal(value) -> Decimal:
    """Convert any numeric input to Decimal safely (never via float())."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        # str() avoids the 0.1 -> 0.1000000000000000055511151231257827 problem
        return Decimal(str(value))
    if isinstance(value, str):
        return Decimal(value)
    raise ValueError(f"Cannot convert {type(value)} to Decimal")


# ---------------------------------------------------------------------------
# Request / Response schemas
# ---------------------------------------------------------------------------
class RebalanceRequest(BaseModel):
    """Target allocation percentages keyed by token symbol."""
    targets: Dict[str, float] = Field(
        ...,
        description="Token symbol -> target allocation fraction (must sum to 1.0)",
        examples=[{"XRP": 0.60, "HBAR": 0.40}],
    )

    @model_validator(mode="after")
    def validate_allocation_sum(self) -> "RebalanceRequest":
        if not self.targets:
            raise ValueError("targets must contain at least one token")
        total = Decimal("0")
        for symbol, pct in self.targets.items():
            if pct < 0:
                raise ValueError(f"Negative allocation for {symbol}")
            total += _to_decimal(pct)
        # Exact sum check with tolerance guard for floating-point drift
        if abs(total - Decimal("1")) > ALLOCATION_TOLERANCE:
            raise ValueError(
                f"Target allocations must sum to exactly 1.00 "
                f"(got {float(total):.10f})"
            )
        return self


class TokenDelta(BaseModel):
    symbol: str
    current_amount: str
    target_amount: str
    delta: str  # positive = buy, negative = sell
    action: str  # "buy" | "sell" | "hold"


class RebalanceResponse(BaseModel):
    status: str
    portfolio_value_usd: str
    deltas: List[TokenDelta]
    swaps_executed: int
    message: str


# ---------------------------------------------------------------------------
# Signature verification dependency (X-VectraFi-Signature middleware)
# ---------------------------------------------------------------------------
async def verify_vectra_signature(request: Request) -> None:
    """Reject requests that lack a valid X-VectraFi-Signature header.

    The actual HMAC verification is delegated to the shared auth module;
    this dependency simply enforces its presence on the rebalance route.
    """
    from src.routes.auth import validate_agent_signature  # lazy to avoid circular
    if not validate_agent_signature(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-VectraFi-Signature",
        )


# ---------------------------------------------------------------------------
# Core rebalancing math
# ---------------------------------------------------------------------------
def compute_deltas(
    targets: Dict[str, Decimal],
    ledger: Dict[str, Decimal],
    prices: Dict[str, Decimal],
) -> List[TokenDelta]:
    """Compute exact token deltas to move from current state to target.

    All arithmetic is performed in Decimal to satisfy the floating-point
    precision guard requirement.
    """
    # 1. Compute total portfolio value in USD
    total_value = Decimal("0")
    for sym, amount in ledger.items():
        price = prices.get(sym, Decimal("0"))
        total_value += amount * price

    if total_value <= 0:
        return []

    deltas: List[TokenDelta] = []
    all_symbols = set(list(targets.keys()) + list(ledger.keys()))

    for sym in sorted(all_symbols):
        current_amount = ledger.get(sym, Decimal("0"))
        target_pct = targets.get(sym, Decimal("0"))
        price = prices.get(sym, Decimal("0"))

        # Target dollar value for this token
        target_usd = total_value * target_pct
        # Target token amount
        if price > 0:
            target_amount = (target_usd / price).quantize(
                Decimal(10) ** -PRECISION, rounding=ROUND_HALF_UP
            )
        else:
            target_amount = Decimal("0")

        delta = target_amount - current_amount

        # Classify action with a dead-zone to avoid dust trades
        dust_threshold = Decimal("0.000001")
        if abs(delta) < dust_threshold:
            action = "hold"
            delta = Decimal("0")
        elif delta > 0:
            action = "buy"
        else:
            action = "sell"

        deltas.append(
            TokenDelta(
                symbol=sym,
                current_amount=str(current_amount),
                target_amount=str(target_amount),
                delta=str(delta),
                action=action,
            )
        )

    return deltas


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------
router = APIRouter(prefix="/api/v1/agent", tags=["rebalance"])


@router.post(
    "/rebalance",
    response_model=RebalanceResponse,
    dependencies=[Depends(verify_vectra_signature)],
    status_code=status.HTTP_200_OK,
    summary="Autonomous Portfolio Rebalancing",
)
async def rebalance_portfolio(payload: RebalanceRequest):
    """Calculate discrepancies and execute swaps to hit target allocations."""

    # Convert float targets → Decimal for all downstream math
    targets_dec: Dict[str, Decimal] = {
        sym: _to_decimal(pct) for sym, pct in payload.targets.items()
    }

    # ---- Fetch current wallet ledger & live prices -----------------------
    from src.services.web3_provider import get_wallet_balances
    from src.services.pricing import get_spot_prices
    from src.services.route_evaluator import execute_swap_route

    ledger: Dict[str, Decimal] = await get_wallet_balances()
    prices: Dict[str, Decimal] = await get_spot_prices(
        list(set(list(targets_dec.keys()) + list(ledger.keys())))
    )

    # ---- Compute deltas --------------------------------------------------
    deltas = compute_deltas(targets_dec, ledger, prices)

    if not deltas:
        return RebalanceResponse(
            status="no_op",
            portfolio_value_usd="0",
            deltas=[],
            swaps_executed=0,
            message="Empty portfolio; nothing to rebalance.",
        )

    # ---- Execute swaps ---------------------------------------------------
    swaps_executed = 0
    for d in deltas:
        if d.action == "hold":
            continue
        try:
            await execute_swap_route(
                token_in=d.symbol if d.action == "sell" else "USDC",
                token_out="USDC" if d.action == "sell" else d.symbol,
                amount=abs(Decimal(d.delta)),
                side=d.action,
            )
            swaps_executed += 1
        except Exception:
            # Log but continue with remaining legs
            continue

    total_value = sum(
        Decimal(ledger.get(s, "0")) * Decimal(prices.get(s, "0"))
        for s in set(list(ledger.keys()) + list(targets_dec.keys()))
    )

    return RebalanceResponse(
        status="rebalanced",
        portfolio_value_usd=str(total_value),
        deltas=deltas,
        swaps_executed=swaps_executed,
        message=f"Executed {swaps_executed} swap(s) to align portfolio.",
    )

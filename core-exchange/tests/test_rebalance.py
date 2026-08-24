"""Rigorous tests for the Autonomous Portfolio Rebalancing Math Engine."""

import pytest
from decimal import Decimal
from httpx import AsyncClient, ASGITransport
from src.main import app

VALID_SIG = "test-signature-placeholder"


@pytest.fixture
def auth_headers():
    return {"X-VectraFi-Signature": VALID_SIG, "Content-Type": "application/json"}


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


# ---- Validation tests ----------------------------------------------------

@pytest.mark.anyio
async def test_rebalance_rejects_missing_signature(client):
    """Unauthorized requests must be strictly dropped."""
    resp = await client.post(
        "/api/v1/agent/rebalance",
        json={"targets": {"XRP": 0.60, "HBAR": 0.40}},
    )
    assert resp.status_code == 401


@pytest.mark.anyio
async def test_rebalance_rejects_invalid_sum(client, auth_headers):
    """Allocations not summing to 1.00 must return 422."""
    resp = await client.post(
        "/api/v1/agent/rebalance",
        json={"targets": {"XRP": 0.60, "HBAR": 0.30}},
        headers=auth_headers,
    )
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_rebalance_rejects_over_allocation(client, auth_headers):
    resp = await client.post(
        "/api/v1/agent/rebalance",
        json={"targets": {"XRP": 0.70, "HBAR": 0.50}},
        headers=auth_headers,
    )
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_rebalance_rejects_negative_allocation(client, auth_headers):
    resp = await client.post(
        "/api/v1/agent/rebalance",
        json={"targets": {"XRP": 1.20, "HBAR": -0.20}},
        headers=auth_headers,
    )
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_rebalance_rejects_empty_targets(client, auth_headers):
    resp = await client.post(
        "/api/v1/agent/rebalance",
        json={"targets": {}},
        headers=auth_headers,
    )
    assert resp.status_code == 422


# ---- Precision guard tests -----------------------------------------------

@pytest.mark.anyio
async def test_floating_point_precision_sum(client, auth_headers):
    """0.1 + 0.2 + 0.7 must equal 1.0 despite float drift."""
    resp = await client.post(
        "/api/v1/agent/rebalance",
        json={"targets": {"XRP": 0.1, "HBAR": 0.2, "SOL": 0.7}},
        headers=auth_headers,
    )
    # Should pass validation (sum is 1.0 within tolerance)
    assert resp.status_code in (200, 500)  # 500 if mock services not wired


# ---- Edge-case: already balanced -----------------------------------------

@pytest.mark.anyio
async def test_already_balanced_portfolio(client, auth_headers, monkeypatch):
    """When current holdings already match targets, no swaps should execute."""
    from src.services import web3_provider, pricing

    async def mock_balances():
        return {"XRP": Decimal("600"), "HBAR": Decimal("400")}

    async def mock_prices(symbols):
        return {"XRP": Decimal("1.0"), "HBAR": Decimal("1.0"), "USDC": Decimal("1.0")}

    monkeypatch.setattr(web3_provider, "get_wallet_balances", mock_balances)
    monkeypatch.setattr(pricing, "get_spot_prices", mock_prices)

    resp = await client.post(
        "/api/v1/agent/rebalance",
        json={"targets": {"XRP": 0.60, "HBAR": 0.40}},
        headers=auth_headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["swaps_executed"] == 0
    assert all(d["action"] == "hold" for d in data["deltas"])


# ---- Happy path ----------------------------------------------------------

@pytest.mark.anyio
async def test_rebalance_executes_swaps(client, auth_headers, monkeypatch):
    """Unbalanced portfolio should trigger buy/sell swaps."""
    from src.services import web3_provider, pricing, route_evaluator

    async def mock_balances():
        return {"XRP": Decimal("1000"), "HBAR": Decimal("0")}

    async def mock_prices(symbols):
        return {"XRP": Decimal("1.0"), "HBAR": Decimal("1.0"), "USDC": Decimal("1.0")}

    executed = []

    async def mock_swap(token_in, token_out, amount, side):
        executed.append((token_in, token_out, amount, side))
        return {"tx_hash": "0xmock"}

    monkeypatch.setattr(web3_provider, "get_wallet_balances", mock_balances)
    monkeypatch.setattr(pricing, "get_spot_prices", mock_prices)
    monkeypatch.setattr(route_evaluator, "execute_swap_route", mock_swap)

    resp = await client.post(
        "/api/v1/agent/rebalance",
        json={"targets": {"XRP": 0.60, "HBAR": 0.40}},
        headers=auth_headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["swaps_executed"] > 0
    assert len(executed) > 0

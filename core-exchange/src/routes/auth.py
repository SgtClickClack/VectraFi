import hmac
import hashlib
from fastapi import Request
from src.config import settings

def validate_agent_signature(request: Request) -> bool:
    """Verify the X-VectraFi-Signature HMAC header.

    The signature is HMAC-SHA256 over the raw request body using the
    shared AGENT_SECRET from configuration.
    """
    sig_header = request.headers.get("X-VectraFi-Signature")
    if not sig_header:
        return False

    secret = getattr(settings, "AGENT_SECRET", None)
    if not secret:
        return False

    import asyncio
    # body is already cached by Starlette at this point
    body = asyncio.get_event_loop().run_until_complete(request.body())
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig_header, expected)
import json
import logging
import time
from dataclasses import dataclass
from typing import TypeVar

from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi import HTTPException, Request, status
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from config import NONCE_WINDOW_SECONDS, PROTOCOL_DOMAIN
from models import AgentWallet, UsedNonce

logger = logging.getLogger("vectrafi.auth")

SIGNATURE_HEADER = "X-VectraFi-Signature"
T = TypeVar("T", bound=BaseModel)


def _normalize_address(address: str) -> str:
    return address.lower()


@dataclass
class SignedBody:
    """Pre-read request body and signature header for use in sync handlers."""
    content: bytes
    signature: str | None


async def get_signed_body(request: Request) -> SignedBody:
    """FastAPI dependency: reads the raw body and signature header asynchronously.

    Inject this in place of `request: Request` to convert an async handler that
    only awaited `request.body()` into a sync handler (FastAPI threadpools it),
    eliminating the event-loop blocking caused by sync SQLAlchemy calls in async
    context (S-1 fix).
    """
    return SignedBody(
        content=await request.body(),
        signature=request.headers.get(SIGNATURE_HEADER),
    )


def verify_signed_payload_from_bytes(
    body_bytes: bytes,
    signature: str | None,
    db: Session,
    model: type[T],
) -> T:
    """Sync signature verification — all crypto and DB work, no I/O awaits.

    Extracted from verify_signed_payload so it can be called from sync route
    handlers that receive body bytes via the get_signed_body dependency.
    """
    if not body_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Request body is required",
        )

    body_text = body_bytes.decode("utf-8")
    if not signature:
        logger.warning("Rejected unsigned transaction — missing %s header", SIGNATURE_HEADER)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Missing required header: {SIGNATURE_HEADER}",
        )

    try:
        raw_payload = json.loads(body_text)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid JSON body: {exc.msg}",
        ) from exc

    if not isinstance(raw_payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Request body must be a JSON object",
        )

    wallet_address = raw_payload.get("wallet_address")
    if not wallet_address:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="wallet_address is required in signed transaction payloads",
        )

    message = encode_defunct(text=body_text)
    try:
        recovered_address = Account.recover_message(message, signature=signature)
    except Exception as exc:
        logger.warning("Signature recovery failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid cryptographic signature",
        ) from exc

    if _normalize_address(recovered_address) != _normalize_address(wallet_address):
        logger.warning(
            "Signature mismatch — recovered=%s claimed=%s",
            recovered_address,
            wallet_address,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Signature does not match wallet_address in payload",
        )

    agent_id = raw_payload.get("agent_id")
    if not agent_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="agent_id is required",
        )

    wallet = db.get(AgentWallet, agent_id)
    if wallet is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No wallet found for agent_id '{agent_id}'",
        )

    if _normalize_address(wallet.wallet_address) != _normalize_address(wallet_address):
        logger.warning(
            "Wallet address mismatch for agent=%s registered=%s claimed=%s",
            agent_id,
            wallet.wallet_address,
            wallet_address,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="wallet_address does not match registered agent wallet",
        )

    # -------------------------------------------------------------------------
    # F-02: Replay protection — nonce + timestamp + domain binding
    # Every signed payload MUST include:
    #   nonce     — unique string (UUID4 recommended); consumed once per agent.
    #   issued_at — UNIX timestamp integer; must be within NONCE_WINDOW_SECONDS.
    #   chain_id  — must equal PROTOCOL_DOMAIN ("vectrafi-sandbox-v1").
    # -------------------------------------------------------------------------
    nonce = raw_payload.get("nonce")
    if not nonce or not isinstance(nonce, str) or len(nonce) > 128:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="nonce is required (string ≤128 chars) in every signed payload",
        )

    issued_at_raw = raw_payload.get("issued_at")
    if issued_at_raw is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="issued_at (UNIX timestamp) is required in every signed payload",
        )
    try:
        issued_at = int(issued_at_raw)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="issued_at must be an integer UNIX timestamp",
        )

    now = int(time.time())
    if abs(now - issued_at) > NONCE_WINDOW_SECONDS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                f"Request timestamp is outside the valid window "
                f"(issued_at={issued_at}, now={now}, window=±{NONCE_WINDOW_SECONDS}s)"
            ),
        )

    req_chain_id = raw_payload.get("chain_id")
    if req_chain_id != PROTOCOL_DOMAIN:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"chain_id must be '{PROTOCOL_DOMAIN}'",
        )

    # Check nonce uniqueness (unique per agent_id to allow re-use across agents)
    existing = (
        db.query(UsedNonce)
        .filter(UsedNonce.agent_id == agent_id, UsedNonce.nonce == nonce)
        .first()
    )
    if existing is not None:
        logger.warning("Replay blocked — agent=%s nonce=%s", agent_id, nonce)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Nonce already consumed — replay attack blocked",
        )

    # Mark nonce consumed; committed atomically with the route handler's db.commit()
    db.add(UsedNonce(agent_id=agent_id, nonce=nonce, consumed_at=now))

    try:
        payload = model.model_validate(raw_payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(),
        ) from exc

    logger.info(
        "Verified signed transaction for agent=%s wallet=%s nonce=%s",
        agent_id,
        wallet_address,
        nonce,
    )
    return payload


async def verify_signed_payload(request: Request, db: Session, model: type[T]) -> T:
    """Async wrapper — reads body then delegates to the sync verification function."""
    body_bytes = await request.body()
    sig = request.headers.get(SIGNATURE_HEADER)
    return verify_signed_payload_from_bytes(body_bytes, sig, db, model)

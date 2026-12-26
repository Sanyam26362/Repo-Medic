"""FastAPI route for idempotent GitHub webhook ingestion and PR/check tracking."""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.config import Settings
from repomedic.modules.github.client import GitHubClient
from repomedic.modules.github.errors import GitHubError
from repomedic.modules.github.schemas import WebhookIngestionResponse
from repomedic.modules.github.service import process_github_webhook, verify_github_signature

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post(
    "/github",
    response_model=WebhookIngestionResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        status.HTTP_200_OK: {"model": WebhookIngestionResponse},
        status.HTTP_400_BAD_REQUEST: {"description": "Missing headers or malformed JSON payload"},
        status.HTTP_401_UNAUTHORIZED: {"description": "Invalid webhook HMAC signature"},
        status.HTTP_502_BAD_GATEWAY: {"description": "Upstream GitHub API error during SHA lookup"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "Webhook secret not configured in production"
        },
    },
)
async def receive_github_webhook(request: Request) -> JSONResponse:
    """Verify, deduplicate, and atomically ingest GitHub webhook deliveries."""
    delivery_id = (request.headers.get("X-GitHub-Delivery") or "").strip()
    event_type = (request.headers.get("X-GitHub-Event") or "").strip()
    if not delivery_id or not event_type:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing required X-GitHub-Delivery or X-GitHub-Event header",
        )

    settings: Settings = request.app.state.settings
    raw_secret = settings.app.github_webhook_secret
    secret = raw_secret.strip() if raw_secret else None
    if not secret:
        secret = None
    if secret is None and settings.app.app_env in ("production", "staging"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GitHub webhook secret is not configured",
        )

    raw_body = await request.body()
    if secret is not None:
        signature_header = request.headers.get("X-Hub-Signature-256")
        if not verify_github_signature(secret, raw_body, signature_header):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid X-Hub-Signature-256 signature",
            )
        signature_valid = True
    else:
        signature_valid = False

    try:
        decoded_body = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Request body must be valid JSON",
        ) from exc

    if not isinstance(decoded_body, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Request body must be a JSON object",
        )

    payload: dict[str, object] = {str(k): v for k, v in decoded_body.items()}
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    github_client: GitHubClient | None = getattr(request.app.state, "github_client", None)
    redis_client: Redis | None = getattr(request.app.state, "redis_client", None)
    try:
        result = await process_github_webhook(
            session_factory=session_factory,
            github_client=github_client,
            delivery_id=delivery_id,
            event_type=event_type,
            signature_valid=signature_valid,
            payload=payload,
            redis_client=redis_client,
        )
    except GitHubError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Upstream GitHub API error: {exc}",
        ) from None

    http_status = (
        status.HTTP_202_ACCEPTED if result.status == "accepted" else status.HTTP_200_OK
    )
    return JSONResponse(status_code=http_status, content=result.model_dump(mode="json"))

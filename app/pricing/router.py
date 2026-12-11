"""HTTP endpoints for price suggestions.

``POST /app/api/price/predict`` is tenant-scoped: the tenant middleware sets the schema
search path, and the company schema name is the tenant key the shared model was trained
with. ``GET /app/api/price/model`` reports which model version is loaded.
"""

from __future__ import annotations

import datetime
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..core.config import settings
from ..core.dependencies import get_tenant_db
from ..core.security import CurrentUser, get_current_user
from ..models.load import Load
from .pricer import CannotPrice, IncompatibleModel, Pricer
from .schemas import ModelInfo, PredictIn, PredictOut
from .service import quote_load, regime, response
from .store import load_current, model_version

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/app/api/price", tags=["price"])


def get_pricer(request: Request) -> Pricer:
    pricer: Pricer | None = getattr(request.app.state, "pricer", None)
    if pricer is None:
        try:
            pricer = load_current(settings.pricing_models_dir)
        except IncompatibleModel as error:
            logger.error("pricing model is incompatible: %s", error)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Price model is incompatible") from None
        except Exception as error:  # noqa: BLE001 - a broken bundle must not break the API
            logger.error("pricing model could not be loaded: %s", error)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Price model could not be loaded") from None
        if pricer is None:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Price model is not trained yet")
        request.app.state.pricer = pricer
    return pricer


@router.get("/model", response_model=ModelInfo)
async def model_info(
    request: Request,
    session: AsyncSession = Depends(get_tenant_db),
    user: CurrentUser = Depends(get_current_user),
) -> ModelInfo:
    del session, user
    pricer: Pricer | None = getattr(request.app.state, "pricer", None)
    version = model_version(settings.pricing_models_dir)
    return ModelInfo(
        loaded=pricer is not None or version is not None,
        version=pricer.version if pricer is not None else version,
        trained_until=pricer.trained_until.isoformat() if pricer is not None else None,
    )


@router.post(
    "/predict",
    response_model=PredictOut,
    responses={
        404: {"description": "Load not found in this company schema"},
        409: {"description": "Load cannot be priced: no miles or unknown vehicle class"},
        503: {"description": "Price model is not loaded"},
    },
)
async def predict_price(
    body: PredictIn,
    request: Request,
    session: AsyncSession = Depends(get_tenant_db),
    user: CurrentUser = Depends(get_current_user),
) -> PredictOut:
    del user
    pricer = get_pricer(request)
    load = await session.scalar(
        select(Load)
        .where(Load.id == body.load_id, Load.is_deleted.is_(False))
        .options(selectinload(Load.points))
    )
    if load is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Load not found")

    tenant = request.state.tenant
    now = datetime.datetime.now(datetime.UTC)
    try:
        quote = quote_load(pricer, tenant.schema_name, load, body.driver_price, now, list(load.points))
    except CannotPrice as error:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Load cannot be priced: {error}") from None

    return response(load.id, quote, await regime(session, pricer, load, quote, now))

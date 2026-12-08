from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.security import CurrentUser, get_current_user
from ..core.dependencies import get_tenant_db
from ..filters.load import LoadFilter, load_filter_params
from ..schemas.load import (
    DefaultMessageOnBidSchema,
    LoadDetailSchema,
    PaginatedLoads,
    LoadDetailInfoSchema,
)
from ..services.load import LoadDetailService, LoadListParams, LoadListService

router = APIRouter(prefix="/app/api", tags=["load"])


@router.get("/load/list/", response_model=PaginatedLoads)
@router.get("/load/list", response_model=PaginatedLoads, include_in_schema=False)
async def list_loads(
    request: Request,
    cargo_distance: float | None = Query(default=None, description="Override tenant cargo_distance"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=1000),
    filters: LoadFilter = Depends(load_filter_params),
    session: AsyncSession = Depends(get_tenant_db),
    user: CurrentUser = Depends(get_current_user),
) -> PaginatedLoads:
    tenant = getattr(request.state, "tenant", None)
    service = LoadListService(session, user, tenant=tenant)
    params = LoadListParams(
        cargo_distance=cargo_distance,
        page=page,
        page_size=page_size,
    )
    count, results = await service.list(params, filters)

    base_url = request.url
    forwarded_proto = request.headers.get("x-forwarded-proto")
    if forwarded_proto:
        base_url = base_url.replace(scheme=forwarded_proto.split(",")[0].strip())

    has_next = page * page_size < count
    next_url = str(base_url.include_query_params(page=page + 1)) if has_next else None
    prev_url = str(base_url.include_query_params(page=page - 1)) if page > 1 else None

    return PaginatedLoads(
        count=count,
        next=next_url,
        previous=prev_url,
        results=results,
    )


@router.get("/load/bid-message/", response_model=DefaultMessageOnBidSchema)
async def get_bid_message(
    request: Request,
    session: AsyncSession = Depends(get_tenant_db),
    user: CurrentUser = Depends(get_current_user),
) -> DefaultMessageOnBidSchema:
    del session, user
    tenant = getattr(request.state, "tenant", None)
    return DefaultMessageOnBidSchema.from_company(tenant)


@router.get("/load/{load_id}/", response_model=LoadDetailSchema)
async def retrieve_load(
    request: Request,
    load_id: int,
    session: AsyncSession = Depends(get_tenant_db),
    user: CurrentUser = Depends(get_current_user),
) -> LoadDetailSchema:
    tenant = getattr(request.state, "tenant", None)
    service = LoadDetailService(session, user, tenant=tenant)
    load = await service.get(load_id)
    if load is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    return load


@router.get("/load/info/{load_id}/", response_model=LoadDetailInfoSchema)
async def get_load_detail_info(
    request: Request,
    load_id: int,
    only_my_teams: bool = Query(
        default=False,
        description="If true, only return vehicles assigned to your company teams when you have any.",
    ),
    only_my_vehicles: bool = Query(
        default=False,
        description="If true, only return vehicles assigned to your personal team.",
    ),
    filters: LoadFilter = Depends(load_filter_params),
    session: AsyncSession = Depends(get_tenant_db),
    user: CurrentUser = Depends(get_current_user),
) -> LoadDetailInfoSchema:
    tenant = getattr(request.state, "tenant", None)
    service = LoadDetailService(session, user, tenant=tenant)
    info = await service.get_info(
        load_id,
        filters,
        only_my_teams=only_my_teams,
        only_my_vehicles=only_my_vehicles,
    )
    if info is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    return info
"""Port of ``VehicleListAPIView.get_queryset`` business logic.

Reproduces the Django behaviour:

* plain listing (status=1, registration_status=4) with ``VehicleFilter`` when no
  coordinates are supplied;
* proximity search using the Haversine formula (``with_distance`` /
  ``with_planned_distance``) when a coordinate / address / load_id / bid_id is
  supplied, including the ``driver_bid_price`` / ``owner_bid`` / ``is_on_load``
  annotations from ``with_common_annotations`` and team scoping.
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from math import cos, radians

from sqlalchemy import (
    Float,
    Integer,
    String,
    and_,
    case,
    cast,
    column,
    exists,
    func,
    literal,
    or_,
    select,
    table,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, selectinload

from ..core.security import CurrentUser
from ..filters.vehicle import VehicleFilter
from ..models.load import Bid, ConfirmedLoad, DriverBid, Load
from ..models.vehicle import Vehicle, VehicleType
from ..schemas.vehicle import VehicleSchema
from .mapbox import MapService

EARTH_RADIUS_MILES = 3958.756
FAVORITE_VEHICLE_RADIUS_MILES = 100.0
MILES_PER_DEGREE_LATITUDE = 69.0
vehicle_favorites = table(
    "owner_vehiclefavorite",
    column("user_id", Integer),
    column("vehicle_id", Integer),
    column("miles_out", Integer),
    column("color", String),
)


def favorite_radius_miles(miles_out: object | None) -> float:
    try:
        radius = float(miles_out)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return FAVORITE_VEHICLE_RADIUS_MILES
    return radius if radius > 0 else FAVORITE_VEHICLE_RADIUS_MILES


def _vehicle_favorite_scalar(user_id: int | None, field):
    if user_id is None:
        return literal(None, type_=field.type)
    return (
        select(field)
        .where(
            vehicle_favorites.c.user_id == user_id,
            vehicle_favorites.c.vehicle_id == Vehicle.id,
        )
        .limit(1)
        .scalar_subquery()
    )


def vehicle_favorite_miles_out(user_id: int | None):
    return _vehicle_favorite_scalar(user_id, vehicle_favorites.c.miles_out)


def vehicle_favorite_color(user_id: int | None):
    return _vehicle_favorite_scalar(user_id, vehicle_favorites.c.color)


def _favorite_within_radius(sky_distance_col, miles_out_col):
    return func.coalesce(
        sky_distance_col
        <= case(
            (miles_out_col > 0, miles_out_col),
            else_=FAVORITE_VEHICLE_RADIUS_MILES,
        ),
        literal(False),
    )


def vehicle_favorite_exists(user_id: int | None):
    """Correlated ``owner_vehicle.id`` favorite flag for the given user."""
    if user_id is None:
        return literal(False)
    return exists(
        select(1)
        .select_from(vehicle_favorites)
        .where(
            vehicle_favorites.c.user_id == user_id,
            vehicle_favorites.c.vehicle_id == Vehicle.id,
        )
    )


def _bounding_box(
    lat_col,
    lon_col,
    lat: float,
    lon: float,
    radius_miles: float | None,
):
    if radius_miles is None or radius_miles < 0:
        return None

    lat_delta = radius_miles / MILES_PER_DEGREE_LATITUDE

    lon_delta = radius_miles / (
        MILES_PER_DEGREE_LATITUDE * max(cos(radians(lat)), 0.001)
    )

    lat_min = lat - lat_delta
    lat_max = lat + lat_delta
    lon_min = lon - lon_delta
    lon_max = lon + lon_delta

    if (
        lat_min < -90
        or lat_max > 90
        or lon_min < -180
        or lon_max > 180
    ):
        return None

    return and_(
        lat_col.between(lat_min, lat_max),
        lon_col.between(lon_min, lon_max),
    )


def _haversine(lat_col, lon_col, lat: float, lon: float):
    lat_f = cast(lat_col, Float)
    lon_f = cast(lon_col, Float)

    inner = (
        func.cos(func.radians(lat))
        * func.cos(func.radians(lat_f))
        * func.cos(func.radians(lon_f) - func.radians(lon))
        + func.sin(func.radians(lat))
        * func.sin(func.radians(lat_f))
    )

    clamped = func.least(
        cast(1.0, Float),
        func.greatest(
            cast(-1.0, Float),
            inner,
        ),
    )

    return cast(
        cast(EARTH_RADIUS_MILES, Float) * func.acos(clamped),
        Float,
    )


@dataclass
class VehicleListParams:
    latitude: float | None = None
    longitude: float | None = None
    address: str | None = None
    radius: float | None = None
    load_id: int | None = None
    bid_id: int | None = None
    vehicle_ids: list[int] = field(default_factory=list)
    show_only_selected: bool = False
    has_matching_vehicles: bool = False
    only_my_teams: bool = False
    only_my_vehicles: bool = False
    page: int = 1
    page_size: int = 20


def build_matching_vehicle_type_condition(matching_vehicle_type: str):
    from .load import get_matching_type_names

    names_list = list(get_matching_type_names(matching_vehicle_type))
    if not names_list:
        from sqlalchemy import false
        return false()
    return or_(
        Vehicle.type.has(func.upper(VehicleType.name).in_(names_list)),
        Vehicle.types.any(func.upper(VehicleType.name).in_(names_list)),
    )


def _pickup_date_condition(pickup_date: datetime.datetime | None):
    """ASAP loads only match vehicles without a scheduled planned date."""
    if pickup_date is None:
        return Vehicle.planned_date_time.is_(None)
    return or_(
        Vehicle.planned_date_time.is_(None),
        Vehicle.planned_date_time <= pickup_date,
    )


class VehicleListService:
    def __init__(
        self,
        session: AsyncSession,
        user: CurrentUser,
        mapbox_token: str | None = None,
    ) -> None:
        self.session = session
        self.user = user
        self.team_ids = user.team_ids
        self.map_service = MapService(mapbox_token)

    async def list(
        self, params: VehicleListParams, filters: VehicleFilter
    ) -> tuple[int, list[VehicleSchema]]:
        latitude = params.latitude
        longitude = params.longitude

        if params.address:
            longitude, latitude = await self.map_service.get_coordinates(params.address)
            if longitude is None and latitude is None:
                return 0, []

        driver_bid_vehicle_ids: list[int] = []
        vehicle_id: int | None = None
        load: Load | None = None

        if params.load_id:
            load = await self.session.get(Load, params.load_id)
            if load is None:
                raise LookupError(f"Load not found! ID: {params.load_id}")
            if load.pick_up_longitude is not None and load.pick_up_latitude is not None:
                longitude = float(load.pick_up_longitude)
                latitude = float(load.pick_up_latitude)
            driver_bid_vehicle_ids = await self._driver_bid_vehicle_ids(
                params.load_id,
                filters=filters,
                only_my_teams=params.only_my_teams,
                only_my_vehicles=params.only_my_vehicles,
            )

        if params.bid_id:
            bid = await self.session.get(Bid, params.bid_id)
            if bid is None:
                raise LookupError(f"Bid not found! ID: {params.bid_id}")
            if not bid.load_id:
                raise LookupError("This bid has no Load!")
            load = await self.session.get(Load, bid.load_id)
            if load and load.pick_up_longitude is not None and load.pick_up_latitude is not None:
                longitude = float(load.pick_up_longitude)
                latitude = float(load.pick_up_latitude)
            vehicle_id = bid.vehicle_id

        matching_vehicle_type: str | None = None
        matching_weight: int | None = None
        if params.has_matching_vehicles and load is not None:
            if load.vehicle_type:
                matching_vehicle_type = load.vehicle_type
            if load.weight is not None:
                matching_weight = load.weight

        if latitude is not None and longitude is not None:
            radius = params.radius if params.radius is not None else -1
            if not params.load_id and params.bid_id:
                load_id = bid.load_id if bid else None
            else:
                load_id = params.load_id
            return await self._distance_list(
                float(latitude),
                float(longitude),
                radius,
                vehicle_id,
                driver_bid_vehicle_ids,
                bool(params.bid_id),
                load_id,
                params,
                matching_vehicle_type,
                matching_weight,
                load.pick_up_date if load is not None else None,
                filters=filters,
            )

        return await self._plain_list(
            filters,
            params,
            matching_vehicle_type,
            matching_weight,
            load.pick_up_date if load is not None else None,
        )

    async def _plain_list(
        self,
        filters: VehicleFilter,
        params: VehicleListParams,
        matching_vehicle_type: str | None = None,
        matching_weight: int | None = None,
        pickup_date: datetime.datetime | None = None,
    ) -> tuple[int, list[VehicleSchema]]:
        show_only_selected = params.show_only_selected and bool(params.vehicle_ids)
        team_cond = self.user.get_vehicle_team_condition(
            company_teams=filters.company_teams if filters else None,
            personal_teams=filters.personal_teams if filters else None,
            include_unassigned=True,
            only_my_teams=params.only_my_teams,
            only_my_vehicles=params.only_my_vehicles,
        )
        base = and_(
            Vehicle.status == 1,
            Vehicle.registration_status == 4,
            Vehicle.is_deleted.is_(False),
            team_cond,
        )
        if params.vehicle_ids and show_only_selected:
            base = and_(base, Vehicle.id.in_(params.vehicle_ids))
        if matching_vehicle_type:
            base = and_(
                base,
                build_matching_vehicle_type_condition(matching_vehicle_type),
            )
        if matching_weight is not None:
            base = and_(
                base,
                Vehicle.payload_lbs >= matching_weight,
            )
        if (
            pickup_date is not None
            or params.load_id is not None
            or params.bid_id is not None
        ):
            base = and_(base, _pickup_date_condition(pickup_date))
        combined = filters.combined()
        where = and_(base, combined) if combined is not None else base

        order = []
        if params.vehicle_ids and not show_only_selected:
            order.append(
                case((Vehicle.id.in_(params.vehicle_ids), 0), else_=1).asc()
            )
        order.append(self._favorite_exists().desc())
        order.append(Vehicle.id.desc())
        total_count = (
            select(func.count())
            .select_from(Vehicle)
            .where(where)
            .correlate(None)
            .scalar_subquery()
        )
        stmt = (
            select(
                Vehicle,
                total_count.label("_total_count"),
                self._favorite_exists().label("_has_favorite"),
                vehicle_favorite_color(self.user.user_id).label("_favorite_color"),
            )
            .where(where)
            .order_by(*order)
            .offset((params.page - 1) * params.page_size)
            .limit(params.page_size)
            .options(
                defer(Vehicle.location),
                defer(Vehicle.planned_location),
                selectinload(Vehicle.equipment),
                selectinload(Vehicle.types),
                selectinload(Vehicle.dock),
            )
        )
        rows = (await self.session.execute(stmt)).unique().all()
        if rows:
            count = rows[0][1]
            vehicles = [(row[0], bool(row[2]), row[3]) for row in rows]
        else:
            # The count scalar has no result row to carry its value on an empty page.
            count = await self.session.scalar(
                select(func.count()).select_from(Vehicle).where(where)
            )
            vehicles = []
        results = [
            VehicleSchema.from_vehicle(
                v,
                has_favorite=has_favorite,
                favorite_color=favorite_color,
            )
            for v, has_favorite, favorite_color in vehicles
        ]
        return int(count or 0), results

    async def _distance_list(
        self,
        lat: float,
        lon: float,
        radius: float | None,
        vehicle_id: int | None,
        driver_bid_vehicle_ids: list[int],
        is_bid: bool,
        load_id: int | None,
        params: VehicleListParams,
        matching_vehicle_type: str | None = None,
        matching_weight: int | None = None,
        pickup_date: datetime.datetime | None = None,
        filters: VehicleFilter | None = None,
    ) -> tuple[int, list[VehicleSchema]]:
        effective_radius = 300 if radius == -1 else radius
        load_clause = [DriverBid.load_id == load_id] if load_id else []
        dbp = (
            select(DriverBid.driver_price)
            .where(DriverBid.vehicle_id == Vehicle.id, DriverBid.is_deleted.is_(False), *load_clause)
            .limit(1)
            .scalar_subquery()
        )
        owner_bid_col = exists(
            select(DriverBid.id).where(
                DriverBid.vehicle_id == Vehicle.id,
                DriverBid.owner_bid.is_(True),
                DriverBid.is_deleted.is_(False),
                *load_clause,
            )
        )
        is_on_load_col = exists(
            select(ConfirmedLoad.id).where(
                ConfirmedLoad.vehicle_id == Vehicle.id,
                ConfirmedLoad.status.in_([1, 2, 3, 4]),
                ConfirmedLoad.is_deleted.is_(False),
            )
        )
        is_dbv = Vehicle.id.in_(driver_bid_vehicle_ids) if driver_bid_vehicle_ids else literal(False)
        show_only_selected = params.show_only_selected and bool(params.vehicle_ids)

        def base_filter():
            cond = and_(
                Vehicle.status == 1,
                Vehicle.registration_status == 4,
                Vehicle.is_deleted.is_(False),
            )
            if params.vehicle_ids and show_only_selected:
                if driver_bid_vehicle_ids:
                    cond = and_(
                        cond,
                        or_(
                            Vehicle.id.in_(params.vehicle_ids),
                            Vehicle.id.in_(driver_bid_vehicle_ids),
                        ),
                    )
                else:
                    cond = and_(cond, Vehicle.id.in_(params.vehicle_ids))
            if vehicle_id:
                cond = or_(cond, Vehicle.id == vehicle_id)
            if matching_vehicle_type:
                cond = and_(
                    cond,
                    build_matching_vehicle_type_condition(matching_vehicle_type),
                )
            if matching_weight is not None:
                cond = and_(
                    cond,
                    Vehicle.payload_lbs >= matching_weight,
                )
            if filters:
                f_cond = filters.combined()
                if f_cond is not None:
                    cond = and_(cond, f_cond)
            return cond

        def team_filter():
            cond = self.user.get_vehicle_team_condition(
                company_teams=filters.company_teams if filters else None,
                personal_teams=filters.personal_teams if filters else None,
                include_unassigned=True,
                only_my_teams=params.only_my_teams,
                only_my_vehicles=params.only_my_vehicles,
            )
            has_strict_team_scope = params.only_my_vehicles or (
                params.only_my_teams and self.user.has_company_teams
            )
            if is_bid and vehicle_id and not has_strict_team_scope:
                cond = or_(cond, Vehicle.id == vehicle_id)
            return cond

        common_cols = [
            is_dbv.label("is_driver_bid_vehicle"),
            dbp.label("driver_bid_price"),
            owner_bid_col.label("owner_bid"),
            is_on_load_col.label("is_on_load"),
            self._favorite_exists().label("has_favorite"),
            vehicle_favorite_miles_out(self.user.user_id).label("favorite_miles_out"),
        ]
        if params.vehicle_ids and not show_only_selected:
            common_cols.append(
                Vehicle.id.in_(params.vehicle_ids).label("is_selected_vehicle")
            )

        if is_bid:
            sky = _haversine(Vehicle.latitude, Vehicle.longitude, lat, lon)
            sky_pln = _haversine(
                Vehicle.planned_latitude, Vehicle.planned_longitude, lat, lon
            )
            is_requested = (Vehicle.id == vehicle_id) if vehicle_id is not None else literal(False)
            sel = select(
                Vehicle.id.label("vid"),
                sky.label("sky_distance"),
                literal("current").label("location_type"),
                is_requested.label("is_requested_vehicle"),
                *common_cols,
            ).where(
                base_filter(),
                Vehicle.is_current_location_active.is_(True),
            )
            tf = team_filter()
            if tf is not None:
                sel = sel.where(tf)
            if effective_radius is not None:
                sky_filter = sky <= effective_radius
                bbox = _bounding_box(
                    Vehicle.latitude, Vehicle.longitude, lat, lon, effective_radius
                )
                if bbox is not None:
                    sky_filter = and_(bbox, sky_filter)
                sel = sel.where(
                    or_(
                        is_requested,
                        is_dbv,
                        sky_filter,
                    )
                )

            planned_conditions = [
                base_filter(),
                Vehicle.is_planned_location_active.is_(True),
                Vehicle.planned_latitude.is_not(None),
                Vehicle.planned_longitude.is_not(None),
                Vehicle.planned_address.is_not(None),
                Vehicle.planned_address != "",
            ]
            if pickup_date is not None or load_id is not None:
                planned_conditions.append(_pickup_date_condition(pickup_date))
            planned = select(
                Vehicle.id.label("vid"),
                sky_pln.label("sky_distance"),
                literal("planned").label("location_type"),
                is_requested.label("is_requested_vehicle"),
                *common_cols,
            ).where(*planned_conditions)

            if tf is not None:
                planned = planned.where(tf)
            if effective_radius is not None:
                planned_sky_filter = sky_pln <= effective_radius
                planned_bbox = _bounding_box(
                    Vehicle.planned_latitude,
                    Vehicle.planned_longitude,
                    lat,
                    lon,
                    effective_radius,
                )
                if planned_bbox is not None:
                    planned_sky_filter = and_(planned_bbox, planned_sky_filter)
                planned = planned.where(
                    or_(
                        is_requested,
                        is_dbv,
                        planned_sky_filter,
                    )
                )

            unioned = union_all(sel, planned).subquery("veh")
            bid_order = []
            if params.vehicle_ids and not show_only_selected:
                bid_order.append(unioned.c.is_selected_vehicle.desc())
            bid_order.append(
                and_(
                    unioned.c.has_favorite,
                    _favorite_within_radius(
                        unioned.c.sky_distance,
                        unioned.c.favorite_miles_out,
                    ),
                ).desc()
            )
            bid_order.extend(
                [
                    unioned.c.is_requested_vehicle.desc(),
                    unioned.c.is_driver_bid_vehicle.desc(),
                    unioned.c.sky_distance.asc(),
                ]
            )
            ordered = select(unioned).order_by(*bid_order)
            return await self._materialise(ordered, params)

        sky_cur = _haversine(Vehicle.latitude, Vehicle.longitude, lat, lon)
        sky_pln = _haversine(Vehicle.planned_latitude, Vehicle.planned_longitude, lat, lon)

        def radius_filter(sky_expr, lat_col, lon_col):
            if effective_radius is None:
                return None
            condition = sky_expr <= effective_radius
            bbox = _bounding_box(lat_col, lon_col, lat, lon, effective_radius)
            if bbox is not None:
                condition = and_(bbox, condition)
            return or_(is_dbv, condition)

        radius_filter_cur = radius_filter(sky_cur, Vehicle.latitude, Vehicle.longitude)
        radius_filter_pln = radius_filter(
            sky_pln, Vehicle.planned_latitude, Vehicle.planned_longitude
        )

        cur = select(
            Vehicle.id.label("vid"),
            sky_cur.label("sky_distance"),
            literal("current").label("location_type"),
            literal(None).label("is_requested_vehicle"),
            *common_cols,
        ).where(
            base_filter(),
            Vehicle.is_current_location_active.is_(True),
        )

        planned_conditions = [
            base_filter(),
            Vehicle.is_planned_location_active.is_(True),
            Vehicle.planned_latitude.is_not(None),
            Vehicle.planned_longitude.is_not(None),
            Vehicle.planned_address.is_not(None),
            Vehicle.planned_address != "",
        ]
        if pickup_date is not None or load_id is not None:
            planned_conditions.append(_pickup_date_condition(pickup_date))
        pln = select(
            Vehicle.id.label("vid"),
            sky_pln.label("sky_distance"),
            literal("planned").label("location_type"),
            literal(None).label("is_requested_vehicle"),
            *common_cols,
        ).where(*planned_conditions)

        tf = team_filter()
        if tf is not None:
            cur = cur.where(tf)
            pln = pln.where(tf)
        if radius_filter_cur is not None:
            cur = cur.where(radius_filter_cur)
            pln = pln.where(radius_filter_pln)

        unioned = union_all(cur, pln).subquery("veh")

        dist_order = []
        if params.vehicle_ids and not show_only_selected:
            dist_order.append(unioned.c.is_selected_vehicle.desc())
        dist_order.append(
            and_(
                unioned.c.has_favorite,
                _favorite_within_radius(
                    unioned.c.sky_distance,
                    unioned.c.favorite_miles_out,
                ),
            ).desc()
        )
        dist_order.extend(
            [
                unioned.c.is_driver_bid_vehicle.desc(),
                unioned.c.sky_distance.asc(),
            ]
        )
        ordered = select(unioned).order_by(*dist_order)
        return await self._materialise(ordered, params)

    async def _materialise(self, ordered_stmt, params):
        # Count via a window function over the SAME union, so Postgres computes
        # the expensive Haversine union ONCE instead of re-running it for
        # COUNT(*). This is the dominant cost of the proximity listing.
        page_stmt = (
            ordered_stmt
            .add_columns(func.count().over().label("_total_count"))
            .offset((params.page - 1) * params.page_size)
            .limit(params.page_size)
        )

        rows = (await self.session.execute(page_stmt)).mappings().all()
        if not rows:
            return 0, []

        count = int(rows[0]["_total_count"] or 0)

        id_key = "vid" if "vid" in rows[0] else "id"
        vids = [row[id_key] for row in rows]

        vehicle_rows = (
            await self.session.execute(
                select(
                    Vehicle,
                    self._favorite_exists().label("has_favorite"),
                    vehicle_favorite_color(self.user.user_id).label("favorite_color"),
                )
                .where(Vehicle.id.in_(vids))
                .options(
                    defer(Vehicle.location),
                    defer(Vehicle.planned_location),
                    selectinload(Vehicle.equipment),
                    selectinload(Vehicle.types),
                    selectinload(Vehicle.dock),
                )
            )
        ).unique().all()
        by_id = {
            vehicle.id: (vehicle, bool(has_favorite), favorite_color)
            for vehicle, has_favorite, favorite_color in vehicle_rows
        }

        results: list[VehicleSchema] = []
        for row in rows:
            vehicle, has_favorite, favorite_color = by_id.get(
                row[id_key], (None, False, None)
            )
            if vehicle is None:
                continue
            sky_dist = row.get("sky_distance")
            results.append(
                VehicleSchema.from_vehicle(
                    vehicle,
                    sky_distance=round(float(sky_dist)) if sky_dist is not None else None,
                    location_type=row.get("location_type"),
                    driver_bid_price=row.get("driver_bid_price"),
                    owner_bid=row.get("owner_bid"),
                    is_on_load=row.get("is_on_load"),
                    is_requested_vehicle=row.get("is_requested_vehicle"),
                    has_favorite=has_favorite,
                    favorite_color=favorite_color,
                )
            )
        return count, results

    def _favorite_exists(self):
        return vehicle_favorite_exists(self.user.user_id)

    async def _driver_bid_vehicle_ids(
        self,
        load_id: int,
        filters: VehicleFilter | None = None,
        *,
        only_my_teams: bool,
        only_my_vehicles: bool,
    ) -> list[int]:
        stmt = (
            select(DriverBid.vehicle_id)
            .join(Vehicle, Vehicle.id == DriverBid.vehicle_id)
            .where(
                DriverBid.load_id == load_id,
                DriverBid.vehicle_id.is_not(None),
                DriverBid.is_deleted.is_(False),
                self.user.get_vehicle_team_condition(
                    company_teams=filters.company_teams if filters else None,
                    personal_teams=filters.personal_teams if filters else None,
                    include_unassigned=True,
                    only_my_teams=only_my_teams,
                    only_my_vehicles=only_my_vehicles,
                ),
            )
        )
        return [vid for vid in (await self.session.scalars(stmt)).all() if vid is not None]

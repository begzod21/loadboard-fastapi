from __future__ import annotations
import asyncio
import datetime
import logging
import math
import re
from dataclasses import dataclass

from sqlalchemy import and_, exists, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import joinedload, noload, selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.security import CurrentUser
from ..filters.load import LoadFilter
from ..models.load import (
    Bid,
    DriverBid,
    Load,
    load_is_read_users,
    load_vehicle_teams,
)
from ..models.vehicle import Driver, Team, Vehicle, VehicleType
from ..schemas.load import (
    BidInfoSchema,
    LoadDetailInfoSchema,
    LoadDetailSchema,
    LoadListSchema,
)
from ..schemas.company import TenantCompanyOut
from .notify import SenderToWebSocket
from .vehicle import (
    _bounding_box,
    favorite_radius_miles,
    vehicle_favorite_color,
    vehicle_favorite_exists,
    vehicle_favorite_miles_out,
    vehicle_favorites,
)

logger = logging.getLogger(__name__)

# strong refs to in-flight fire-and-forget tasks (prevents GC of running tasks)
_background_tasks: set[asyncio.Task] = set()


@dataclass
class LoadListParams:
    cargo_distance: float | None = None
    page: int = 1
    page_size: int = 20


class LoadListService:
    def __init__(
        self,
        session: AsyncSession,
        user: CurrentUser,
        tenant: TenantCompanyOut | None = None,
    ) -> None:
        self.session = session
        self.user = user
        self.tenant = tenant
        self.team_ids = user.team_ids

    async def list(
        self, params: LoadListParams, filters: LoadFilter
    ) -> tuple[int, list[LoadListSchema]]:
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=60)
        cargo_distance = (
            params.cargo_distance
            if params.cargo_distance is not None
            else -1
        )

        clauses = [Load.is_active.is_(True), Load.is_deleted.is_(False)]
        if cargo_distance != -1:
            clauses.append(Load.nearest_vehicles_count > 0)

        vehicle_scope = [
            Vehicle.status == 1,
            Vehicle.registration_status == 4,
            self.user.get_vehicle_team_condition(
                company_teams=filters.company_teams,
                personal_teams=filters.personal_teams,
                include_unassigned=True,
            ),
        ]

        load_team_cond = self.user.get_load_team_condition()
        if load_team_cond is not None:
            clauses.append(load_team_cond)

        is_bid_col = exists(
            select(Bid.id)
            .join(Vehicle, Vehicle.id == Bid.vehicle_id)
            .where(Bid.load_id == Load.id, Bid.created_at >= cutoff, *vehicle_scope)
        )
        is_driver_bid_col = exists(
            select(DriverBid.id)
            .join(Vehicle, Vehicle.id == DriverBid.vehicle_id)
            .where(
                DriverBid.load_id == Load.id,
                DriverBid.dispatch_bid_date.is_(None),
                DriverBid.created_at >= cutoff,
                *vehicle_scope,
            )
        )
        if self.user.user_id is not None:
            is_read_col = exists(
                select(load_is_read_users.c.id).where(
                    load_is_read_users.c.load_id == Load.id,
                    load_is_read_users.c.user_id == self.user.user_id,
                )
            )
        else:
            is_read_col = None

        # django-filter clauses
        clauses.extend(filters.conditions())
        where = and_(*clauses)

        count = await self.session.scalar(
            select(func.count()).select_from(Load).where(where)
        )
        if not count:
            return 0, []

        cols = [Load, is_bid_col.label("is_bid"), is_driver_bid_col.label("is_driver_bid")]
        if is_read_col is not None:
            cols.append(is_read_col.label("is_read"))

        stmt = (
            select(*cols)
            .where(where)
            .order_by(Load.received_date.desc())
            .offset((params.page - 1) * params.page_size)
            .limit(params.page_size)
            .options(
                joinedload(Load.broker_company),
                selectinload(Load.vehicle_teams),
            )
        )
        rows = (await self.session.execute(stmt)).unique().all()

        results: list[LoadListSchema] = [
            LoadListSchema.from_load(
                row[0],
                is_bid=row.is_bid,
                is_driver_bid=row.is_driver_bid,
                is_read=getattr(row, "is_read", False),
                radius=cargo_distance,
            )
            for row in rows
        ]
        return int(count), results

class LoadDetailService:
    def __init__(self, session: AsyncSession, user: CurrentUser, tenant: TenantCompanyOut | None) -> None:
        self.session = session
        self.user = user
        self.tenant: TenantCompanyOut | None = tenant

    async def get(
            self, 
            load_id: int,
        ) -> LoadDetailSchema | None:
        load = await self.session.scalar(
            select(Load)
            .where(
                Load.id == load_id,
                Load.is_deleted.is_(False),
            )
            .options(
                joinedload(Load.broker_company),
                selectinload(Load.points),
            )
        )
        if load is None:
            return None

        perms = self.user.permissions
        if self.user.is_superuser or "VIEW_ALL_BIDS_WITH_PRICES" in perms:
            view_mode = "with_prices"
        elif "VIEW_ALL_BIDS_WITHOUT_PRICES" in perms:
            view_mode = "without_prices"
        elif "VIEW_OWN_BIDS" in perms:
            view_mode = "own"
        else:
            view_mode = None

        bid_info = None
        if view_mode is not None:
            stmt = (
                select(
                    Bid.vehicle_id,
                    Bid.created_at,
                    Bid.driver_price,
                    Bid.broker_price,
                    Bid.dispatcher_id,
                    Vehicle.team_id,
                    Team.name.label("team_name"),
                    Vehicle.object_id,
                    Vehicle.driver_id,
                )
                .select_from(Bid)
                .join(Vehicle, Vehicle.id == Bid.vehicle_id, isouter=True)
                .join(Team, Team.id == Vehicle.team_id, isouter=True)
                .where(Bid.load_id == load.id)
                .order_by(Bid.id.desc())
            )
            if view_mode == "own":
                stmt = stmt.where(Bid.dispatcher_id == self.user.user_id)
            stmt = stmt.where(
                self.user.get_vehicle_team_condition(
                    include_unassigned=True,
                    include_coverage_shared_teams=(
                        "CAN_COVERAGE_SHARED_TEAMS" in self.user.permissions
                    ),
                )
            )

            rows = (await self.session.execute(stmt)).mappings().all()

            dispatcher_ids = [row.get("dispatcher_id") for row in rows if row.get("dispatcher_id") is not None]
            driver_ids = [row.get("driver_id") for row in rows if row.get("driver_id") is not None]

            dispatcher_names: dict[int, str | None] = {}
            if dispatcher_ids:
                dispatcher_ids_unique = tuple(dict.fromkeys(dispatcher_ids))
                dispatcher_rows = await self.session.execute(
                    text(
                        """
                        SELECT id, first_name, last_name
                        FROM user_user
                        WHERE id = ANY(:dispatcher_ids)
                        """
                    ),
                    {"dispatcher_ids": list(dispatcher_ids_unique)},
                )
                for dispatcher_row in dispatcher_rows:
                    first_name = dispatcher_row.first_name or ""
                    last_name = dispatcher_row.last_name or ""
                    dispatcher_names[int(dispatcher_row.id)] = (
                        " ".join(part for part in [first_name, last_name] if part).strip() or None
                    )

            drivers_by_id: dict[int, Driver] = {}
            if driver_ids:
                driver_rows = await self.session.scalars(
                    select(Driver).where(Driver.id.in_(tuple(dict.fromkeys(driver_ids))))
                )
                for driver in driver_rows.all():
                    drivers_by_id[int(driver.id)] = driver

            result = []
            for row in rows:
                show_prices = (
                    view_mode == "with_prices"
                    or view_mode == "own"
                    or (view_mode == "without_prices" and row.get("dispatcher_id") == self.user.user_id)
                )

                dispatcher_name = None
                driver_name = None

                dispatcher_id = row.get("dispatcher_id")
                if dispatcher_id is not None:
                    dispatcher_name = dispatcher_names.get(int(dispatcher_id))

                driver_id = row.get("driver_id")
                if driver_id is not None:
                    driver = drivers_by_id.get(int(driver_id))
                    if driver is not None:
                        driver_name = driver.full_name

                result.append(
                    BidInfoSchema(
                        vehicle_id=row.get("object_id") or row.get("vehicle_id"),
                        created_at=row.get("created_at"),
                        dispatcher_name=dispatcher_name,
                        driver_name=driver_name,
                        driver_price=(row.get("driver_price") or 0) if show_prices else 0,
                        broker_price=(row.get("broker_price") or 0) if show_prices else 0,
                        team=row.get("team_id"),
                        team_name=row.get("team_name"),
                    )
                )

            bid_info = result or None

        await self._mark_read(load_id)

        return LoadDetailSchema.from_load(
            load,
            bid_info=bid_info,
        )

    async def _mark_read(self, load_id: int) -> None:
        if self.user.user_id is None:
            return

        # Single atomic upsert — no SELECT round-trip and no duplicate race
        # (the M2M through-table carries UNIQUE(load_id, user_id)).
        result = await self.session.execute(
            pg_insert(load_is_read_users)
            .values(load_id=load_id, user_id=self.user.user_id)
            .on_conflict_do_nothing()
        )
        await self.session.commit()

        # Fire-and-forget so the websocket hop never delays the response.
        if result.rowcount and self.user.user_uuid is not None:
            task = asyncio.create_task(
                SenderToWebSocket().send_is_read_load(load_id, self.user.user_uuid)
            )
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)

    async def _has_favorite_nearby(
        self,
        load: Load,
        filters: LoadFilter,
    ) -> tuple[bool, str | None]:
        if self.user.user_id is None:
            return False, None
        favorites = (
            await self.session.execute(
                select(
                    Vehicle,
                    vehicle_favorites.c.miles_out,
                    vehicle_favorites.c.color,
                )
                .join(vehicle_favorites, vehicle_favorites.c.vehicle_id == Vehicle.id)
                .where(
                    vehicle_favorites.c.user_id == self.user.user_id,
                    Vehicle.status == 1,
                    Vehicle.registration_status == 4,
                    Vehicle.is_deleted.is_(False),
                    self.user.get_vehicle_team_condition(
                        company_teams=filters.company_teams,
                        personal_teams=filters.personal_teams,
                        include_unassigned=True,
                    ),
                )
                .options(
                    joinedload(Vehicle.type),
                    selectinload(Vehicle.types),
                )
            )
        ).unique().all()
        for vehicle, miles_out, color in favorites:
            if _favorite_vehicle_matches_load(
                load, vehicle, favorite_radius_miles(miles_out)
            ):
                return True, color
        return False, None

    async def get_info(
        self,
        load_id: int,
        filters: LoadFilter,
        *,
        only_my_teams: bool = False,
        only_my_vehicles: bool = False,
    ) -> LoadDetailInfoSchema | None:
        clauses = [
            Load.id == load_id,
            Load.is_deleted.is_(False),
        ]
        filter_conds = filters.conditions(include_teams=False)
        if filter_conds:
            clauses.extend(filter_conds)

        load = await self.session.scalar(
            select(Load).where(and_(*clauses))
        )
        if load is None:
            return None

        # Determine distance mode
        vehicle_ids: list[int] = []
        if filters.vehicle_ids:
            vehicle_ids = [
                int(vid.strip())
                for vid in str(filters.vehicle_ids).split(",")
                if vid.strip().isdigit()
            ]

        from ..core.security import parse_team_filter

        c_ids, c_all = parse_team_filter(filters.company_teams)
        p_ids, p_all = parse_team_filter(filters.personal_teams)
        if filters.vehicle_team:
            legacy_ids, _ = parse_team_filter(filters.vehicle_team)
            c_ids.extend(legacy_ids)
        has_team_filter = bool(c_ids or c_all or p_ids or p_all)

        has_vehicle_radius = (
            filters.vehicle_radius is not None
            and filters.vehicle_radius > 0
            and bool(vehicle_ids)
        )
        has_radius = filters.radius is not None and filters.radius > 0
        has_matching = _is_truthy(filters.has_matching_vehicles)
        has_type_filter = bool(filters.vehicle_type or filters.vehicle_types)
        requested_vehicle_types = ",".join(
            value
            for value in (filters.vehicle_type, filters.vehicle_types)
            if value
        )
        is_filtered = (
            has_vehicle_radius
            or has_radius
            or has_matching
            or has_type_filter
            or has_team_filter
        )

        if has_vehicle_radius:
            mode = "vehicle"
            radius_miles = float(filters.vehicle_radius)  # type: ignore[arg-type]
        elif has_matching:
            mode = "matching"
            radius_miles = 300.0
            if (
                self.tenant is not None
                and self.tenant.cargo_distance is not None
                and self.tenant.cargo_distance != -1
            ):
                radius_miles = float(self.tenant.cargo_distance)
            if filters.radius is not None and filters.radius > 0:
                radius_miles = float(filters.radius)
        elif has_radius:
            mode = "radius"
            radius_miles = float(filters.radius)  # type: ignore[arg-type]
        elif (
            self.tenant is not None
            and self.tenant.cargo_distance is not None
            and self.tenant.cargo_distance != -1
        ):
            mode = "radius"
            radius_miles = float(self.tenant.cargo_distance)
        elif has_team_filter or has_type_filter:
            mode = "radius"
            radius_miles = 300.0
        else:
            mode = "none"
            radius_miles = 0.0

        if mode == "none":
            has_favorite, favorite_color = await self._has_favorite_nearby(
                load, filters
            )
            return LoadDetailInfoSchema(
                id=load.id,
                miles_out=load.miles_out or 0,
                nearest_vehicles_count=load.nearest_vehicles_count or 0,
                miles_out_by_type=0,
                nearest_vehicles_count_by_type=0,
                has_favorite=has_favorite,
                favorite_color=favorite_color,
            )

        if load.pick_up_latitude is None or load.pick_up_longitude is None:
            if is_filtered:
                return None
            return LoadDetailInfoSchema(
                id=load.id,
                miles_out=0,
                nearest_vehicles_count=0,
                miles_out_by_type=0,
                nearest_vehicles_count_by_type=0,
                has_favorite=False,
            )

        load_lat = float(load.pick_up_latitude)
        load_lon = float(load.pick_up_longitude)

        # Construct bounding box to restrict vehicle search space using PostgreSQL indexes
        curr_bbox = _bounding_box(
            Vehicle.latitude,
            Vehicle.longitude,
            load_lat,
            load_lon,
            radius_miles,
        )
        plan_bbox = _bounding_box(
            Vehicle.planned_latitude,
            Vehicle.planned_longitude,
            load_lat,
            load_lon,
            radius_miles,
        )
        location_conditions = []
        if curr_bbox is not None:
            location_conditions.append(
                and_(Vehicle.is_current_location_active.is_(True), curr_bbox)
            )
        if plan_bbox is not None:
            location_conditions.append(
                and_(
                    Vehicle.is_planned_location_active.is_(True),
                    plan_bbox,
                    Vehicle.planned_address.is_not(None),
                    Vehicle.planned_address != "",
                )
            )
        loc_cond = or_(*location_conditions) if location_conditions else None

        v_query = (
            select(Vehicle)
            .options(
                joinedload(Vehicle.type),
                selectinload(Vehicle.types),
                noload(Vehicle.owner_company),
                noload(Vehicle.driver),
                noload(Vehicle.second_driver),
                noload(Vehicle.team),
                noload(Vehicle.equipment),
            )
            .where(
                Vehicle.status == 1,
                Vehicle.registration_status == 4,
                Vehicle.is_deleted.is_(False),
            )
        )

        show_only_selected = _is_truthy(filters.show_only_selected)
        team_cond = self.user.get_vehicle_team_condition(
            company_teams=filters.company_teams,
            personal_teams=filters.personal_teams,
            include_unassigned=True,
            only_my_teams=only_my_teams,
            only_my_vehicles=only_my_vehicles,
        )

        if mode == "vehicle":
            if show_only_selected:
                v_query = v_query.where(Vehicle.id.in_(vehicle_ids))
            else:
                if loc_cond is not None:
                    team_cond = and_(team_cond, loc_cond)
                v_query = v_query.where(or_(Vehicle.id.in_(vehicle_ids), team_cond))
        else:
            v_query = v_query.where(team_cond)
            if loc_cond is not None:
                v_query = v_query.where(loc_cond)

        matching_vehicle_type = load.vehicle_type
        matching_weight = load.weight or 0

        matching_type_names = get_matching_type_names(matching_vehicle_type)

        matching_conditions = []
        if has_matching:
            if matching_vehicle_type:
                matching_conditions.append(
                    build_matching_vehicle_type_condition(matching_vehicle_type)
                )
            if requested_vehicle_types:
                matching_conditions.append(
                    build_matching_vehicle_type_condition(requested_vehicle_types)
                )
            if matching_weight > 0:
                matching_conditions.append(Vehicle.payload_lbs >= matching_weight)

        if matching_conditions:
            if mode == "vehicle" and vehicle_ids:
                v_query = v_query.where(
                    or_(Vehicle.id.in_(vehicle_ids), and_(*matching_conditions))
                )
            else:
                v_query = v_query.where(and_(*matching_conditions))

        vehicle_rows = (
            await self.session.execute(
                v_query.add_columns(
                    vehicle_favorite_exists(self.user.user_id).label("has_favorite"),
                    vehicle_favorite_miles_out(self.user.user_id).label(
                        "favorite_miles_out"
                    ),
                    vehicle_favorite_color(self.user.user_id).label("favorite_color"),
                )
            )
        ).unique().all()

        selected_id_set = set(vehicle_ids)
        selected_in_radius_count = 0
        has_favorite_in_radius = False
        favorite_color = None

        stats_distances: list[int] = []
        current_in_radius_count = 0
        planned_in_radius_count = 0

        stats_typed_distances: list[int] = []
        current_typed_in_radius_count = 0
        planned_typed_in_radius_count = 0

        for (
            row,
            row_has_favorite,
            row_favorite_miles_out,
            row_favorite_color,
        ) in vehicle_rows:
            v_lat = float(row.latitude) if row.latitude is not None else None
            v_lon = float(row.longitude) if row.longitude is not None else None
            v_plat = (
                float(row.planned_latitude)
                if row.planned_latitude is not None
                else None
            )
            v_plon = (
                float(row.planned_longitude)
                if row.planned_longitude is not None
                else None
            )
            v_payload = float(row.payload_lbs) if row.payload_lbs is not None else None
            v_type_names = row.all_type_names

            curr_valid = (
                bool(row.is_current_location_active)
                and v_lat is not None
                and v_lon is not None
                and (v_lat != 0 or v_lon != 0)
            )
            planned_date_valid = (
                row.planned_date_time is None
                or (
                    load.pick_up_date is not None
                    and row.planned_date_time <= load.pick_up_date
                )
            )
            plan_valid = (
                bool(row.is_planned_location_active)
                and v_plat is not None
                and v_plon is not None
                and (v_plat != 0 or v_plon != 0)
                and bool(row.planned_address and row.planned_address.strip())
                and planned_date_valid
            )

            d_curr = (
                haversine_distance(v_lat, v_lon, load_lat, load_lon)
                if curr_valid
                else None
            )
            d_plan = (
                haversine_distance(v_plat, v_plon, load_lat, load_lon)
                if plan_valid
                else None
            )

            curr_in_radius = d_curr is not None and d_curr <= radius_miles
            plan_in_radius = d_plan is not None and d_plan <= radius_miles

            if not curr_in_radius and not plan_in_radius:
                continue

            v_names_upper = {name.strip().upper() for name in v_type_names if name}
            type_matches = bool(v_names_upper & matching_type_names) if matching_type_names else (True if has_matching else False)
            weight_matches = _match_weight(matching_weight, v_payload)
            is_matching_vehicle = type_matches and weight_matches
            is_selected = mode == "vehicle" and row.id in selected_id_set

            # In has_matching mode, only consider vehicles that match both type and weight
            if has_matching and not is_matching_vehicle and not is_selected:
                continue

            favorite_radius = favorite_radius_miles(row_favorite_miles_out)
            if row_has_favorite and (
                (d_curr is not None and d_curr <= favorite_radius)
                or (d_plan is not None and d_plan <= favorite_radius)
            ):
                if not has_favorite_in_radius:
                    favorite_color = row_favorite_color
                has_favorite_in_radius = True

            counts_by_type = is_matching_vehicle or (has_matching and is_selected)

            if curr_in_radius:
                stats_distances.append(round(d_curr))  # type: ignore[arg-type]
                current_in_radius_count += 1
                if counts_by_type:
                    stats_typed_distances.append(round(d_curr))  # type: ignore[arg-type]
                    current_typed_in_radius_count += 1

            if plan_in_radius:
                stats_distances.append(round(d_plan))  # type: ignore[arg-type]
                planned_in_radius_count += 1
                if counts_by_type:
                    stats_typed_distances.append(round(d_plan))  # type: ignore[arg-type]
                    planned_typed_in_radius_count += 1

            if is_selected and (curr_in_radius or plan_in_radius):
                selected_in_radius_count += 1

        nearest_miles = min(stats_distances) if stats_distances else 0
        nearest_vehicles_count = current_in_radius_count + planned_in_radius_count

        miles_out_by_type = (
            min(stats_typed_distances) if stats_typed_distances else 0
        )
        nearest_vehicles_count_by_type = (
            current_typed_in_radius_count + planned_typed_in_radius_count
        )

        # Inclusion criteria when filtered: return 404 (None) if counts are 0
        if has_matching:
            nearest_miles = miles_out_by_type
            nearest_vehicles_count = nearest_vehicles_count_by_type

            if nearest_vehicles_count == 0:
                return None
            if mode == "vehicle" and selected_in_radius_count == 0:
                return None
        elif mode == "vehicle":
            if selected_in_radius_count == 0:
                return None
        elif has_radius or has_team_filter:
            if nearest_vehicles_count == 0:
                return None

        return LoadDetailInfoSchema(
            id=load.id,
            miles_out=nearest_miles,
            nearest_vehicles_count=nearest_vehicles_count,
            miles_out_by_type=miles_out_by_type,
            nearest_vehicles_count_by_type=nearest_vehicles_count_by_type,
            has_favorite=has_favorite_in_radius,
            favorite_color=favorite_color,
        )


EARTH_RADIUS_MILES = 3958.756


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    rad_lat1 = math.radians(lat1)
    rad_lon1 = math.radians(lon1)
    rad_lat2 = math.radians(lat2)
    rad_lon2 = math.radians(lon2)

    dlat = rad_lat2 - rad_lat1
    dlon = rad_lon2 - rad_lon1

    a = (
        math.sin(dlat / 2.0) ** 2
        + math.cos(rad_lat1) * math.cos(rad_lat2) * math.sin(dlon / 2.0) ** 2
    )
    c = 2.0 * math.asin(min(1.0, math.sqrt(max(0.0, a))))
    return EARTH_RADIUS_MILES * c


def _is_truthy(value: object | None) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "t", "yes", "y", "1")


TYPE_SYNONYMS: dict[str, set[str]] = {
    "V": {"V", "VAN", "DRY VAN"},
    "VAN": {"V", "VAN", "DRY VAN"},
    "DRY VAN": {"V", "VAN", "DRY VAN"},
    "R": {"R", "REEFER", "REFRIGERATED"},
    "REEFER": {"R", "REEFER", "REFRIGERATED"},
    "REFRIGERATED": {"R", "REEFER", "REFRIGERATED"},
    "F": {"F", "FLATBED", "FB"},
    "FB": {"F", "FLATBED", "FB"},
    "FLATBED": {"F", "FLATBED", "FB"},
    "SB": {"SB", "STRAIGHT BOX", "BOX TRUCK", "B"},
    "BOX TRUCK": {"SB", "STRAIGHT BOX", "BOX TRUCK", "B"},
    "STRAIGHT BOX": {"SB", "STRAIGHT BOX", "BOX TRUCK", "B"},
    "HS": {"HS", "HOTSHOT", "HOT SHOT"},
    "HOTSHOT": {"HS", "HOTSHOT", "HOT SHOT"},
    "HOT SHOT": {"HS", "HOTSHOT", "HOT SHOT"},
    "PO": {"PO", "POWER ONLY"},
    "POWER ONLY": {"PO", "POWER ONLY"},
    "SS": {"SS", "SMALL STRAIGHT"},
    "SMALL STRAIGHT": {"SS", "SMALL STRAIGHT"},
    "LS": {"LS", "LARGE STRAIGHT"},
    "LARGE STRAIGHT": {"LS", "LARGE STRAIGHT"},
    "CV": {"CV", "CARGO VAN"},
    "CARGO VAN": {"CV", "CARGO VAN"},
    "SP": {"SP", "SPRINTER", "SPRINTER VAN"},
    "SPRINTER": {"SP", "SPRINTER", "SPRINTER VAN"},
    "SPRINTER VAN": {"SP", "SPRINTER", "SPRINTER VAN"},
}


def get_matching_type_names(matching_vehicle_type: str | None) -> set[str]:
    if not matching_vehicle_type:
        return set()
    parts = [p.strip().upper() for p in re.split(r"[,/|]", str(matching_vehicle_type)) if p.strip()]
    matching_names: set[str] = set(parts)
    for part in parts:
        if part in TYPE_SYNONYMS:
            matching_names.update(TYPE_SYNONYMS[part])
    return matching_names


def build_matching_vehicle_type_condition(matching_vehicle_type: str):
    names_list = list(get_matching_type_names(matching_vehicle_type))
    if not names_list:
        from sqlalchemy import false
        return false()
    return or_(
        Vehicle.type.has(func.upper(VehicleType.name).in_(names_list)),
        Vehicle.types.any(func.upper(VehicleType.name).in_(names_list)),
    )


def _match_vehicle_type(
    load_type_raw: str | None,
    vehicle_type_raw: str | list[str] | set[str] | tuple[str, ...] | None,
) -> bool:
    if not load_type_raw or not vehicle_type_raw:
        return False
    matching_names = get_matching_type_names(load_type_raw)
    if not matching_names:
        return False
    if isinstance(vehicle_type_raw, (list, set, tuple)):
        v_names = {vt.strip().upper() for vt in vehicle_type_raw if vt}
    else:
        v_names = {vehicle_type_raw.strip().upper()}
    return bool(v_names & matching_names)


def _match_weight(load_weight: int | float | None, vehicle_payload: float | None) -> bool:
    if load_weight is None or load_weight <= 0:
        return True
    if vehicle_payload is None:
        return False
    return vehicle_payload >= load_weight


def _favorite_vehicle_matches_load(load: Load, vehicle: Vehicle, radius_miles: float) -> bool:
    if load.pick_up_latitude is None or load.pick_up_longitude is None:
        return False

    load_lat = float(load.pick_up_latitude)
    load_lon = float(load.pick_up_longitude)
    distances: list[float] = []

    if (
        vehicle.is_current_location_active
        and vehicle.latitude is not None
        and vehicle.longitude is not None
    ):
        distances.append(
            haversine_distance(
                float(vehicle.latitude), float(vehicle.longitude), load_lat, load_lon
            )
        )

    planned_date_matches = vehicle.planned_date_time is None or (
        load.pick_up_date is not None and vehicle.planned_date_time <= load.pick_up_date
    )
    if (
        vehicle.is_planned_location_active
        and vehicle.planned_latitude is not None
        and vehicle.planned_longitude is not None
        and vehicle.planned_address
        and planned_date_matches
    ):
        distances.append(
            haversine_distance(
                float(vehicle.planned_latitude),
                float(vehicle.planned_longitude),
                load_lat,
                load_lon,
            )
        )

    if not distances or min(distances) > radius_miles + 0.5:
        return False
    if not _match_vehicle_type(load.vehicle_type, vehicle.all_type_names):
        return False

    payload = float(vehicle.payload_lbs) if vehicle.payload_lbs is not None else None
    return payload is None or payload >= float(load.weight or 0)

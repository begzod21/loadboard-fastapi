from __future__ import annotations

import datetime
import decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..models.vehicle import Vehicle


class DriverForVehicleListSchema(BaseModel):
    """Equivalent of ``DriverForVehicleListSerializer``."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    full_name: str | None = None
    citizenship: str | None = None
    phone: str | None = None
    address: str | None = None
    birth: datetime.date | None = None
    email: str | None = None


class VehicleSchema(BaseModel):
    """Equivalent of ``VehicleSerializer`` (read representation)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    object_id: str | None = None
    driver: DriverForVehicleListSchema | None = None
    second_driver: DriverForVehicleListSchema | None = None

    owner_phone: str | None = None
    owner_name: str | None = None
    owner_company_name: str | None = None

    sky_distance: int | None = None
    road_distance: float | None = None

    type_name: str | None = None
    type_names: list[str] = Field(default_factory=list)
    team: int | None = None
    team_name: str | None = None

    driver_bid_price: float | None = None
    owner_bid: bool | None = None
    is_on_load: bool | None = None
    is_requested_vehicle: bool | None = None
    has_favorite: bool = False
    favorite_color: str | None = None

    road_duration: str | None = None

    equipment_names: str | None = None
    equipment_short_names: str | None = None

    status: int | None = None
    last_address: str | None = None
    last_geo_date_time: datetime.datetime | None = None
    notes: str | None = None

    type: int | None = None
    types: list[int] = Field(default_factory=list)
    owner_company: int | None = None
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None

    useful_cargo_length: float | None = None
    useful_cargo_width: float | None = None
    useful_cargo_height: float | None = None
    payload_lbs: float | None = None
    door_width: float | None = None
    door_height: float | None = None
    dock_height: str | None = None

    location_type: str | None = None
    planned_address: str | None = None
    planned_date_time: datetime.datetime | None = None
    latitude: decimal.Decimal | None = None
    longitude: decimal.Decimal | None = None
    planned_latitude: decimal.Decimal | None = None
    planned_longitude: decimal.Decimal | None = None
    updated_planned_location_at: datetime.datetime | None = None

    @field_validator("sky_distance", mode="before")
    @classmethod
    def _round_sky_distance(cls, v: object) -> object:
        if v is not None:
            try:
                return round(float(v))
            except (ValueError, TypeError):
                return v
        return v

    @classmethod
    def from_vehicle(
        cls,
        vehicle: Vehicle,
        *,
        sky_distance: float | int | None = None,
        location_type: str | None = None,
        driver_bid_price: float | None = None,
        owner_bid: bool | None = None,
        is_on_load: bool | None = None,
        is_requested_vehicle: bool | None = None,
        has_favorite: bool = False,
        favorite_color: str | None = None,
        road_distance: float | None = None,
        road_duration: str | None = None,
    ) -> "VehicleSchema":
        """Build the schema from an ORM ``Vehicle`` plus query-time annotations.

        This mirrors how the DRF serializer combines model fields with the
        annotations injected by ``VehicleListAPIView.get_queryset``.
        """
        owner = vehicle.owner_company
        owner_name = None
        if owner is not None:
            first = owner.company_applicant_first_name or ""
            last = owner.company_applicant_last_name or ""
            full = f"{first} {last}".strip()
            owner_name = full or None

        rounded_sky_distance = (
            round(float(sky_distance)) if sky_distance is not None else None
        )

        return cls.model_construct(
            id=vehicle.id,
            object_id=vehicle.object_id,
            driver=(
                DriverForVehicleListSchema.model_construct(
                    id=vehicle.driver.id,
                    full_name=vehicle.driver.full_name,
                    citizenship=vehicle.driver.citizenship,
                    phone=vehicle.driver.phone,
                    address=vehicle.driver.address,
                    birth=vehicle.driver.birth,
                    email=vehicle.driver.email,
                )
                if vehicle.driver
                else None
            ),
            second_driver=(
                DriverForVehicleListSchema.model_construct(
                    id=vehicle.second_driver.id,
                    full_name=vehicle.second_driver.full_name,
                    citizenship=vehicle.second_driver.citizenship,
                    phone=vehicle.second_driver.phone,
                    address=vehicle.second_driver.address,
                    birth=vehicle.second_driver.birth,
                    email=vehicle.second_driver.email,
                )
                if vehicle.second_driver
                else None
            ),
            owner_phone=owner.company_phone if owner else None,
            owner_name=owner_name,
            owner_company_name=owner.company_name if owner else None,
            sky_distance=rounded_sky_distance,
            road_distance=road_distance,
            type_name=vehicle.type.name if vehicle.type else (vehicle.types[0].name if getattr(vehicle, "types", None) else None),
            type_names=vehicle.all_type_names,
            team=vehicle.team_id,
            team_name=vehicle.team.name if vehicle.team else None,
            driver_bid_price=driver_bid_price,
            owner_bid=owner_bid,
            is_on_load=is_on_load,
            is_requested_vehicle=is_requested_vehicle,
            has_favorite=has_favorite,
            favorite_color=favorite_color,
            road_duration=road_duration,
            equipment_names=vehicle.equipment_names,
            equipment_short_names=vehicle.equipment_short_names,
            status=vehicle.status,
            last_address=vehicle.last_address,
            last_geo_date_time=vehicle.last_geo_date_time,
            notes=vehicle.notes,
            type=vehicle.type_id,
            types=vehicle.all_type_ids,
            owner_company=vehicle.owner_company_id,
            created_at=vehicle.created_at,
            updated_at=vehicle.updated_at,
            useful_cargo_length=vehicle.useful_cargo_length,
            useful_cargo_width=vehicle.useful_cargo_width,
            useful_cargo_height=vehicle.useful_cargo_height,
            payload_lbs=vehicle.payload_lbs,
            door_width=vehicle.door_width,
            door_height=vehicle.door_height,
            dock_height=", ".join(dock.name for dock in vehicle.dock if dock.name) or None,
            location_type=location_type,
            planned_address=vehicle.planned_address,
            planned_date_time=vehicle.planned_date_time,
            latitude=vehicle.latitude,
            longitude=vehicle.longitude,
            planned_latitude=vehicle.planned_latitude,
            planned_longitude=vehicle.planned_longitude,
            updated_planned_location_at=vehicle.updated_planned_location_at,
        )


class PaginatedVehicles(BaseModel):
    """DRF-style paginated envelope (``CustomPagination``)."""

    count: int
    next: str | None = None
    previous: str | None = None
    results: list[VehicleSchema]

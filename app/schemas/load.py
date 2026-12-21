from __future__ import annotations

import datetime
import decimal
import re
from functools import lru_cache

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..models.load import Load


@lru_cache(maxsize=256)
def _build_default_message_on_bid(
    bid_message: str | None,
    mc_number: str | None,
) -> str | None:
    if not bid_message:
        return None

    text = str(bid_message)
    if not mc_number or "[mc]" not in text:
        return text

    return text.replace("[mc]", str(mc_number))


def _extract_company_message_data(company_data: object | None) -> tuple[object | None, object | None]:
    if company_data is None:
        return None, None

    if hasattr(company_data, "get"):
        return company_data.get("bid_message"), company_data.get("mc_number")

    return getattr(company_data, "bid_message", None), getattr(company_data, "mc_number", None)


class LoadListSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    received_date: datetime.datetime | None = None
    pick_up_at: str | None = None
    deliver_to: str | None = None
    suggested_truck: str | None = None
    miles: int | None = None
    contact_name: str | None = None
    source_name: str | None = None
    vehicle_type: str | None = None

    is_read: bool | None = None
    is_pinned: bool | None = None
    is_bid: bool | None = None
    is_driver_bid: bool | None = None

    pick_up_at_state: str | None = None
    pick_up_date: datetime.datetime | None = None
    pick_up_latitude: decimal.Decimal | None = None
    pick_up_longitude: decimal.Decimal | None = None
    deliver_to_state: str | None = None
    delivery_date: datetime.datetime | None = None

    miles_out: int | None = None
    nearest_vehicles_count: int | None = None
    miles_out_by_type: int | None = None
    nearest_vehicles_count_by_type: int | None = None
    radius: float | None = None
    broker_rating: float | int | None = None
    count_day: int | None = None
    vehicle_teams: list[int] = Field(default_factory=list)
    broker_company: int | None = None
    has_driver_in_all_teams: bool | None = None

    @classmethod
    def from_load(
        cls,
        load: Load,
        *,
        is_bid: bool | None = None,
        is_driver_bid: bool | None = None,
        is_read: bool | None = None,
        is_pinned: bool | None = None,
        radius: float | None = None,
        miles_out: int | None = None,
        nearest_vehicles_count: int | None = None,
        miles_out_by_type: int | None = None,
        nearest_vehicles_count_by_type: int | None = None,
    ) -> "LoadListSchema":
        return cls(
            id=load.id,
            received_date=load.received_date,
            pick_up_at=load.pick_up_at,
            deliver_to=load.deliver_to,
            suggested_truck=load.suggested_truck,
            miles=load.miles,
            contact_name=load.contact_name,
            source_name=load.source_name,
            vehicle_type=load.vehicle_type,
            is_read=is_read,
            is_pinned=is_pinned,
            is_bid=is_bid,
            is_driver_bid=is_driver_bid,
            pick_up_at_state=load.pick_up_at_state,
            pick_up_date=load.pick_up_date,
            pick_up_latitude=load.pick_up_latitude,
            pick_up_longitude=load.pick_up_longitude,
            deliver_to_state=load.deliver_to_state,
            delivery_date=load.delivery_date,
            miles_out=miles_out if miles_out is not None else getattr(load, "miles_out", None),
            nearest_vehicles_count=nearest_vehicles_count if nearest_vehicles_count is not None else getattr(load, "nearest_vehicles_count", None),
            miles_out_by_type=miles_out_by_type if miles_out_by_type is not None else getattr(load, "miles_out_by_type", None),
            nearest_vehicles_count_by_type=nearest_vehicles_count_by_type if nearest_vehicles_count_by_type is not None else getattr(load, "nearest_vehicles_count_by_type", None),
            radius=radius,
            broker_rating=load.broker_company.rating if load.broker_company else None,
            count_day=load.count_day,
            vehicle_teams=[t.id for t in (getattr(load, "vehicle_teams", None) or [])],
            broker_company=load.broker_company_id,
            has_driver_in_all_teams=load.has_driver_in_all_teams,
        )


class PaginatedLoads(BaseModel):
    count: int
    next: str | None = None
    previous: str | None = None
    results: list[LoadListSchema]


class LoadPointSchema(BaseModel):

    model_config = ConfigDict(from_attributes=True)

    id: int
    type: str | None = None
    order: int | None = None
    address: str | None = None
    latitude: decimal.Decimal | None = None
    longitude: decimal.Decimal | None = None
    state: str | None = None
    zip_code: str | None = None
    date: datetime.datetime | None = None


class BidInfoSchema(BaseModel):
    vehicle_id: str | int | None = None
    created_at: datetime.datetime | None = None
    dispatcher_name: str | None = None
    driver_name: str | None = None
    driver_price: float | None = 0
    broker_price: float | None = 0
    team: int | None = None
    team_name: str | None = None


class DefaultMessageOnBidSchema(BaseModel):
    bid_message: str | None = None

    @classmethod
    def from_company(cls, company_data: object | None) -> "DefaultMessageOnBidSchema":
        bid_message, mc_number = _extract_company_message_data(company_data)
        return cls(
            bid_message=_build_default_message_on_bid(
                str(bid_message) if bid_message is not None else None,
                str(mc_number) if mc_number is not None else None,
            )
        )

class LoadDetailInfoSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    miles_out: int = 0
    nearest_vehicles_count: int = 0
    miles_out_by_type: int = 0
    nearest_vehicles_count_by_type: int = 0
    has_favorite: bool = False
    favorite_color: str | None = None



class LoadDetailSchema(BaseModel):
    id: int
    pick_up_at: str | None = None
    pick_up_date_raw: str | None = None
    deliver_to: str | None = None
    delivery_date_raw: str | None = None
    miles: int | None = None
    pieces: int | None = None
    weight: int | None = None
    dims: object | None = None
    stackable: bool | None = None
    hazardous: bool | None = None
    load_type: str | None = None
    fast_load: bool | None = None
    dock_level: bool | None = None
    suggested_truck: str | None = None
    notes: str | None = None
    contact_name: str | None = None
    expire_date: datetime.datetime | None = None
    contact_email: str | None = None
    contact_phone: str | None = None
    contact_person: str | None = None
    expire_date_raw: str | None = None
    broker_company: int | None = None
    broker_rating: int | None = None
    posted_amount: float | None = None
    received_date: datetime.datetime | None = None
    bid_info: list[BidInfoSchema] | None = None
    order_number: str | None = None
    bid_link: str | None = None
    points: list[LoadPointSchema] = Field(default_factory=list)
    broker_notes: str | None = None
    map_url: str | None = None

    @field_validator("dims", mode="before")
    @classmethod
    def validate_dims(cls, value: object) -> object | None:
        if value is None:
            return None
        if isinstance(value, (list, tuple, dict)):
            return value
        if isinstance(value, str):
            try:
                import json

                return json.loads(value)
            except (TypeError, ValueError):
                return value
        return value

    @field_validator("posted_amount", mode="before")
    @classmethod
    def validate_posted_amount(cls, value: object) -> float | None:
        """posted_amount is stored as text in the DB (e.g. "$1,200.00");
        coerce to float and never raise on unexpected formats."""
        if value is None or isinstance(value, (int, float)):
            return value
        cleaned = re.sub(r"[^0-9.\-]", "", str(value).replace(",", ""))
        try:
            return float(cleaned) if cleaned else None
        except ValueError:
            return None

    @classmethod
    def from_load(
        cls,
        load: Load,
        *,
        bid_info: list[BidInfoSchema] | None = None,
    ) -> "LoadDetailSchema":
        coords = (
            load.pick_up_latitude,
            load.pick_up_longitude,
            load.deliver_to_latitude,
            load.deliver_to_longitude,
        )
        map_url = None
        if all(c is not None for c in coords):
            map_url = (
                "https://www.google.com/maps/dir/"
                f"{load.pick_up_latitude},{load.pick_up_longitude}/"
                f"{load.deliver_to_latitude},{load.deliver_to_longitude}"
            )

        return cls(
            id=load.id,
            pick_up_at=load.pick_up_at,
            pick_up_date_raw=load.pick_up_date_raw,
            deliver_to=load.deliver_to,
            delivery_date_raw=load.delivery_date_raw,
            miles=load.miles,
            pieces=load.pieces,
            weight=load.weight,
            dims=load.dims,
            stackable=load.stackable,
            hazardous=load.hazardous,
            load_type=load.load_type,
            fast_load=load.fast_load,
            dock_level=load.dock_level,
            suggested_truck=load.suggested_truck,
            notes=load.notes,
            contact_name=load.contact_name,
            expire_date=load.expire_date,
            contact_email=load.contact_email,
            contact_phone=load.contact_phone,
            contact_person=load.contact_person,
            expire_date_raw=load.expire_date_raw,
            broker_company=load.broker_company_id,
            broker_rating=load.broker_company.rating if load.broker_company else None,
            posted_amount=load.posted_amount,
            received_date=load.received_date,
            bid_info=bid_info,
            order_number=load.order_number,
            bid_link=load.bid_link,
            points=[LoadPointSchema.model_validate(p) for p in load.points],
            broker_notes=load.broker_company.notes if load.broker_company else None,
            map_url=map_url,
        )

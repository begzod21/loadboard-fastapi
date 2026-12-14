import os
import unittest

for key, value in {
    "DB_HOST": "localhost",
    "DB_PORT": "5432",
    "DB_USER": "test",
    "DB_PASSWORD": "test",
    "DB_NAME": "test",
    "REDIS_HOST": "localhost",
    "REDIS_PORT": "6379",
}.items():
    os.environ.setdefault(key, value)

from app.models.vehicle import Dock, Vehicle
from app.schemas.vehicle import VehicleSchema


class VehicleSchemaDockHeightTests(unittest.TestCase):
    def test_dock_height_joins_dock_names(self) -> None:
        vehicle = Vehicle(
            id=1,
            dock=[Dock(name="High"), Dock(name="Standard")],
        )

        schema = VehicleSchema.from_vehicle(vehicle)

        self.assertEqual(schema.dock_height, "High, Standard")

    def test_dock_height_is_none_without_named_docks(self) -> None:
        vehicle = Vehicle(id=1, dock=[])

        schema = VehicleSchema.from_vehicle(vehicle)

        self.assertIsNone(schema.dock_height)

    def test_has_favorite_defaults_to_false_and_accepts_query_value(self) -> None:
        vehicle = Vehicle(id=1)

        self.assertFalse(VehicleSchema.from_vehicle(vehicle).has_favorite)
        self.assertTrue(
            VehicleSchema.from_vehicle(vehicle, has_favorite=True).has_favorite
        )

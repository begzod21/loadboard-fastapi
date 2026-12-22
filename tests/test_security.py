import datetime
import os
import unittest
from unittest.mock import AsyncMock, Mock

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

from sqlalchemy import (
    Boolean,
    Column,
    Integer,
    MetaData,
    Table,
    create_engine,
    insert,
    select,
    true,
)

from app.core.security import CurrentUser
from app.filters.load import LoadFilter
from app.filters.vehicle import VehicleFilter
from app.models.vehicle import Vehicle
from app.services.load import LoadDetailService
from app.services.vehicle import VehicleListParams, VehicleListService


class CoverageSharedTeamFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        metadata = MetaData()
        self.vehicles = Table("owner_vehicle", metadata, Column("team_id", Integer))
        self.teams = Table(
            "user_team",
            metadata,
            Column("id", Integer),
            Column("user_id", Integer),
            Column("is_personal", Boolean),
        )
        self.users = Table("user_user", metadata, Column("id", Integer))
        self.user_teams = Table(
            "user_user_teams",
            metadata,
            Column("user_id", Integer),
            Column("team_id", Integer),
        )
        self.engine = create_engine("sqlite://")
        metadata.create_all(self.engine)

        with self.engine.begin() as connection:
            connection.execute(
                insert(self.users),
                [{"id": user_id} for user_id in range(1, 6)],
            )
            connection.execute(
                insert(self.teams),
                [
                    {"id": 7, "user_id": None, "is_personal": False},
                    {"id": 8, "user_id": None, "is_personal": False},
                    {"id": 101, "user_id": 2, "is_personal": True},
                    {"id": 102, "user_id": 3, "is_personal": True},
                    {"id": 103, "user_id": 4, "is_personal": True},
                    {"id": 104, "user_id": None, "is_personal": True},
                    {"id": 110, "user_id": 1, "is_personal": True},
                ],
            )
            connection.execute(
                insert(self.user_teams),
                [
                    {"user_id": 1, "team_id": 7},
                    {"user_id": 2, "team_id": 7},
                    {"user_id": 3, "team_id": 8},
                ],
            )
            connection.execute(
                insert(self.vehicles),
                [{"team_id": team_id} for team_id in [None, 7, 8, 101, 102, 103, 104, 110]],
            )

    def tearDown(self) -> None:
        self.engine.dispose()

    def visible_teams(
        self,
        user: CurrentUser,
        include_coverage_shared_teams: bool,
        only_my_teams: bool = False,
        only_my_vehicles: bool = False,
    ) -> set[int | None]:
        condition = user.get_vehicle_team_condition(
            include_unassigned=True,
            include_coverage_shared_teams=include_coverage_shared_teams,
            only_my_teams=only_my_teams,
            only_my_vehicles=only_my_vehicles,
        )
        with self.engine.connect() as connection:
            return set(connection.scalars(select(Vehicle.team_id).where(condition)).all())

    def test_permission_adds_personal_teams_shared_by_company_and_unassigned_users(self) -> None:
        user = CurrentUser(company_team_ids=[7], personal_team_id=110, user_id=1)

        self.assertEqual(
            self.visible_teams(user, include_coverage_shared_teams=True),
            {None, 7, 101, 103, 110},
        )

    def test_without_permission_only_shows_own_company_and_personal_teams(self) -> None:
        user = CurrentUser(company_team_ids=[7], personal_team_id=110, user_id=1)

        self.assertEqual(
            self.visible_teams(user, include_coverage_shared_teams=False),
            {None, 7, 110},
        )

    def test_permission_without_company_teams_includes_all_teams(self) -> None:
        user = CurrentUser(personal_team_id=103, user_id=4)

        self.assertEqual(
            self.visible_teams(user, include_coverage_shared_teams=True),
            {None, 7, 8, 101, 102, 103, 104, 110},
        )

    def test_user_without_teams_falls_back_to_company_teams_only(self) -> None:
        user = CurrentUser(user_id=5)

        self.assertEqual(
            self.visible_teams(user, include_coverage_shared_teams=False),
            {None, 7, 8},
        )

    def test_personal_team_filter_keeps_own_personal_team(self) -> None:
        user = CurrentUser(company_team_ids=[7], personal_team_id=110, user_id=1)
        condition = user.get_vehicle_team_condition(
            company_teams=["7"],
            personal_teams=["101"],
            include_unassigned=True,
        )

        with self.engine.connect() as connection:
            visible = set(connection.scalars(select(Vehicle.team_id).where(condition)).all())

        self.assertEqual(visible, {None, 7, 101, 110})

    def test_only_my_teams_excludes_personal_and_unassigned_vehicles(self) -> None:
        user = CurrentUser(company_team_ids=[7], personal_team_id=110, user_id=1)

        self.assertEqual(
            self.visible_teams(
                user,
                include_coverage_shared_teams=True,
                only_my_teams=True,
            ),
            {7},
        )

    def test_only_my_teams_without_company_teams_preserves_existing_scope(self) -> None:
        user = CurrentUser(personal_team_id=103, user_id=4)

        self.assertEqual(
            self.visible_teams(
                user,
                include_coverage_shared_teams=False,
                only_my_teams=True,
            ),
            {None, 7, 8, 103},
        )

    def test_only_my_vehicles_returns_only_personal_team_vehicles(self) -> None:
        user = CurrentUser(company_team_ids=[7], personal_team_id=110, user_id=1)

        self.assertEqual(
            self.visible_teams(
                user,
                include_coverage_shared_teams=False,
                only_my_vehicles=True,
            ),
            {110},
        )

    def test_only_my_vehicles_without_personal_team_returns_no_vehicles(self) -> None:
        user = CurrentUser(company_team_ids=[7], user_id=1)

        self.assertEqual(
            self.visible_teams(
                user,
                include_coverage_shared_teams=False,
                only_my_vehicles=True,
            ),
            set(),
        )


class VehicleListServiceTests(unittest.IsolatedAsyncioTestCase):
    def _compile(self, statement) -> str:
        return str(statement.compile(compile_kwargs={"literal_binds": True}))

    async def test_plain_list_folds_favorite_flag_into_the_page_query(self) -> None:
        user = CurrentUser(user_id=7)
        user.get_vehicle_team_condition = Mock(return_value=true())
        session = Mock()
        rows = Mock()
        rows.unique.return_value.all.return_value = [
            (Vehicle(id=12), 1, True, "#ff0000")
        ]
        session.execute = AsyncMock(return_value=rows)

        service = VehicleListService(session, user)
        count, results = await service._plain_list(
            VehicleFilter(),
            VehicleListParams(),
        )

        self.assertEqual(count, 1)
        self.assertTrue(results[0].has_favorite)
        self.assertEqual(results[0].favorite_color, "#ff0000")
        sql = self._compile(session.execute.await_args.args[0])
        self.assertIn("owner_vehiclefavorite.user_id = 7", sql)
        self.assertIn("owner_vehiclefavorite.vehicle_id = owner_vehicle.id", sql)

    async def test_plain_list_orders_selected_then_favorites_before_the_rest(self) -> None:
        user = CurrentUser(user_id=7)
        user.get_vehicle_team_condition = Mock(return_value=true())
        session = Mock()
        rows = Mock()
        rows.unique.return_value.all.return_value = []
        session.execute = AsyncMock(return_value=rows)
        session.scalar = AsyncMock(return_value=0)

        service = VehicleListService(session, user)
        await service._plain_list(
            VehicleFilter(),
            VehicleListParams(vehicle_ids=[5], show_only_selected=False),
        )

        sql = self._compile(session.execute.await_args.args[0])
        order_by = sql.split("ORDER BY", 1)[1]
        selected_pos = order_by.find("CASE WHEN")
        favorite_pos = order_by.find("owner_vehiclefavorite")
        self.assertNotEqual(selected_pos, -1)
        self.assertNotEqual(favorite_pos, -1)
        self.assertLess(selected_pos, favorite_pos)
        self.assertLess(favorite_pos, order_by.find("owner_vehicle.id DESC"))

    async def test_distance_list_orders_selected_then_favorites_then_bid_and_distance(self) -> None:
        user = Mock()
        user.user_id = 7
        user.get_vehicle_team_condition.return_value = true()
        service = VehicleListService(Mock(), user)
        service._materialise = AsyncMock(return_value=(0, []))

        await service._distance_list(
            40.0,
            -75.0,
            170,
            None,
            [],
            False,
            34,
            VehicleListParams(
                load_id=34, vehicle_ids=[5], show_only_selected=False
            ),
            pickup_date=None,
            filters=VehicleFilter(),
        )

        statement = service._materialise.await_args.args[0]
        sql = self._compile(statement)
        self.assertIn(
            "ORDER BY veh.is_selected_vehicle DESC, "
            "(veh.has_favorite AND coalesce(veh.sky_distance <= CASE WHEN "
            "(veh.favorite_miles_out > 0) THEN veh.favorite_miles_out ELSE 100.0 END, "
            "false)) DESC, veh.is_driver_bid_vehicle DESC, veh.sky_distance ASC",
            sql,
        )

    async def test_bid_distance_list_orders_favorites_before_requested_and_bid(self) -> None:
        user = Mock()
        user.user_id = 7
        user.get_vehicle_team_condition.return_value = true()
        service = VehicleListService(Mock(), user)
        service._materialise = AsyncMock(return_value=(0, []))

        await service._distance_list(
            40.0,
            -75.0,
            170,
            12,
            [],
            True,
            34,
            VehicleListParams(load_id=34, bid_id=646),
            pickup_date=None,
            filters=VehicleFilter(),
        )

        statement = service._materialise.await_args.args[0]
        sql = self._compile(statement)
        self.assertIn(
            "ORDER BY (veh.has_favorite AND coalesce(veh.sky_distance <= CASE WHEN "
            "(veh.favorite_miles_out > 0) THEN veh.favorite_miles_out ELSE 100.0 END, "
            "false)) DESC, veh.is_requested_vehicle DESC, veh.is_driver_bid_vehicle DESC, "
            "veh.sky_distance ASC",
            sql,
        )

    async def test_favorite_flag_is_false_without_a_current_user(self) -> None:
        service = VehicleListService(Mock(), CurrentUser())

        sql = self._compile(select(service._favorite_exists()))

        self.assertNotIn("owner_vehiclefavorite", sql)

    async def test_plain_load_list_excludes_vehicles_with_a_planned_date_for_asap(self) -> None:
        user = Mock()
        user.user_id = None
        user.get_vehicle_team_condition.return_value = true()
        session = Mock()
        rows = Mock()
        rows.unique.return_value.all.return_value = []
        session.execute = AsyncMock(return_value=rows)
        session.scalar = AsyncMock(return_value=0)

        service = VehicleListService(session, user)
        await service._plain_list(
            VehicleFilter(),
            VehicleListParams(load_id=34),
        )

        statement = session.execute.await_args.args[0]
        sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("planned_date_time IS NULL", sql)

    async def test_distance_load_list_excludes_planned_location_for_asap(self) -> None:
        user = Mock()
        user.user_id = None
        user.get_vehicle_team_condition.return_value = true()
        service = VehicleListService(Mock(), user)
        service._materialise = AsyncMock(return_value=(0, []))

        await service._distance_list(
            40.0,
            -75.0,
            170,
            None,
            [],
            False,
            34,
            VehicleListParams(load_id=34),
            pickup_date=None,
            filters=VehicleFilter(),
        )

        statement = service._materialise.await_args.args[0]
        sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("planned_date_time IS NULL", sql)

    async def test_bid_distance_list_includes_planned_locations(self) -> None:
        user = Mock()
        user.user_id = None
        user.get_vehicle_team_condition.return_value = true()
        service = VehicleListService(Mock(), user)
        service._materialise = AsyncMock(return_value=(0, []))

        await service._distance_list(
            40.0,
            -75.0,
            170,
            12,
            [],
            True,
            34,
            VehicleListParams(load_id=34, bid_id=646),
            pickup_date=None,
            filters=VehicleFilter(),
        )

        statement = service._materialise.await_args.args[0]
        sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("'planned' AS location_type", sql)
        self.assertIn("is_planned_location_active IS true", sql)
        self.assertIn("planned_date_time IS NULL", sql)

    async def test_driver_bid_vehicle_ids_uses_requested_team_scope(self) -> None:
        user = Mock()
        user.get_vehicle_team_condition.return_value = true()
        session = Mock()
        scalar_result = Mock()
        scalar_result.all.return_value = [12, None]
        session.scalars = AsyncMock(return_value=scalar_result)

        service = VehicleListService(session, user)
        vehicle_ids = await service._driver_bid_vehicle_ids(
            34,
            only_my_teams=True,
            only_my_vehicles=False,
        )

        self.assertEqual(vehicle_ids, [12])
        user.get_vehicle_team_condition.assert_called_once_with(
            company_teams=None,
            personal_teams=None,
            include_unassigned=True,
            only_my_teams=True,
            only_my_vehicles=False,
        )


class LoadDetailInfoTeamFilterTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_info_counts_only_matching_vehicles_in_radius(self) -> None:
        load = Mock(
            id=34,
            pick_up_latitude=40.0,
            pick_up_longitude=-75.0,
            vehicle_type="Small Straight",
            weight=10000,
        )
        matching_vehicle = Mock(
            id=12,
            is_current_location_active=True,
            is_planned_location_active=True,
            latitude=40.1,
            longitude=-75.0,
            planned_latitude=40.2,
            planned_longitude=-75.0,
            planned_address="planned location",
            planned_date_time=None,
            payload_lbs=12000,
            all_type_names=["Small Straight"],
        )
        wrong_type_vehicle = Mock(
            id=13,
            is_current_location_active=True,
            is_planned_location_active=False,
            latitude=40.1,
            longitude=-75.0,
            planned_latitude=None,
            planned_longitude=None,
            planned_address=None,
            planned_date_time=None,
            payload_lbs=12000,
            all_type_names=["Large Straight"],
        )
        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = [
            (matching_vehicle, True, 100, "#ff0000"),
            (wrong_type_vehicle, False, None, None),
        ]
        session.execute = AsyncMock(return_value=vehicle_result)

        user = Mock()
        user.get_vehicle_team_condition.return_value = true()
        service = LoadDetailService(session, user, tenant=None)

        info = await service.get_info(
            34,
            LoadFilter(radius=170, has_matching_vehicles=True),
        )

        self.assertIsNotNone(info)
        self.assertEqual(info.nearest_vehicles_count, 2)
        self.assertEqual(info.nearest_vehicles_count_by_type, 2)
        self.assertTrue(info.has_favorite)

    async def test_get_info_counts_only_active_vehicle_locations(self) -> None:
        load = Mock(id=34, pick_up_latitude=40.0, pick_up_longitude=-75.0, weight=0)
        planned_only_vehicle = Mock(
            id=12,
            is_current_location_active=False,
            is_planned_location_active=True,
            latitude=40.1,
            longitude=-75.0,
            planned_latitude=40.2,
            planned_longitude=-75.0,
            planned_address="planned location",
            planned_date_time=None,
            payload_lbs=12000,
            all_type_names=["Small Straight"],
        )
        current_only_vehicle = Mock(
            id=14,
            is_current_location_active=True,
            is_planned_location_active=False,
            latitude=40.1,
            longitude=-75.0,
            planned_latitude=40.2,
            planned_longitude=-75.0,
            planned_address="planned location",
            planned_date_time=None,
            payload_lbs=12000,
            all_type_names=["Small Straight"],
        )
        inactive_vehicle = Mock(
            id=15,
            is_current_location_active=False,
            is_planned_location_active=False,
            latitude=40.1,
            longitude=-75.0,
            planned_latitude=40.2,
            planned_longitude=-75.0,
            planned_address="planned location",
            planned_date_time=None,
            payload_lbs=12000,
            all_type_names=["Small Straight"],
        )
        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = [
            (planned_only_vehicle, False, None, None),
            (current_only_vehicle, False, None, None),
            (inactive_vehicle, True, 100, "#ff0000"),
        ]
        session.execute = AsyncMock(return_value=vehicle_result)

        user = Mock()
        user.get_vehicle_team_condition.return_value = true()
        service = LoadDetailService(session, user, tenant=None)

        info = await service.get_info(34, LoadFilter(radius=170))

        self.assertIsNotNone(info)
        self.assertEqual(info.nearest_vehicles_count, 2)
        self.assertFalse(info.has_favorite)

    async def test_get_info_favorite_flag_is_scoped_to_the_current_user(self) -> None:
        load = Mock(
            id=34,
            pick_up_latitude=40.0,
            pick_up_longitude=-75.0,
            vehicle_type=None,
            weight=0,
        )
        vehicle = Mock(
            id=12,
            is_current_location_active=True,
            is_planned_location_active=False,
            latitude=40.1,
            longitude=-75.0,
            planned_latitude=None,
            planned_longitude=None,
            planned_address=None,
            planned_date_time=None,
            payload_lbs=None,
            all_type_names=[],
        )
        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = [
            (vehicle, True, 100, "#ff0000")
        ]
        session.execute = AsyncMock(return_value=vehicle_result)

        service = LoadDetailService(session, CurrentUser(user_id=7), tenant=None)
        info = await service.get_info(34, LoadFilter(radius=170))

        self.assertIsNotNone(info)
        self.assertTrue(info.has_favorite)
        self.assertEqual(info.favorite_color, "#ff0000")
        sql = str(
            session.execute.await_args.args[0].compile(
                compile_kwargs={"literal_binds": True}
            )
        )
        self.assertIn("owner_vehiclefavorite.user_id = 7", sql)
        self.assertIn("owner_vehiclefavorite.vehicle_id = owner_vehicle.id", sql)

    async def test_get_info_applies_vehicle_type_filter_to_type_and_types(self) -> None:
        load = Mock(
            id=34,
            pick_up_latitude=40.0,
            pick_up_longitude=-75.0,
            vehicle_type="Small Straight",
            weight=10000,
        )
        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = []
        session.execute = AsyncMock(return_value=vehicle_result)

        user = Mock()
        user.user_id = None
        user.get_vehicle_team_condition.return_value = true()
        service = LoadDetailService(session, user, tenant=None)

        await service.get_info(
            34,
            LoadFilter(
                vehicle_type="Small Straight,Large Straight",
                radius=170,
                has_matching_vehicles=True,
            ),
        )

        vehicle_query = session.execute.await_args.args[0]
        sql = str(vehicle_query.compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("SMALL STRAIGHT", sql)
        self.assertNotIn("LARGE STRAIGHT", sql)
        self.assertIn("owner_vehicle_types", sql)
        self.assertIn("owner_vehicle.type_id", sql)
        self.assertIn("payload_lbs >= 10000", sql)

    async def test_get_info_applies_vehicle_list_team_scope_and_type_filters(self) -> None:
        load = Mock(
            id=34,
            pick_up_latitude=40.0,
            pick_up_longitude=-75.0,
            vehicle_type="Small Straight",
            weight=10000,
        )
        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = []
        session.execute = AsyncMock(return_value=vehicle_result)

        user = Mock()
        user.get_vehicle_team_condition.return_value = true()
        service = LoadDetailService(session, user, tenant=None)
        filters = LoadFilter(
            vehicle_type="Small Straight,Large Straight",
            vehicle_types="Small Straight,Large Straight",
            radius=170,
            has_matching_vehicles=True,
            company_teams=["7"],
            personal_teams=["101"],
        )

        await service.get_info(
            34,
            filters,
            only_my_teams=True,
            only_my_vehicles=True,
        )

        user.get_vehicle_team_condition.assert_called_once_with(
            company_teams=["7"],
            personal_teams=["101"],
            include_unassigned=True,
            only_my_teams=True,
            only_my_vehicles=True,
        )

    async def test_get_info_without_has_matching_counts_all_vehicles_and_uses_load_type_for_by_type(self) -> None:
        load = Mock(
            id=34,
            pick_up_latitude=40.0,
            pick_up_longitude=-75.0,
            vehicle_type="Small Straight",
            weight=10000,
        )

        def vehicle(vehicle_id: int, vehicle_type: str) -> Mock:
            return Mock(
                id=vehicle_id,
                is_current_location_active=True,
                is_planned_location_active=False,
                latitude=40.1,
                longitude=-75.0,
                planned_latitude=None,
                planned_longitude=None,
                planned_address=None,
                planned_date_time=None,
                payload_lbs=12000,
                all_type_names=[vehicle_type],
            )

        selected_large = vehicle(172, "Large Straight")
        selected_small = vehicle(38, "Small Straight")
        other_flatbed = vehicle(39, "Flatbed")

        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = [
            (selected_large, False, None, None),
            (selected_small, False, None, None),
            (other_flatbed, False, None, None),
        ]
        session.execute = AsyncMock(return_value=vehicle_result)

        user = Mock()
        user.user_id = None
        user.get_vehicle_team_condition.return_value = true()
        service = LoadDetailService(session, user, tenant=None)

        info = await service.get_info(
            34,
            LoadFilter(
                vehicle_type="Small Straight,Large Straight",
                vehicle_ids="172,38",
                vehicle_radius=250,
            ),
        )

        self.assertIsNotNone(info)
        self.assertEqual(info.nearest_vehicles_count, 3)
        self.assertEqual(info.nearest_vehicles_count_by_type, 1)
        sql = str(
            session.execute.await_args.args[0].compile(
                compile_kwargs={"literal_binds": True}
            )
        )
        self.assertNotIn("owner_vehicle_types", sql)

    async def test_get_info_without_has_matching_keeps_selected_vehicle_of_different_type(self) -> None:
        load = Mock(
            id=34,
            pick_up_latitude=40.0,
            pick_up_longitude=-75.0,
            vehicle_type="Small Straight",
            weight=10000,
        )
        selected_large = Mock(
            id=172,
            is_current_location_active=True,
            is_planned_location_active=False,
            latitude=40.1,
            longitude=-75.0,
            planned_latitude=None,
            planned_longitude=None,
            planned_address=None,
            planned_date_time=None,
            payload_lbs=12000,
            all_type_names=["Large Straight"],
        )
        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = [
            (selected_large, False, None, None)
        ]
        session.execute = AsyncMock(return_value=vehicle_result)

        user = Mock()
        user.get_vehicle_team_condition.return_value = true()
        service = LoadDetailService(session, user, tenant=None)

        info = await service.get_info(
            34,
            LoadFilter(
                vehicle_type="Small Straight",
                vehicle_ids="172",
                vehicle_radius=250,
            ),
        )

        self.assertIsNotNone(info)
        self.assertEqual(info.nearest_vehicles_count, 1)
        self.assertEqual(info.nearest_vehicles_count_by_type, 0)

    async def test_get_info_with_has_matching_matches_vehicles_to_load_type(self) -> None:
        load = Mock(
            id=34,
            pick_up_latitude=40.0,
            pick_up_longitude=-75.0,
            vehicle_type="Large Straight",
            weight=10000,
        )
        selected_large = Mock(
            id=199,
            is_current_location_active=True,
            is_planned_location_active=False,
            latitude=40.1,
            longitude=-75.0,
            planned_latitude=None,
            planned_longitude=None,
            planned_address=None,
            planned_date_time=None,
            payload_lbs=12000,
            all_type_names=["Large Straight"],
        )
        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = [
            (selected_large, False, None, None)
        ]
        session.execute = AsyncMock(return_value=vehicle_result)

        user = Mock()
        user.user_id = None
        user.get_vehicle_team_condition.return_value = true()
        service = LoadDetailService(session, user, tenant=None)

        info = await service.get_info(
            34,
            LoadFilter(
                vehicle_type="Cargo Van,Small Straight,Large Straight",
                vehicle_ids="199",
                vehicle_radius=100,
                has_matching_vehicles=True,
            ),
        )

        self.assertIsNotNone(info)
        self.assertEqual(info.nearest_vehicles_count, 1)
        self.assertEqual(info.nearest_vehicles_count_by_type, 1)

    async def test_get_info_with_has_matching_checks_vehicles_against_load_type(self) -> None:
        load = Mock(
            id=34,
            pick_up_latitude=40.0,
            pick_up_longitude=-75.0,
            vehicle_type="Small Straight",
            weight=10000,
        )
        selected_large = Mock(
            id=199,
            is_current_location_active=True,
            is_planned_location_active=False,
            latitude=40.1,
            longitude=-75.0,
            planned_latitude=None,
            planned_longitude=None,
            planned_address=None,
            planned_date_time=None,
            payload_lbs=12000,
            all_type_names=["Large Straight"],
        )
        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = [
            (selected_large, False, None, None)
        ]
        session.execute = AsyncMock(return_value=vehicle_result)

        user = Mock()
        user.user_id = None
        user.get_vehicle_team_condition.return_value = true()
        service = LoadDetailService(session, user, tenant=None)

        info = await service.get_info(
            34,
            LoadFilter(
                vehicle_type="Cargo Van,Small Straight,Large Straight",
                vehicle_ids="199",
                vehicle_radius=100,
                has_matching_vehicles=True,
            ),
        )

        self.assertIsNone(info)

    async def test_get_info_with_has_matching_rejects_selected_vehicle_if_not_matching(self) -> None:
        load = Mock(
            id=34,
            pick_up_latitude=40.0,
            pick_up_longitude=-75.0,
            vehicle_type="Small Straight",
            weight=10000,
        )
        selected_flatbed = Mock(
            id=172,
            is_current_location_active=True,
            is_planned_location_active=False,
            latitude=40.1,
            longitude=-75.0,
            planned_latitude=None,
            planned_longitude=None,
            planned_address=None,
            planned_date_time=None,
            payload_lbs=5000,
            all_type_names=["Flatbed"],
        )
        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = [
            (selected_flatbed, False, None, None)
        ]
        session.execute = AsyncMock(return_value=vehicle_result)

        user = Mock()
        user.get_vehicle_team_condition.return_value = true()
        service = LoadDetailService(session, user, tenant=None)

        info = await service.get_info(
            34,
            LoadFilter(
                vehicle_type="Small Straight",
                vehicle_ids="172",
                vehicle_radius=250,
                has_matching_vehicles=True,
            ),
        )

        self.assertIsNone(info)

    async def test_get_info_with_vehicle_ids_returns_404_when_selected_not_found(self) -> None:
        load = Mock(
            id=34,
            pick_up_latitude=40.0,
            pick_up_longitude=-75.0,
            vehicle_type="Small Straight",
            weight=10000,
        )
        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = []
        session.execute = AsyncMock(return_value=vehicle_result)

        user = Mock()
        user.user_id = None
        user.get_vehicle_team_condition.return_value = true()
        service = LoadDetailService(session, user, tenant=None)

        info = await service.get_info(
            34,
            LoadFilter(vehicle_ids="172,38", vehicle_radius=250),
        )

        self.assertIsNone(info)

    async def test_get_info_with_vehicle_ids_404s_when_only_other_vehicles_match(self) -> None:
        load = Mock(
            id=34,
            pick_up_latitude=40.0,
            pick_up_longitude=-75.0,
            vehicle_type="Small Straight",
            weight=10000,
        )

        def vehicle(vehicle_id: int, vehicle_type: str) -> Mock:
            return Mock(
                id=vehicle_id,
                is_current_location_active=True,
                is_planned_location_active=False,
                latitude=40.1,
                longitude=-75.0,
                planned_latitude=None,
                planned_longitude=None,
                planned_address=None,
                planned_date_time=None,
                payload_lbs=12000,
                all_type_names=[vehicle_type],
            )

        selected_flatbed = vehicle(199, "Flatbed")
        other_matching = vehicle(50, "Small Straight")

        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = [
            (selected_flatbed, False, None, None),
            (other_matching, False, None, None),
        ]
        session.execute = AsyncMock(return_value=vehicle_result)

        user = Mock()
        user.get_vehicle_team_condition.return_value = true()
        service = LoadDetailService(session, user, tenant=None)

        info = await service.get_info(
            34,
            LoadFilter(
                vehicle_type="Small Straight",
                vehicle_ids="199",
                vehicle_radius=100,
                has_matching_vehicles=True,
            ),
        )

        self.assertIsNone(info)

    async def test_get_info_checks_planned_date_against_load_pickup(self) -> None:
        async def get_info(
            planned_date_time: datetime.datetime | None,
            pick_up_date: datetime.datetime | None,
        ):
            load = Mock(
                id=34,
                pick_up_latitude=40.0,
                pick_up_longitude=-75.0,
                pick_up_date=pick_up_date,
                vehicle_type="Small Straight",
                weight=10000,
            )
            vehicle = Mock(
                id=12,
                is_current_location_active=False,
                is_planned_location_active=True,
                latitude=None,
                longitude=None,
                planned_latitude=40.0,
                planned_longitude=-75.0,
                planned_address="planned location",
                planned_date_time=planned_date_time,
                payload_lbs=12000,
                all_type_names=["Small Straight"],
            )
            session = Mock()
            session.scalar = AsyncMock(return_value=load)
            vehicle_result = Mock()
            vehicle_result.unique.return_value.all.return_value = [
                (vehicle, False, None, None)
            ]
            session.execute = AsyncMock(return_value=vehicle_result)

            user = Mock()
            user.get_vehicle_team_condition.return_value = true()
            service = LoadDetailService(session, user, tenant=None)
            return await service.get_info(
                34,
                LoadFilter(radius=170, has_matching_vehicles=True),
            )

        pickup = datetime.datetime(2025, 1, 10, 12)
        planned_before_pickup = datetime.datetime(2025, 1, 10, 11)

        self.assertIsNone(
            await get_info(
                planned_date_time=datetime.datetime(2025, 1, 10, 13),
                pick_up_date=pickup,
            )
        )
        self.assertEqual(
            (await get_info(planned_before_pickup, pickup)).nearest_vehicles_count,
            1,
        )
        self.assertEqual(
            (await get_info(planned_date_time=None, pick_up_date=pickup)).nearest_vehicles_count,
            1,
        )
        self.assertIsNone(
            await get_info(
                planned_date_time=datetime.datetime(2025, 1, 10, 13),
                pick_up_date=None,
            )
        )


class LoadDetailInfoFavoriteWithoutFiltersTests(unittest.IsolatedAsyncioTestCase):
    def _load(self, *, latitude: float = 40.0) -> Mock:
        return Mock(
            id=34,
            pick_up_latitude=latitude,
            pick_up_longitude=-75.0,
            pick_up_date=None,
            vehicle_type="Small Straight",
            weight=10000,
            miles_out=7,
            nearest_vehicles_count=3,
        )

    def _vehicle(
        self,
        *,
        latitude: float = 40.01,
        vehicle_type: str = "Small Straight",
        payload_lbs: int | None = 12000,
        miles_out: int | None = 100,
        color: str | None = None,
    ) -> Mock:
        return Mock(
            is_current_location_active=True,
            latitude=latitude,
            longitude=-75.0,
            is_planned_location_active=False,
            planned_latitude=None,
            planned_longitude=None,
            planned_address=None,
            planned_date_time=None,
            payload_lbs=payload_lbs,
            all_type_names=[vehicle_type],
            miles_out=miles_out,
            color=color,
        )

    def _service(self, load: Mock, favorites: list[Mock]) -> LoadDetailService:
        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        favorite_result = Mock()
        favorite_result.unique.return_value.all.return_value = [
            (vehicle, vehicle.miles_out, vehicle.color) for vehicle in favorites
        ]
        session.execute = AsyncMock(return_value=favorite_result)
        return LoadDetailService(session, CurrentUser(user_id=7), tenant=None)

    async def test_get_info_without_filters_returns_favorite_fields(self) -> None:
        service = self._service(self._load(), [self._vehicle()])

        info = await service.get_info(34, LoadFilter())

        self.assertIsNotNone(info)
        self.assertIn("has_favorite", info.model_dump())
        self.assertTrue(info.has_favorite)
        self.assertEqual(info.miles_out, 7)
        self.assertEqual(info.nearest_vehicles_count, 3)

    async def test_get_info_without_filters_ignores_favorite_too_far_or_incompatible(self) -> None:
        far_or_incompatible = [
            self._vehicle(latitude=35.0),
            self._vehicle(vehicle_type="Flatbed"),
            self._vehicle(payload_lbs=5000),
        ]
        service = self._service(self._load(), far_or_incompatible)

        info = await service.get_info(34, LoadFilter())

        self.assertIsNotNone(info)
        self.assertFalse(info.has_favorite)

    async def test_get_info_without_filters_favorite_counts_only_within_100_miles(self) -> None:
        near = self._vehicle(latitude=41.2)
        far = self._vehicle(latitude=41.6)

        near_info = await self._service(self._load(), [near]).get_info(
            34, LoadFilter()
        )
        far_info = await self._service(self._load(), [far]).get_info(
            34, LoadFilter()
        )

        self.assertTrue(near_info.has_favorite)
        self.assertFalse(far_info.has_favorite)

    async def test_get_info_with_radius_favorite_counts_only_within_100_miles(self) -> None:
        load = Mock(
            id=34,
            pick_up_latitude=40.0,
            pick_up_longitude=-75.0,
            vehicle_type=None,
            weight=0,
        )
        far_vehicle = Mock(
            id=12,
            is_current_location_active=True,
            is_planned_location_active=False,
            latitude=41.6,
            longitude=-75.0,
            planned_latitude=None,
            planned_longitude=None,
            planned_address=None,
            planned_date_time=None,
            payload_lbs=None,
            all_type_names=[],
        )
        session = Mock()
        session.scalar = AsyncMock(return_value=load)
        vehicle_result = Mock()
        vehicle_result.unique.return_value.all.return_value = [
            (far_vehicle, True, 100, "#ff0000")
        ]
        session.execute = AsyncMock(return_value=vehicle_result)

        service = LoadDetailService(session, CurrentUser(user_id=7), tenant=None)
        info = await service.get_info(34, LoadFilter(radius=300))

        self.assertIsNotNone(info)
        self.assertEqual(info.nearest_vehicles_count, 1)
        self.assertFalse(info.has_favorite)

    async def test_get_info_without_filters_uses_favorite_miles_out_as_radius_and_returns_color(
        self,
    ) -> None:
        far_but_within_favorite_limit = self._vehicle(
            latitude=41.6, miles_out=200, color="#00ff00"
        )

        info = await self._service(
            self._load(), [far_but_within_favorite_limit]
        ).get_info(34, LoadFilter())

        self.assertIsNotNone(info)
        self.assertTrue(info.has_favorite)
        self.assertEqual(info.favorite_color, "#00ff00")

    async def test_get_info_without_filters_falls_back_to_100_miles_for_invalid_miles_out(
        self,
    ) -> None:
        far_vehicle = self._vehicle(latitude=41.6, miles_out=0)

        info = await self._service(self._load(), [far_vehicle]).get_info(
            34, LoadFilter()
        )

        self.assertIsNotNone(info)
        self.assertFalse(info.has_favorite)
        self.assertIsNone(info.favorite_color)

    async def test_get_info_without_filters_is_false_when_user_has_no_favorites(self) -> None:
        service = self._service(self._load(), [])

        info = await service.get_info(34, LoadFilter())

        self.assertIsNotNone(info)
        self.assertIn("has_favorite", info.model_dump())
        self.assertFalse(info.has_favorite)


if __name__ == "__main__":
    unittest.main()

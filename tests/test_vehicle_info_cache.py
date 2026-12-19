import unittest
from unittest.mock import MagicMock

from psa_car_controller.psa.connected_car_api.rest import ApiException
from psa_car_controller.psacc.application.psa_client import PSAClient


class TestVehicleInfoCache(unittest.TestCase):
    def test_failed_fetch_keeps_last_status(self):
        old_status = object()
        car = MagicMock(status=old_status)
        client = MagicMock()
        client.vehicles_list.get_car_by_vin.return_value = car
        client.api.return_value.get_vehicle_status.side_effect = ApiException(status=401)

        assert PSAClient.get_vehicle_info(client, "VIN") is None
        assert car.status is old_status
        assert PSAClient.get_vehicle_info(client, "VIN", cache=True) is old_status


if __name__ == '__main__':
    unittest.main()

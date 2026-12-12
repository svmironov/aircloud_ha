import asyncio
import unittest
from unittest.mock import AsyncMock

from tests import ha_boundary  # noqa: F401 -- install only absent HA import types
from custom_components.air_cloud import api as api_module
from custom_components.air_cloud import binary_sensor as binary_sensor_module

FAMILY_ID = 7
DEVICE = {
    "id": 123,
    "name": "Living room",
    "vendorThingId": "vendor-123",
    "iduFrostWash": True,
    "iduFrostWashStatus": {"active": False},
}


class FrostWashBinarySensorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.api = api_module.AirCloudApi("user@example.com", "secret")
        self.addAsyncCleanup(self.api.close_session)
        self.api.load_climate_data = AsyncMock(return_value=[dict(DEVICE)])
        self.sensor = binary_sensor_module.AirCloudFrostWashBinarySensor(
            self.api, dict(DEVICE), FAMILY_ID
        )

    def _fill_cache(self, active: bool, age: float = 0.0):
        self.api._device_cache[DEVICE["id"]] = {
            **DEVICE, "iduFrostWashStatus": {"active": active}
        }
        self.api._device_family[DEVICE["id"]] = FAMILY_ID
        self.api._update_timestamps[FAMILY_ID] = asyncio.get_running_loop().time() - age

    async def test_update_reads_fresh_cache_without_cloud_fetch(self):
        self._fill_cache(active=True)

        await self.sensor.async_update()

        self.assertTrue(self.sensor._attr_is_on)
        self.api.load_climate_data.assert_not_awaited()

    async def test_update_fetches_from_cloud_when_cache_is_stale(self):
        self._fill_cache(active=True, age=binary_sensor_module.CACHE_MAX_AGE + 1)

        await self.sensor.async_update()

        self.api.load_climate_data.assert_awaited_once_with(FAMILY_ID)
        self.assertFalse(self.sensor._attr_is_on)

    async def test_update_fetches_from_cloud_when_never_loaded(self):
        await self.sensor.async_update()

        self.api.load_climate_data.assert_awaited_once_with(FAMILY_ID)


if __name__ == "__main__":
    unittest.main()

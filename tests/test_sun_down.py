"""Solar elevation test: sun_down is True only when the sun is below the horizon all through."""

from datetime import UTC, datetime

import pytest

from ha_spark.energy.slot_measurements import sun_down

LONDON = (51.5, 0.0)


@pytest.mark.parametrize(("when", "expected"), [
    (datetime(2026, 12, 18, 7, 0, tzinfo=UTC), True),
    (datetime(2026, 12, 18, 8, 0, tzinfo=UTC), False),
    (datetime(2026, 12, 18, 12, 0, tzinfo=UTC), False),
    (datetime(2026, 12, 18, 15, 30, tzinfo=UTC), False),
    (datetime(2026, 12, 18, 16, 30, tzinfo=UTC), True),
])
def test_london_winter_day_follows_sunrise_and_sunset(when, expected):
    assert sun_down(when, *LONDON) is expected


def test_london_midsummer_noon_is_daylight():
    assert sun_down(datetime(2026, 6, 21, 12, 0, tzinfo=UTC), *LONDON) is False


def test_southern_hemisphere_daylight_is_not_mirrored():
    # Sydney solar noon is about 02:00 UTC in December; 16:00 UTC is 02:00 local.
    assert sun_down(datetime(2026, 12, 18, 2, 0, tzinfo=UTC), -33.87, 151.2) is False
    assert sun_down(datetime(2026, 12, 18, 16, 0, tzinfo=UTC), -33.87, 151.2) is True


def test_far_east_longitude_uses_local_solar_time():
    # Tokyo solar noon is about 03:00 UTC; 15:00 UTC is local midnight.
    assert sun_down(datetime(2026, 12, 18, 3, 0, tzinfo=UTC), 35.68, 139.69) is False
    assert sun_down(datetime(2026, 12, 18, 15, 0, tzinfo=UTC), 35.68, 139.69) is True


def test_polar_night_and_midnight_sun():
    assert sun_down(datetime(2026, 12, 18, 12, 0, tzinfo=UTC), 78.2, 15.6) is True
    assert sun_down(datetime(2026, 6, 21, 0, 0, tzinfo=UTC), 78.2, 15.6) is False


@pytest.mark.parametrize("coordinates", [
    (float("nan"), 0.0), (51.5, float("nan")), (float("inf"), 0.0), (91.0, 0.0), (0.0, 181.0),
])
def test_invalid_coordinates_are_never_night(coordinates):
    assert sun_down(datetime(2026, 12, 18, 3, 0, tzinfo=UTC), *coordinates) is False

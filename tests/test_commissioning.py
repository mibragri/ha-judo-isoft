"""Tests for the commissioning date the user can set."""

from datetime import date

from custom_components.judo import commissioning


def test_stored_date_is_read_back():
    """A stored ISO date is parsed."""
    assert commissioning.parse_date("2024-03-01") == date(2024, 3, 1)


def test_missing_or_unusable_date_means_not_set():
    """Anything that is not an ISO date means no date."""
    for value in (None, "", "01.03.2024", 20240301):
        assert commissioning.parse_date(value) is None


def test_days_in_service_count_from_the_commissioning_date():
    """Days are counted from the commissioning date."""
    assert commissioning.days_in_service(date(2024, 3, 1), date(2024, 3, 1)) == 0
    assert commissioning.days_in_service(date(2024, 3, 1), date(2025, 3, 1)) == 365


def test_a_date_in_the_future_gives_no_value():
    """A future date gives no value."""
    assert commissioning.days_in_service(date(2030, 1, 1), date(2026, 10, 12)) is None

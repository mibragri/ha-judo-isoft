"""Tests for counter plausibility and the daily consumption (no Home Assistant needed)."""

from custom_components.judo import daily

RATE = 6000 / 3600  # 6 m³/h in litres per second
STEP = 300.0  # one scan interval


def run(readings, ledger=None):
    """Feed (day, counter) readings five minutes apart; return (counter, meter)."""
    counter, meter = ledger or (None, None)
    at = counter.at if counter is not None and counter.at is not None else 0.0
    for day, total_l in readings:
        at += STEP
        counter = daily.check(counter, total_l, at, RATE)
        meter = daily.advance(meter, day, counter.value)
    return counter, meter


def litres(readings, ledger=None):
    """Litres counted today after the readings."""
    return run(readings, ledger)[1].litres


# --- plausibility of a single counter (J1) ---------------------------------


def test_first_reading_is_accepted():
    """Without earlier state there is nothing to compare with."""
    assert daily.check(None, 5000, 0.0, RATE) == daily.Counter(5000, 0.0)


def test_plausible_rise_is_published():
    """A rise the flow can explain is accepted at once."""
    counter = daily.check(daily.Counter(5000, 0.0), 5400, 300.0, RATE)
    assert counter == daily.Counter(5400, 300.0)


def test_unchanged_reading_keeps_the_time_of_the_last_change():
    """The allowance grows with the time since the counter last moved."""
    counter = daily.check(daily.Counter(5000, 0.0), 5000, 300.0, RATE)
    assert counter == daily.Counter(5000, 0.0)


def test_single_drop_is_held_back():
    """One reading of 0 must not reach the statistics."""
    counter = daily.check(daily.Counter(202203339, 0.0), 0, 300.0, RATE)
    assert counter.value == 202203339
    assert counter.pending == 0


def test_drop_confirmed_by_the_next_reading_is_a_restart():
    """Two consecutive low readings that fit together mean the counter restarted."""
    counter = daily.check(daily.Counter(1150, 0.0), 3, 300.0, RATE)
    counter = daily.check(counter, 5, 600.0, RATE)
    assert counter == daily.Counter(5, 600.0)


def test_implausible_rise_is_held_back():
    """More than 6 m³/h over the elapsed time is a bad read."""
    counter = daily.check(daily.Counter(202203339, 0.0), 0xFFFFFFFF, 300.0, RATE)
    assert counter.value == 202203339
    assert counter.pending == 0xFFFFFFFF


def test_bad_read_followed_by_a_good_one_is_forgotten():
    """The next plausible reading wins and clears the pending one."""
    counter = daily.check(daily.Counter(202203339, 0.0), 0xFFFFFFFF, 300.0, RATE)
    counter = daily.check(counter, 202203345, 600.0, RATE)
    assert counter == daily.Counter(202203345, 600.0)


def test_unchanged_reading_after_a_bad_read_clears_it():
    """A pending reading is dropped when the counter reads its old value again."""
    counter = daily.check(daily.Counter(5000, 0.0), 0, 300.0, RATE)
    assert daily.check(counter, 5000, 600.0, RATE) == daily.Counter(5000, 0.0)


def test_jump_confirmed_by_the_next_reading_is_accepted():
    """A real jump (e.g. a replaced module) is accepted after two reads."""
    counter = daily.check(daily.Counter(1000, 0.0), 9_000_000, 300.0, RATE)
    counter = daily.check(counter, 9_000_010, 600.0, RATE)
    assert counter == daily.Counter(9_000_010, 600.0)


def test_two_unrelated_bad_reads_are_not_a_confirmation():
    """Garbage followed by different garbage stays unpublished."""
    counter = daily.check(daily.Counter(1000, 0.0), 0xFFFFFFFF, 300.0, RATE)
    counter = daily.check(counter, 0, 600.0, RATE)
    assert counter.value == 1000
    assert counter.pending == 0


def test_long_gap_allows_a_larger_rise():
    """After an hour without contact up to 6 m³ is plausible."""
    counter = daily.check(daily.Counter(1000, 0.0), 6900, 3600.0, RATE)
    assert counter.value == 6900


def test_unknown_time_of_last_change_allows_only_the_minimum_window():
    """A counter restored without a time accepts only the minimum allowance."""
    allowance = int(RATE * daily.MIN_WINDOW_S)
    assert daily.check(daily.Counter(0, None), allowance, 9e9, RATE).value == allowance
    assert daily.check(daily.Counter(0, None), allowance + 1, 9e9, RATE).value == 0


def test_counter_round_trips_through_storage():
    """Stored counters come back unchanged, with and without a pending reading."""
    for counter in (daily.Counter(5, 1.0), daily.Counter(5, None, 7, 2.0)):
        assert daily.Counter.from_stored(counter.as_stored()) == counter


def test_unusable_stored_counter_is_dropped_or_cleaned():
    """Bad stored data never becomes a counter; a bad pending reading is ignored."""
    for data in (None, [], {"value": "x"}, {"value": True}):
        assert daily.Counter.from_stored(data) is None
    assert daily.Counter.from_stored(
        {"value": 5, "at": "x", "pending": 3, "pending_at": None}
    ) == daily.Counter(5, None)


# --- daily consumption (J2) --------------------------------------------------


def test_first_reading_starts_the_day_at_zero():
    """The first reading is the baseline."""
    assert litres([("2026-10-12", 5000)]) == 0


def test_same_day_readings_count_up():
    """Litres are the difference to the baseline."""
    readings = [("2026-10-12", 5000), ("2026-10-12", 5025), ("2026-10-12", 5040)]
    assert litres(readings) == 40


def test_water_used_across_midnight_counts_for_the_new_day():
    """The 40 L between the last reading of the old day and the first of the new are not lost."""
    _, meter = run([("2026-10-12", 5000), ("2026-10-12", 5150), ("2026-10-13", 5190)])
    assert meter.date == "2026-10-13"
    assert meter.litres == 40


def test_daily_values_add_up_to_the_counter_delta():
    """Per-day values sum to the counter's overall rise."""
    readings = [
        ("d1", 100),
        ("d1", 180),
        ("d2", 195),
        ("d2", 300),
        ("d4", 420),
        ("d4", 421),
    ]
    ledger, per_day = None, {}
    for reading in readings:
        ledger = run([reading], ledger)
        per_day[reading[0]] = ledger[1].litres
    assert sum(per_day.values()) == 421 - 100


def test_day_change_without_consumption_starts_at_zero():
    """A new day without water starts at 0 L."""
    assert litres([("d1", 5000), ("d1", 5150), ("d2", 5150)]) == 0


def test_single_low_reading_is_ignored():
    """A single read of 0 does not change today's count."""
    ledger = run([("d1", 202203299), ("d1", 202203339), ("d1", 0)])
    assert ledger[1].litres == 40
    assert litres([("d1", 202203345)], ledger) == 46


def test_single_garbage_rise_is_ignored():
    """202203339 -> 0xFFFFFFFF -> 202203345 must not add ~4e9 L (J2)."""
    ledger = run([("d1", 202203299), ("d1", 202203339), ("d1", 0xFFFFFFFF)])
    assert ledger[1].litres == 40
    assert litres([("d1", 202203345)], ledger) == 46


def test_repeated_low_reading_is_a_counter_reset_and_keeps_todays_count():
    """A confirmed restart keeps the litres counted before it."""
    ledger = run([("d1", 1000), ("d1", 1150), ("d1", 3), ("d1", 5)])
    assert ledger[1].litres == 150
    assert litres([("d1", 12)], ledger) == 157


def test_low_reading_right_after_midnight_does_not_lose_the_gap():
    """A bad first read of the day does not move the baseline."""
    ledger = run([("d1", 5000), ("d1", 5150), ("d2", 0)])
    assert (ledger[1].date, ledger[1].litres) == ("d2", 0)
    assert litres([("d2", 5190)], ledger) == 40


def test_stored_form_round_trips():
    """The day meter survives a restart."""
    _, meter = run([("d1", 1000), ("d1", 1150)])
    assert daily.DayMeter.from_stored(meter.as_stored()) == meter


def test_baseline_written_by_the_first_version_is_taken_over():
    """0.2.6-dev stored {"date", "total_l"}: the counter value at the start of the day."""
    meter = daily.DayMeter.from_stored({"date": "d1", "total_l": 1000})
    assert daily.advance(meter, "d1", 1150).litres == 150


def test_meter_written_by_0_2_9_is_taken_over():
    """0.2.9 stored a low flag as well; it is no longer needed."""
    meter = daily.DayMeter.from_stored(
        {"date": "d1", "base_l": 1000, "last_l": 1150, "low": True, "since": None}
    )
    assert meter == daily.DayMeter("d1", 1000, 1150)


def test_unusable_stored_data_is_dropped():
    """Bad stored day data is not used."""
    for data in (
        None,
        [],
        {"date": "d1"},
        {"date": "d1", "base_l": "x", "last_l": 5},
        {"date": 5, "base_l": 1, "last_l": 2},
    ):
        assert daily.DayMeter.from_stored(data) is None


def test_a_fresh_count_remembers_when_it_started():
    """Without stored state the count starts now, not at midnight."""
    meter = daily.advance(None, "d1", 1000, started="2026-10-12T15:00:00+02:00")
    assert meter.since == "2026-10-12T15:00:00+02:00"
    later = daily.advance(meter, "d1", 1010, started="2026-10-12T15:06:00+02:00")
    assert later.since == "2026-10-12T15:00:00+02:00"
    assert daily.DayMeter.from_stored(meter.as_stored()) == meter


def test_a_new_day_starts_at_midnight_again():
    """The count of a new day starts at midnight."""
    meter = daily.advance(None, "d1", 1000, started="2026-10-12T15:00:00+02:00")
    later = daily.advance(meter, "d2", 1010, started="2026-10-13T00:03:00+02:00")
    assert later.since is None


# --- what is kept across restarts ---------------------------------------------


def test_ledger_round_trips():
    """Day meter and counters come back after a restart."""
    ledger = daily.Ledger(
        daily.DayMeter("d1", 1, 2),
        {"total": daily.Counter(2, 1.0), "soft": daily.Counter(1, None, 9, 3.0)},
    )
    assert daily.Ledger.from_stored(ledger.as_stored(), "total") == ledger


def test_empty_ledger_round_trips():
    """A ledger without a day meter is stored and read back."""
    empty = daily.Ledger()
    assert daily.Ledger.from_stored(empty.as_stored(), "total") == empty


def test_ledger_from_0_2_9_seeds_the_total_counter():
    """0.2.9 kept only the day meter; its last reading guards the first new one."""
    ledger = daily.Ledger.from_stored(
        {"date": "d1", "base_l": 1000, "last_l": 1150}, "total"
    )
    assert ledger.counters == {"total": daily.Counter(1150, None)}


def test_ledger_drops_unusable_parts():
    """Nothing usable stored means a fresh ledger; bad counters are skipped."""
    assert daily.Ledger.from_stored(None, "total") == daily.Ledger()
    ledger = daily.Ledger.from_stored({"counters": {"total": "x"}}, "total")
    assert ledger == daily.Ledger()

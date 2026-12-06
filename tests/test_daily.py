"""Tests for counter plausibility and the daily consumption (no Home Assistant needed)."""

from custom_components.judo import daily

RATE = 6000 / 3600  # 6 m³/h in litres per second
STEP = 300.0  # one scan interval
W = 4  # water registers are 4 bytes wide


def run(readings, ledger=None):
    """Feed (day, counter) readings five minutes apart; return (counter, meter).

    Without a ledger the first reading counts as already accepted.
    """
    if ledger is None:
        ledger = (daily.Counter(readings[0][1], 0.0), None)
    counter, meter = ledger
    at = counter.at or 0.0
    for day, total_l in readings:
        at += STEP
        counter, jumped = daily.step(counter, total_l, at, RATE, W)
        if counter.value is not None:
            meter = daily.advance(meter, day, counter.value, jumped=jumped)
    return counter, meter


def litres(readings, ledger=None):
    """Litres counted today after the readings."""
    return run(readings, ledger)[1].litres


def feed(counter, readings, start=0.0, step=STEP, width=W, rate=RATE):
    """Feed readings step seconds apart; return the counter and the jump flags."""
    flags = []
    for n, reading in enumerate(readings, 1):
        counter, jumped = daily.step(counter, reading, start + n * step, rate, width)
        flags.append(jumped)
    return counter, flags


# --- plausibility of a single counter (J1, C1, M1, M2) ------------------------


def test_first_reading_waits_for_a_confirmation():
    """Without earlier state the first reading needs a second, consistent one (M2)."""
    counter = daily.step(None, 5000, 0.0, RATE, W)[0]
    assert counter.value is None
    assert counter.pending == 5000
    assert daily.step(counter, 5010, 300.0, RATE, W)[0] == daily.Counter(5010, 300.0)


def test_first_reading_followed_by_an_unrelated_one_waits_again():
    """Two first readings that do not fit together publish nothing."""
    counter, _ = feed(None, [5000, 1_000_000])
    assert counter.value is None
    assert counter.pending == 1_000_000


def test_plausible_rise_is_published():
    """A rise the flow can explain is accepted at once."""
    counter = daily.step(daily.Counter(5000, 0.0), 5400, 300.0, RATE, W)[0]
    assert counter == daily.Counter(5400, 300.0)


def test_unchanged_reading_moves_the_time_of_the_last_read():
    """The allowance counts from the last successful read (M1)."""
    counter = daily.step(daily.Counter(5000, 0.0), 5000, 300.0, RATE, W)[0]
    assert counter == daily.Counter(5000, 300.0)


def test_sentinels_are_never_accepted():
    """0 and the all-ones value of the register width are failed reads (C1)."""
    for width, sentinel in ((4, 0xFFFFFFFF), (2, 0xFFFF), (4, 0), (2, 0)):
        start = daily.Counter(202203339 if width == 4 else 500, 0.0)
        counter, flags = feed(start, [sentinel] * 20, width=width)
        assert counter == start
        assert not any(flags)
    assert daily.step(None, 0, 0.0, RATE, W)[0] == daily.Counter(None, None)


def test_two_identical_bad_reads_are_not_a_restart():
    """0 twice or 0xFFFFFFFF twice never replaces the value (C1)."""
    for bad in (0, 0xFFFFFFFF):
        counter, _ = feed(daily.Counter(202203339, 0.0), [bad, bad])
        assert counter.value == 202203339


def test_a_drop_needs_an_hour_and_six_consistent_reads():
    """A real counter restart is accepted only when it is stable (C1)."""
    start = daily.Counter(1150, 0.0)
    # Six consistent reads, but only 25 minutes apart in total: still held back.
    counter, _ = feed(start, [3, 4, 5, 6, 7, 8], step=300.0)
    assert counter.value == 1150
    assert counter.pending_reads == 6
    # Four reads over two hours: long enough, too few reads.
    counter, _ = feed(start, [3, 4, 5, 6], step=2400.0)
    assert counter.value == 1150
    # Six reads over more than an hour: accepted, flagged as a jump.
    counter, flags = feed(start, [3, 4, 5, 6, 7, 8], step=900.0)
    assert counter == daily.Counter(8, 6 * 900.0)
    assert flags == [False] * 5 + [True]
    assert daily.DROP_CONFIRM_READS == 6
    assert daily.DROP_CONFIRM_S == 3600


def test_an_inconsistent_read_restarts_the_drop_series():
    """A drop series must be consecutive and consistent."""
    counter, _ = feed(daily.Counter(1150, 0.0), [3, 4, 2, 5, 6, 7, 8], step=900.0)
    assert counter.value == 1150
    assert counter.pending_reads == 5


def test_implausible_rise_is_held_back():
    """More than 6 m³/h over the elapsed time is a bad read."""
    counter = daily.step(daily.Counter(202203339, 0.0), 0xFFFFFFFE, 300.0, RATE, W)[0]
    assert counter.value == 202203339
    assert counter.pending == 0xFFFFFFFE


def test_bad_read_followed_by_a_good_one_is_forgotten():
    """The next plausible reading wins and clears the pending one."""
    counter, _ = feed(daily.Counter(202203339, 0.0), [0xFFFFFFFE, 202203345])
    assert counter == daily.Counter(202203345, 600.0)


def test_jump_confirmed_by_the_next_reading_is_accepted():
    """A real upward jump is accepted after two consistent reads, flagged."""
    counter, flags = feed(daily.Counter(1000, 0.0), [9_000_000, 9_000_010])
    assert counter == daily.Counter(9_000_010, 600.0)
    assert flags == [False, True]


def test_two_unrelated_bad_reads_are_not_a_confirmation():
    """Garbage followed by different garbage stays unpublished."""
    counter, _ = feed(daily.Counter(1000, 0.0), [0xFFFFFFFE, 7])
    assert counter.value == 1000
    assert counter.pending == 7


def test_long_gap_allows_a_larger_rise():
    """After an hour without contact up to 6 m³ is plausible."""
    counter = daily.step(daily.Counter(1000, 0.0), 6900, 3600.0, RATE, W)[0]
    assert counter.value == 6900


def test_allowance_is_capped_after_a_long_absence():
    """Two weeks away allow at most a day at the maximum rate at once (M1)."""
    two_weeks = 14 * 86400.0
    cap = int(RATE * daily.MAX_WINDOW_S)
    assert daily.step(daily.Counter(0, 0.0), cap, two_weeks, RATE, W)[0].value == cap
    held = daily.step(daily.Counter(1, 0.0), cap + 2, two_weeks, RATE, W)[0]
    assert held.value == 1
    assert daily.step(held, cap + 3, two_weeks + 300, RATE, W)[0].value == cap + 3


def test_unknown_time_of_the_last_read_allows_only_the_minimum_window():
    """A counter restored without a time accepts only the minimum allowance."""
    allowance = int(RATE * daily.MIN_WINDOW_S)
    assert daily.step(daily.Counter(1, None), allowance + 1, 9e9, RATE, W)[0].value == (
        allowance + 1
    )
    assert daily.step(daily.Counter(1, None), allowance + 2, 9e9, RATE, W)[0].value == 1


def test_counter_round_trips_through_storage():
    """Stored counters come back unchanged, with and without a pending series."""
    for counter in (
        daily.Counter(5, 1.0),
        daily.Counter(5, None, 7, 2.0, 1.0, 3),
        daily.Counter(None, None, 7, 2.0, 2.0, 1),
    ):
        assert daily.Counter.from_stored(counter.as_stored()) == counter


def test_unusable_stored_counter_is_dropped_or_cleaned():
    """Bad stored data never becomes a counter; an incomplete series is dropped."""
    for data in (None, [], {"value": "x"}, {"value": True}, {"pending": 3}):
        assert daily.Counter.from_stored(data) is None
    assert daily.Counter.from_stored(
        {"value": 5, "at": "x", "pending": 3, "pending_at": None}
    ) == daily.Counter(5, None)
    # Written by the first 0.3.0 drafts: a pending reading without a series.
    assert daily.Counter.from_stored(
        {"value": 5, "at": 1.0, "pending": 3, "pending_at": 2.0}
    ) == daily.Counter(5, 1.0)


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


def test_repeated_bad_reads_do_not_reach_the_day_count():
    """0 or 0xFFFFFFFF twice in a row leaves today's litres alone (C1)."""
    for bad in (0, 0xFFFFFFFF):
        ledger = run([("d1", 202203299), ("d1", 202203339), ("d1", bad), ("d1", bad)])
        assert ledger[1].litres == 40
        assert litres([("d1", 202203345)], ledger) == 46


def test_confirmed_restart_keeps_todays_count():
    """A drop stable for an hour is a restart; the litres before it stay."""
    ledger = run([("d1", 1000), ("d1", 1150)] + [("d1", n) for n in range(3, 16)])
    # The series 3..15 took an hour; it is accepted at 15, and what the
    # counter rose while it was pending is not counted.
    assert ledger[0].value == 15
    assert ledger[1].litres == 150
    assert litres([("d1", 25)], ledger) == 160


def test_confirmed_jump_is_not_consumption():
    """A confirmed upward jump does not add to today's litres."""
    ledger = run([("d1", 1000), ("d1", 1150), ("d1", 9_000_000), ("d1", 9_000_010)])
    assert ledger[1].litres == 150
    assert litres([("d1", 9_000_030)], ledger) == 170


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
        {
            "total": daily.Counter(2, 1.0),
            "soft": daily.Counter(1, None, 9, 3.0, 3.0, 1),
        },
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

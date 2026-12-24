import pytest

from timing_policy import SlotSampler, request_delay, window_seconds


@pytest.mark.parametrize(
    "interval_minutes,ratio,cap,expected",
    [
        (30, 0.025, 120, 45.0),
        (60, 0.025, 120, 90.0),
        (1440, 0.025, 120, 120.0),
        (5, 0.25, 3600, 75.0),
    ],
)
def test_window_seconds_is_capped_fraction_of_interval(interval_minutes, ratio, cap, expected):
    assert window_seconds(interval_minutes, ratio, cap) == expected


def test_slot_sampler_draws_once_and_reuses_same_key_and_width():
    draws = []

    def draw(low, high):
        draws.append((low, high))
        return (low + high) / 2

    sampler = SlotSampler(draw=draw)
    assert sampler.offset("task-a", 45) == 0
    assert sampler.offset("task-a", 45) == 0
    assert draws == [(-45, 45)]


def test_slot_sampler_caches_per_width_and_discard_forces_new_draw():
    values = iter([-3.0, 4.0, 7.0, 9.0])
    calls = []

    def draw(low, high):
        calls.append((low, high))
        return next(values)

    sampler = SlotSampler(draw=draw)
    assert sampler.offset("task-a", 10) == -3
    assert sampler.offset("task-a", 20) == 4
    assert sampler.offset("task-a", 10) == 7
    sampler.discard("task-a")
    assert sampler.offset("task-a", 10) == 9
    assert calls == [(-10, 10), (-20, 20), (-10, 10), (-10, 10)]


def test_request_delay_returns_base_when_disabled_without_drawing():
    def unexpected_draw(*_):
        pytest.fail("disabled jitter must not draw")

    assert request_delay(0.7, False, 0.7, 1.2, draw=unexpected_draw) == 0.7


@pytest.mark.parametrize(
    "base,low,high,expected_range,draw_result",
    [
        (0.7, 0.7, 1.2, (0.7, 1.2), 0.95),
        (0.7, 0.3, 0.6, (0.7, 0.7), 0.7),
        (1.0, 1.0, 1.5, (1.0, 1.5), 1.25),
        (1.2, 1.0, 1.5, (1.2, 1.5), 1.35),
    ],
)
def test_request_delay_enabled_draws_with_base_clamped_bounds(
    base, low, high, expected_range, draw_result
):
    calls = []

    def draw(lower, upper):
        calls.append((lower, upper))
        return draw_result

    assert request_delay(base, True, low, high, draw=draw) == draw_result
    assert calls == [expected_range]

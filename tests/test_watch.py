import pytest

from short_video_platform.player.watch import overlap, watch_intervals


def event(kind, start, end):
    return {"type": kind, "from_ms": start, "to_ms": end}


@pytest.mark.parametrize("repeat", [False, True])
def test_coverage_and_rewatch_are_distinct(repeat):
    events = [event("watch", 4000, 10000), event("watch", 9000, 14000), event("seek", 14000, 4000)]
    if repeat:
        events += [event("watch", 4000, 10000), event("seek", 10000, 4000),
                   event("watch", 4000, 7000)]
    coverage, replayed = watch_intervals(events)
    assert coverage == [(4000, 14000)]
    assert replayed == ([(4000, 10000)] if repeat else [])
    assert overlap(coverage, 4000, 14000) == 10000
    assert overlap(replayed, 4000, 14000) == (6000 if repeat else 0)

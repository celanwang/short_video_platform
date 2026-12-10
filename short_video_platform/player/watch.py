"""Coverage and replayed portions of one delivered media version."""


def merge(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def overlap(intervals, start, end):
    return sum(max(0, min(right, end) - max(left, start)) for left, right in intervals)


def watch_intervals(events):
    """Return unioned coverage and rewatch after a backward seek, in media milliseconds.

    Supply one entry's events in occurrence order. Overlap between two reports in
    the same pass is coverage only; each repeated portion contributes at most once.
    """
    passes = [[]]
    for event in events:
        start, end = event["from_ms"], event["to_ms"]
        if event["type"] == "watch":
            passes[-1].append((start, end))
        elif event["type"] == "seek" and start > end and passes[-1]:
            passes.append([])

    coverage, replayed = [], []
    for intervals in map(merge, passes):
        for start, end in intervals:
            replayed.extend((max(left, start), min(right, end))
                            for left, right in coverage if left < end and right > start)
        coverage = merge([*coverage, *intervals])
    return coverage, merge(replayed)

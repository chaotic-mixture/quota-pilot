"""Optional polling hints. Nothing in this module can authorize a job."""
from scheduler import number, timestamp


def conditional_frequency(intervals, elapsed, horizon):
    """Completed, comparable reset intervals in seconds, with a strict risk set."""
    number(elapsed, 0, 1e11)
    number(horizon, 1, 1e11)
    if not isinstance(intervals, list):
        raise ValueError("expected completed intervals")
    longer = [x for x in intervals if number(x, 1, 1e11) > elapsed]
    hits = sum(x <= elapsed + horizon for x in longer)
    return dict(at_risk=len(longer), hits=hits, frequency=hits / len(longer) if longer else None)


def next_poll(interval, now, forecast=None):
    """Forecasts and announcements can only shorten polling, never spend flex."""
    normal = dict(seconds=interval, reason="regular")
    if not forecast or interval <= 60:
        return normal
    try:
        stamp = timestamp(now)
        if "announcement" in forecast and 0 <= timestamp(forecast["announcement"]) - stamp <= interval:
            return dict(seconds=60, reason="announcement")
        if "intervals" not in forecast:
            return normal
        stats = conditional_frequency(forecast["intervals"], stamp - timestamp(forecast["last_reset"]),
                                      forecast.get("horizon", 86400))
        threshold = number(forecast.get("threshold", .5), 0, 1)
        if stats["frequency"] is not None and stats["frequency"] >= threshold:
            return dict(seconds=60, reason="conditional_frequency", **stats)
        return dict(**normal, **stats)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return dict(seconds=interval, reason="invalid forecast ignored")

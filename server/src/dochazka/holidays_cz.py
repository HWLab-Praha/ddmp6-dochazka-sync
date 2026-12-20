from __future__ import annotations

from datetime import date, timedelta


def easter_sunday(year: int) -> date:
    """Compute Gregorian Easter Sunday using the Meeus/Jones/Butcher algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def czech_public_holidays(year: int) -> dict[date, str]:
    """Return all 13 Czech public holidays for the given year."""
    easter = easter_sunday(year)
    return {
        date(year, 1, 1): "Den obnovy samostatného českého státu / Nový rok",
        easter - timedelta(days=2): "Velký pátek",
        easter + timedelta(days=1): "Velikonoční pondělí",
        date(year, 5, 1): "Svátek práce",
        date(year, 5, 8): "Den vítězství",
        date(year, 7, 5): "Den slovanských věrozvěstů Cyrila a Metoděje",
        date(year, 7, 6): "Den upálení mistra Jana Husa",
        date(year, 9, 28): "Den české státnosti",
        date(year, 10, 28): "Den vzniku samostatného československého státu",
        date(year, 11, 17): "Den boje za svobodu a demokracii",
        date(year, 12, 24): "Štědrý den",
        date(year, 12, 25): "1. svátek vánoční",
        date(year, 12, 26): "2. svátek vánoční",
    }


def holiday_name(d: date) -> str | None:
    return czech_public_holidays(d.year).get(d)


def is_czech_holiday(d: date) -> bool:
    return holiday_name(d) is not None


def is_working_day(d: date) -> bool:
    return d.weekday() < 5 and not is_czech_holiday(d)


def next_working_day(d: date) -> date:
    candidate = d + timedelta(days=1)
    while not is_working_day(candidate):
        candidate += timedelta(days=1)
    return candidate

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone, tzinfo
import re
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    TEHRAN_TZ = ZoneInfo("Asia/Tehran")
except ZoneInfoNotFoundError:  # pragma: no cover - fallback for minimal images without tzdata
    TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30), "IRST")

PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
LATIN_DIGITS = "0123456789"
ARABIC_INDIC_DIGITS = "٠١٢٣٤٥٦٧٨٩"
TOMAN_SEPARATOR = "٬"

_TO_PERSIAN = str.maketrans(LATIN_DIGITS + ARABIC_INDIC_DIGITS, PERSIAN_DIGITS + PERSIAN_DIGITS)
_TO_LATIN = str.maketrans(PERSIAN_DIGITS + ARABIC_INDIC_DIGITS, LATIN_DIGITS + LATIN_DIGITS)

JALALI_MONTHS = (
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
)

# The arithmetic Jalaali algorithm used by jalaali-js / Borkowski.
_JALALI_BREAKS = (
    -61,
    9,
    38,
    199,
    426,
    686,
    756,
    818,
    1111,
    1181,
    1210,
    1635,
    2060,
    2097,
    2192,
    2262,
    2324,
    2394,
    2456,
    3178,
)


def normalize_digits(value: object) -> str:
    """Convert Persian and Arabic-Indic digits to ASCII digits."""
    if value is None:
        return ""
    return str(value).translate(_TO_LATIN)


def persian_digits(value: object) -> str:
    """Convert every digit in a value to its Persian counterpart."""
    if value is None:
        return ""
    return str(value).translate(_TO_PERSIAN)


def format_number(value: object, *, separator: bool = True) -> str:
    """Format an integer-like number with Persian digits and thousands separator."""
    if value is None:
        return "—"
    if isinstance(value, bool):
        number = int(value)
    else:
        try:
            number = int(cast(Any, value))
        except (TypeError, ValueError):
            return persian_digits(value)
    if separator:
        text = f"{number:,}".replace(",", TOMAN_SEPARATOR)
    else:
        text = str(number)
    return persian_digits(text)


def format_toman(value: object) -> str:
    """Format a Toman amount consistently, e.g. ۱۲۰٬۰۰۰ تومان."""
    if value is None:
        return "—"
    return f"{format_number(value)} تومان"


def _div(a: int, b: int) -> int:
    q = abs(a) // abs(b)
    return -q if (a < 0) != (b < 0) else q


def _mod(a: int, b: int) -> int:
    return a - b * _div(a, b)


def _jalali_cal(jy: int) -> tuple[int, int, int]:
    """Return (leap, gregorian_year, march_day) for a Jalali year."""
    if jy < _JALALI_BREAKS[0] or jy >= _JALALI_BREAKS[-1]:
        raise ValueError(f"Invalid Jalali year: {jy}")
    gy = jy + 621
    leap_j = -14
    jp = _JALALI_BREAKS[0]
    jump = 0
    for jm in _JALALI_BREAKS[1:]:
        jump = jm - jp
        if jy < jm:
            break
        leap_j += _div(jump, 33) * 8 + _div(_mod(jump, 33), 4)
        jp = jm
    n = jy - jp
    leap_j += _div(n, 33) * 8 + _div(_mod(n, 33) + 3, 4)
    if _mod(jump, 33) == 4 and jump - n == 4:
        leap_j += 1
    leap_g = _div(gy, 4) - _div((_div(gy, 100) + 1) * 3, 4) - 150
    march = 20 + leap_j - leap_g
    if jump - n < 6:
        n = n - jump + _div(jump + 4, 33) * 33
    leap = _mod(_mod(n + 1, 33) - 1, 4)
    return leap, gy, march


def _g2d(gy: int, gm: int, gd: int) -> int:
    d = (
        _div((gy + _div(gm - 8, 6) + 100100) * 1461, 4)
        + _div(153 * _mod(gm + 9, 12) + 2, 5)
        + gd
        - 34840408
    )
    return d - _div(_div(gy + 100100 + _div(gm - 8, 6), 100) * 3, 4) + 752


def _d2g(jdn: int) -> tuple[int, int, int]:
    j = 4 * jdn + 139361631
    j = j + _div(_div(4 * jdn + 183187720, 146097) * 3, 4) * 4 - 3908
    i = _div(_mod(j, 1461), 4) * 5 + 308
    gd = _div(_mod(i, 153), 5) + 1
    gm = _mod(_div(i, 153), 12) + 1
    gy = _div(j, 1461) - 100100 + _div(8 - gm, 6)
    return gy, gm, gd


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert a Gregorian calendar date to (Jalali year, month, day)."""
    jdn = _g2d(gy, gm, gd)
    gy2, _, _ = _d2g(jdn)
    jy = gy2 - 621
    leap, _, march = _jalali_cal(jy)
    jdn1f = _g2d(gy2, 3, march)
    k = jdn - jdn1f
    if k >= 0:
        if k <= 185:
            jm = 1 + _div(k, 31)
            jd = _mod(k, 31) + 1
            return jy, jm, jd
        k -= 186
    else:
        jy -= 1
        k += 179
        if leap == 1:
            k += 1
    jm = 7 + _div(k, 30)
    jd = _mod(k, 30) + 1
    return jy, jm, jd


def jalali_to_gregorian(jy: int, jm: int, jd: int) -> tuple[int, int, int]:
    """Convert a Jalali calendar date to (Gregorian year, month, day)."""
    if not 1 <= jm <= 12 or not 1 <= jd <= 31:
        raise ValueError("Invalid Jalali date")
    _, gy, march = _jalali_cal(jy)
    jdn = _g2d(gy, 3, march) + (jm - 1) * 31 - _div(jm, 7) * (jm - 7) + jd - 1
    return _d2g(jdn)


def _as_tehran_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(TEHRAN_TZ)


def _date_parts(value: datetime | date) -> tuple[int, int, int]:
    if isinstance(value, datetime):
        local = _as_tehran_datetime(value)
        return gregorian_to_jalali(local.year, local.month, local.day)
    return gregorian_to_jalali(value.year, value.month, value.day)


def format_jalali_date(value: object) -> str:
    """Format a date/datetime as a Jalali date in Tehran time, e.g. ۳ تیر ۱۴۰۵."""
    if value is None:
        return "—"
    if not isinstance(value, (datetime, date)):
        return "—"
    try:
        jy, jm, jd = _date_parts(value)
    except (ValueError, OverflowError):
        return "—"
    return f"{persian_digits(jd)} {JALALI_MONTHS[jm - 1]} {persian_digits(jy)}"


def format_jalali_datetime(value: object, *, seconds: bool = False) -> str:
    """Format a datetime as a Jalali date and Tehran local time."""
    if value is None:
        return "—"
    if not isinstance(value, datetime):
        return format_jalali_date(value)
    try:
        local = _as_tehran_datetime(value)
        date_text = format_jalali_date(local)
    except (ValueError, OverflowError):
        return "—"
    time_format = "%H:%M:%S" if seconds else "%H:%M"
    return f"{date_text}، {persian_digits(local.strftime(time_format))}"


def format_jalali_time(value: time | None) -> str:
    if value is None:
        return "—"
    return persian_digits(value.strftime("%H:%M"))


_NUMERIC_SEPARATORS_RE = re.compile(r"[٬,،_\s]")


def parse_localized_int(raw: object, *, max_digits: int = 64) -> int:
    """Parse a form/query integer that may use Persian or Arabic-Indic digits."""
    value = normalize_digits(raw).strip()
    if not value or len(value) > max_digits:
        raise ValueError("invalid integer")
    cleaned = _NUMERIC_SEPARATORS_RE.sub("", value)
    if not cleaned or not cleaned.isascii() or not cleaned.isdigit():
        raise ValueError("invalid integer")
    return int(cleaned)

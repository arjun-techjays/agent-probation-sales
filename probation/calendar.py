"""The simulated calendar: working days, simulated times and the mapping between them.

Day numbers are 1-based working days. A simulated moment is (day, "HH:MM") in the company's time zone; everything
else (MailSim's virtual clock, the Agent OS FakeClock, the trace) uses aware datetimes derived from it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Calendar:
    start: date
    days: int
    timezone: str = "Asia/Kolkata"
    holidays: tuple[date, ...] = ()

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def working_days(self) -> list[date]:
        out: list[date] = []
        d = self.start
        while len(out) < self.days:
            if d.weekday() < 5 and d not in self.holidays:
                out.append(d)
            d += timedelta(days=1)
        return out

    def date_of(self, day: int) -> date:
        days = self.working_days()
        if not 1 <= day <= len(days):
            raise ValueError(f"day {day} is outside the simulated span (1..{len(days)})")
        return days[day - 1]

    def at(self, day: int, hhmm: str) -> datetime:
        h, m = (int(x) for x in hhmm.split(":"))
        return datetime.combine(self.date_of(day), time(h, m), tzinfo=self.tz)

    def start_at(self) -> datetime:
        return self.at(1, "07:00")

    def end_at(self) -> datetime:
        return self.at(self.days, "20:00")

    def day_of(self, when: datetime) -> int:
        """The working day a moment falls on, or the last working day before it."""
        local = when.astimezone(self.tz).date()
        n = 0
        for i, d in enumerate(self.working_days(), start=1):
            if d <= local:
                n = i
        return n

    def label(self, when: datetime) -> str:
        return when.astimezone(self.tz).strftime("%a %d %b %H:%M %Z")

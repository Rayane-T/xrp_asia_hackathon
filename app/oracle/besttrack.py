"""A past typhoon read from the agency's own archive.

The JMA publishes, after each season, the best track of every cyclone: its position, wind and
wind radii every few hours. This module turns those lines into the same `Bulletin` the live
adapter produces and serves them as they would have been known at a given time: the latest
analysis at or before that time, never a later one and nothing interpolated between two.

It is used to replay a real typhoon through the watch (app/oracle/watch.py). The live path
does not read it.
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

from app.oracle.official import Bulletin, Feed

KT = 0.514444   # m/s in a knot
NM = 1.852      # km in a nautical mile
DATA = Path(__file__).parent / "data"


def _radii(fields: List[str], at: int) -> Tuple[float, float]:
    """(shortest, longest) radius in km from 'direction+longest' and 'shortest', 0 when absent."""
    if len(fields) <= at + 1 or not fields[at].isdigit() or not fields[at + 1].isdigit():
        return 0.0, 0.0
    longest, shortest = int(fields[at][1:] or 0), int(fields[at + 1])
    return round(shortest * NM, 1), round(longest * NM, 1)


def parse(text: str) -> List[Bulletin]:
    """The analyses of one cyclone, oldest first. The first line is the agency's header."""
    out: List[Bulletin] = []
    storm_id, name = "", ""
    for line in text.splitlines():
        fields = line.split()
        if not fields:
            continue
        if fields[0] == "66666":
            storm_id, name = fields[1], next((f for f in fields[5:] if f.isalpha()), "")
            continue
        if len(fields) < 7 or len(fields[0]) != 8:
            continue
        yy = int(fields[0][:2])
        when = datetime(1900 + yy if yy >= 51 else 2000 + yy, int(fields[0][2:4]), int(fields[0][4:6]),
                        int(fields[0][6:8]), tzinfo=timezone.utc)
        storm, storm_wide = _radii(fields, 7)
        gale, gale_wide = _radii(fields, 9)
        out.append(Bulletin("jma best track", storm_id, name, int(when.timestamp()), int(fields[3]) / 10,
                            int(fields[4]) / 10, round(int(fields[6]) * KT, 1), storm, gale, storm_wide, gale_wide))
    return sorted(out, key=lambda b: b.issued_at)


def feed(track: List[Bulletin]) -> Feed:
    """The archive as a source: at any time, the one analysis the agency had last made."""
    def known(now: float) -> List[Bulletin]:
        past = [b for b in track if b.issued_at <= now]
        return past[-1:]
    return known


def wind_reports(path: Path) -> List[Tuple[int, float, Optional[float]]]:
    """(Unix time, sustained m/s, gust m/s or None) from a file of airport reports, oldest first."""
    out = []
    with path.open() as handle:
        for row in csv.DictReader(handle):
            when = datetime.strptime(row["time_utc"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
            gust = round(float(row["gust_kt"]) * KT, 1) if row.get("gust_kt") else None
            out.append((int(when.timestamp()), round(float(row["sustained_kt"]) * KT, 1), gust))
    return sorted(out)


def jebi() -> Tuple[List[Bulletin], List[Tuple[int, float, Optional[float]]]]:
    """Typhoon Jebi, 4 September 2018: the agency's track and the wind reported at Kansai airport."""
    folder = DATA / "jebi_2018"
    return parse((folder / "bst_1821.txt").read_text()), wind_reports(folder / "rjbb_wind.csv")

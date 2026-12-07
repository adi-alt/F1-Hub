"""Fetch a race weekend entirely from FastF1 and push it to Postgres (races/race_results/
race_inputs/tire_stints - see supabase/schema.sql). No training/prediction in this pass,
fetch+push only.

Row id: `{year}_r{round:02d}_{event-slug}`, e.g. `2026_r11_hungarian-grand-prix` — readable
without a lookup, and round-padded so ids sort correctly. The id is fixed when the row is first
written: a race's identity is (year, event slug), so an event upstream later renumbers keeps its id
(and its picks/predictions) and just gets the new round - see race_identity.py.

No year or round is hardcoded anywhere — run with no arguments and it processes the current
year's full schedule (discovered from FastF1 itself), skipping anything already marked
`completed`. This is what makes it safe to run unconditionally on every scheduled tick, this
season, next season, and every season after that, with no code change required at a season
boundary.

Run:
  export DATABASE_URL='<the pooled connection string, see .env.local>'
  python pipeline/fetch_races.py                  # current year, full schedule, skips done races
  python pipeline/fetch_races.py 2018              # a specific year, full schedule
  python pipeline/fetch_races.py 2018 1 2 3        # explicit rounds (backfill/manual use)
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import fastf1

try:
    from fastf1.exceptions import DataNotLoadedError
except ImportError:  # fastf1 < 3.8
    from fastf1.core import DataNotLoadedError
import numpy as np
import pandas as pd
import psycopg2

from ergast_utils import (
    fetch_and_upload_media,
    fetch_and_upload_media_multi,
    fetch_commons_photos,
    format_timedelta,
    init_postgres,
    reconnect_postgres,
    prune,
    transaction,
    trigger_revalidation,
    upsert,
)
import jolpica
from openf1_fallback import fetch_practice_openf1, fetch_qualifying_openf1, fetch_race_openf1, fetch_sprint_openf1
from run_ledger import ledgered
from qualifying_sessions import parse_jolpica_stages, qualifying_result_rows, stages_for_round
from race_identity import RaceIdentityConflict, corrected_location, resolve_race_id, slugify, venue_country

CACHE_DIR = Path(__file__).resolve().parent / "f1_cache"
CACHE_DIR.mkdir(exist_ok=True)
if hasattr(fastf1.Cache, "configure"):
    fastf1.Cache.configure(cache_dir=str(CACHE_DIR))
else:
    fastf1.Cache.enable_cache(str(CACHE_DIR))


def fetch_qualifying(year: int, round_num: int):
    """{session: "Q", grid: [...]}, or None if quali hasn't happened yet."""
    try:
        session = fastf1.get_session(year, round_num, "Q")
        session.load(laps=False, weather=False, telemetry=False)
        if session.results is None or session.results.empty:
            raise DataNotLoadedError("no results")
        results = session.results.sort_values("Position")
        pole_time = results["Q3"].fillna(results["Q2"]).fillna(results["Q1"]).min()
        best_laps = None
        if pd.isna(pole_time):
            # Q1/Q2/Q3 columns are occasionally just empty for a whole session (a real FastF1
            # data quirk, not a fetch failure — confirmed on 2025 Miami) even though per-lap data
            # exists. Fall back to each driver's fastest lap of the session.
            session.load(laps=True, weather=False, telemetry=False)
            best_laps = session.laps.groupby("Driver")["LapTime"].min()
            pole_time = best_laps.min()
        if pd.isna(pole_time):
            raise DataNotLoadedError("no qualifying lap times")

        grid = []
        for row in results.itertuples():
            if pd.isna(row.Position):
                # No time set (e.g. withdrew before setting a lap) — nothing to rank, skip.
                print(f"    quali: skipping {row.Abbreviation}, no position set")
                continue
            best = row.Q3 if pd.notna(row.Q3) else (row.Q2 if pd.notna(row.Q2) else row.Q1)
            if pd.isna(best) and best_laps is not None:
                best = best_laps.get(row.Abbreviation)
            gap = (best - pole_time).total_seconds() if pd.notna(best) else None
            grid.append(
                {
                    "driver": row.Abbreviation,
                    "driverName": row.FullName,
                    "team": row.TeamName,
                    "gridPosition": int(row.Position),
                    "qualifyingGapSec": round(gap, 3) if gap is not None else None,
                    "headshotUrl": getattr(row, "HeadshotUrl", None),
                    "teamColor": getattr(row, "TeamColor", None),
                }
            )
        return {
            "session": "Q",
            "grid": grid,
            "poleTimeSec": round(pole_time.total_seconds(), 3) if pd.notna(pole_time) else None,
        }
    except Exception as exc:
        print(f"    quali: not available ({exc})")
        return None


def has_official_classification(results: pd.DataFrame) -> bool:
    """Whether FastF1's results frame carries a real classification, or only live timing.

    FastF1 fills `Position` from the live timing feed as soon as the race runs, but `Status`,
    `Points` and `GridPosition` come from Ergast/Jolpica, which publishes a day or more later (the
    library says so itself in the load log: "No result data for this session available on Ergast!
    (This is expected for recent sessions)"). That half-populated frame is not a classification and
    must never be written as one: `Status` arrives as an empty string, which normalize_status()
    reads as "dnf", so an entire finishing field gets stored as DNFs with NaN points - and because
    build_and_push() stamps it `results_source='official'`, is_already_completed() then skips the
    round forever and the wrong data is permanent. This happened live to 2026 round 14.

    Returning False sends the caller down the OpenF1 preliminary path instead, which is exactly the
    case that path was built for, and leaves the round flagged for the official upgrade later.
    """
    if results is None or results.empty:
        return False
    if "Status" not in results or "Points" not in results:
        return False
    status_known = results["Status"].astype("string").str.strip().replace("", pd.NA).notna().any()
    points_known = pd.to_numeric(results["Points"], errors="coerce").notna().any()
    return bool(status_known and points_known)


def points_for(row) -> float:
    """`race_results.points` is `numeric not null` - and Postgres's numeric type happily stores a
    NaN, which PostgREST then serialises as the JSON *string* "NaN". On the TypeScript side that
    field is typed `number`, so `driver.points += result.points` (src/lib/standings.ts) silently
    becomes string concatenation and every championship total in the season turns into "241.0NaN".
    A per-driver NaN should be impossible once has_official_classification() has passed, so this is
    a belt-and-braces coercion rather than the fix - but it is loud about it, because a real NaN
    here means the frame was less complete than that check believed.
    """
    if pd.isna(row.Points):
        print(f"    race: {row.Abbreviation} has no points value in an otherwise-classified result, storing 0")
        return 0.0
    return float(row.Points)


# FastF1's raw `Status` covers ~50 distinct values (every mechanical failure gets its own string:
# "Gearbox", "Puncture", "Water leak", ...). The app only ever needs the 3-way distinction a race
# result actually cares about, so it's collapsed here rather than pushing that enumeration problem
# onto every UI component that branches on status.
def normalize_status(raw_status: str) -> str:
    if raw_status == "Finished":
        return "finished"
    if raw_status == "Lapped" or re.match(r"^\+\d+\s+Laps?$", raw_status):
        return "lapped"
    return "dnf"


# A narrow, deliberately small alias map - NOT a general fuzzy-match/normalization scheme. Found by
# auditing real data: these 4 exact strings appeared as one-off inconsistencies (8 total rows,
# 2 per team, all from the same single race) alongside a team's otherwise-consistent name across
# every other race that season - confirmed via a direct DB check before adding any of these, not
# guessed. Deliberately does NOT touch genuine historical team identities (AlphaTauri, Toro Rosso,
# Racing Point, Renault, Force India, Alfa Romeo Racing, Sauber) - those are real, different teams
# at different points in F1 history, not formatting noise, and collapsing them into their modern
# successor would silently rewrite history. A future team renders here completely untouched
# (`normalize_team_name("Pizza Alpine F1")` returns it as-is) - this is a database-boundary cleanup
# for known noise, never involved in deciding what to request from any API.
TEAM_NAME_ALIASES = {
    "Alpine F1 Team": "Alpine",
    "Cadillac F1 Team": "Cadillac",
    "RB F1 Team": "Racing Bulls",
    "Red Bull": "Red Bull Racing",
}


def normalize_team_name(name: str) -> str:
    return TEAM_NAME_ALIASES.get(name, name)


def fetch_practice(year: int, round_num: int, label: str):
    """{session: "FP1"/"FP2"/"FP3", bestLaps: [...], weather: {...}}, or None if that session
    hasn't happened (or doesn't exist for this weekend — sprint weekends have no FP2/FP3).

    Unlike qualifying/race data, this is available *before* a weekend's own quali or race — FP1-3
    always run first — which is what makes it a legitimate live predictive input for the pole
    model rather than just another historical aggregate: "how is this driver going this weekend"
    is knowable ahead of Saturday's qualifying in a way next race's grid isn't.
    """
    try:
        session = fastf1.get_session(year, round_num, label)
        session.load(laps=True, weather=True, telemetry=False, messages=False)
        if session.laps is None or session.laps.empty:
            raise DataNotLoadedError("no laps")

        best_by_driver = session.laps.groupby("Driver")["LapTime"].min()
        session_best = best_by_driver.min()
        if pd.isna(session_best):
            raise DataNotLoadedError("no valid lap times")

        # Fastest first, as openf1_fallback.parse_practice() also returns it: the season page shows
        # bestLaps[0] as the session's fastest, and groupby alone orders by driver code (every 2026
        # session stored before this had Albon first).
        best_laps = sorted(
            (
                {
                    "driver": driver,
                    "lapTimeSec": round(lap_time.total_seconds(), 3),
                    "deltaToBestSec": round((lap_time - session_best).total_seconds(), 3),
                }
                for driver, lap_time in best_by_driver.items()
                if pd.notna(lap_time)
            ),
            key=lambda b: (b["lapTimeSec"], b["driver"]),
        )

        weather_df = session.weather_data
        weather = (
            {
                "airTempC": round(float(weather_df["AirTemp"].mean()), 1),
                "trackTempC": round(float(weather_df["TrackTemp"].mean()), 1),
                "humidityPct": round(float(weather_df["Humidity"].mean()), 1),
                "rainfall": bool((weather_df["Rainfall"] > 0).any()),
            }
            if weather_df is not None and not weather_df.empty
            else None
        )

        return {"session": label, "bestLaps": best_laps, "weather": weather}
    except Exception as exc:
        print(f"    {label}: not available ({exc})")
        return None


def extract_lap_rows(session) -> list[dict]:
    """Every driver's per-lap track position + lap time, off an already-`session.load(laps=True)`
    session - real FastF1 data (`session.laps`'s own Position/LapTime columns), the same DataFrame
    fetch_race() below already loads for fastest-lap/tyre-stint/traffic-stat purposes and otherwise
    discards. Plays the same role for race_laps that enrich_archive_laps.py's Ergast fetch plays
    for archive_laps - lap-by-lap position, not just start/finish."""
    if session.laps is None or session.laps.empty:
        return []
    return [
        {
            "driver": row.Driver,
            "lapNumber": int(row.LapNumber),
            "position": int(row.Position) if pd.notna(row.Position) else None,
            "time": format_timedelta(row.LapTime) if pd.notna(row.LapTime) else None,
        }
        for row in session.laps.itertuples()
        if pd.notna(row.LapNumber)
    ]


def fetch_race(year: int, round_num: int):
    """{session: "R", results/weather/tireStints: ...}, or None if the race hasn't run yet."""
    try:
        session = fastf1.get_session(year, round_num, "R")
        session.load(laps=True, weather=True, telemetry=False, messages=True)
        if session.results is None or session.results.empty:
            raise DataNotLoadedError("no results")

        # Live timing alone is not a classification - see has_official_classification(). Returning
        # None (rather than raising) is the same "nothing official yet" signal build_and_push()
        # already handles, and is what lets the OpenF1 preliminary path take over for this round.
        if not has_official_classification(session.results):
            print("    race: live timing only, no official classification published yet - deferring to the preliminary source")
            return None

        # F1's own timing convention, which FastF1's `Time` column preserves as-is: the winner's
        # `Time` is their absolute race duration, everyone else's is already their gap *to* the
        # winner — not something to compute ourselves, just read correctly per row.
        fastest_laps = session.laps.groupby("Driver")["LapTime"].min()

        results = []
        for row in session.results.sort_values("Position").itertuples():
            if pd.isna(row.Position):
                print(f"    race: skipping {row.Abbreviation}, no classified position")
                continue
            fastest_lap = fastest_laps.get(row.Abbreviation)
            status = normalize_status(row.Status)
            results.append(
                {
                    "driver": row.Abbreviation,
                    "driverName": row.FullName,
                    "team": row.TeamName,
                    "gridPosition": int(row.GridPosition) if pd.notna(row.GridPosition) else None,
                    "finishPosition": int(row.Position),
                    "status": status,
                    "points": points_for(row),
                    # FastF1 populates row.Time on lapped cars as their lap-boundary delta rather than
                    # a gap to the race winner; only lead-lap finishers carry a meaningful winner gap.
                    "finishGapSec": 0 if int(row.Position) == 1 else (
                        round(row.Time.total_seconds(), 3) if status == "finished" and pd.notna(row.Time) else None
                    ),
                    "fastestLapSec": round(fastest_lap.total_seconds(), 3) if pd.notna(fastest_lap) else None,
                    "headshotUrl": getattr(row, "HeadshotUrl", None),
                    "teamColor": getattr(row, "TeamColor", None),
                }
            )

        weather_df = session.weather_data
        weather = {
            "airTempC": round(float(weather_df["AirTemp"].mean()), 1),
            "trackTempC": round(float(weather_df["TrackTemp"].mean()), 1),
            "humidityPct": round(float(weather_df["Humidity"].mean()), 1),
            "rainfall": bool((weather_df["Rainfall"] > 0).any()),
        }

        laps_for_stints = session.laps[["Driver", "Stint", "Compound", "LapNumber"]].dropna(subset=["Driver", "Stint", "LapNumber"]).copy()
        laps_for_stints["Compound"] = (
            laps_for_stints["Compound"]
            .fillna("UNKNOWN")
            .astype(str)
            .str.strip()
            .str.upper()
            .replace({"": "UNKNOWN", "NONE": "UNKNOWN", "NAN": "UNKNOWN"})
        )
        stints_df = (
            laps_for_stints
            .groupby(["Driver", "Stint", "Compound"])
            .count()
            .rename(columns={"LapNumber": "lapCount"})
            .reset_index()
        )
        tire_stints = [
            {"driver": r.Driver, "stintNumber": int(r.Stint), "compound": r.Compound, "lapCount": int(r.lapCount)}
            for r in stints_df.itertuples()
        ]

        # Race-level, not driver-level, on purpose: this is the input to a future P(safety car)
        # race-environment model, not a per-driver ranking feature — that earlier attempt (safety
        # car rate as a finish-model feature) failed for a structural reason (identical for every
        # driver in a race, no ranking signal), not because the data itself is uninformative. Race
        # control uses a clean structured Category field ("SafetyCar", with DEPLOYED/ENDING message
        # pairs) rather than needing to pattern-match free text — counting DEPLOYED events avoids
        # double-counting a period's start and end as two periods.
        messages = session.race_control_messages
        safety_car_periods = int(
            messages[(messages["Category"] == "SafetyCar") & messages["Message"].str.contains("DEPLOYED", na=False)].shape[0]
        )

        # Gap to the car directly ahead (by classified position), per lap, excluding pit in/out
        # laps since those distort the gap independent of any real on-track proximity. Not a
        # telemetry/GPS computation — FastF1's per-lap cumulative session Time is already exactly
        # what's needed: sort a lap's drivers by Position, the gap is just the Time delta between
        # consecutive rows. Aggregated to one summary per driver since the whole-race distribution,
        # not any single lap, is what could plausibly describe a persistent trait ("this driver's
        # races tend to involve a lot of close following") worth using as historical context later.
        clean_laps = session.laps[session.laps["PitInTime"].isna() & session.laps["PitOutTime"].isna()]
        gap_rows = []
        for _, lap_group in clean_laps.groupby("LapNumber"):
            ordered = lap_group[["Driver", "Position", "Time"]].dropna().sort_values("Position")
            ordered["gapAheadSec"] = ordered["Time"].diff().dt.total_seconds()
            gap_rows.append(ordered[["Driver", "gapAheadSec"]])
        traffic_stats = []
        if gap_rows:
            all_gaps = pd.concat(gap_rows).dropna()
            for driver, gaps in all_gaps.groupby("Driver")["gapAheadSec"]:
                traffic_stats.append(
                    {
                        "driver": driver,
                        "avgGapAheadSec": round(float(gaps.mean()), 3),
                        "pctLapsCloseBehind": round(float((gaps < 1.5).mean()), 3),
                    }
                )

        # Per-driver, per-compound pace and degradation — not stint counts (already tested and
        # rejected as a Pace-model feature; too coarse to carry real signal). `degradationSecPerLap`
        # is the actual lap_time-vs-tyre_age slope within a compound, so it captures how fast a
        # compound falls off, not just how long a driver ran it. This conflates tire wear with
        # fuel-burn-off and track evolution (all three move lap time as a stint progresses, and lap
        # time alone can't separate them) — a real limitation of this proxy, not hidden from anyone
        # using it. `IsAccurate` + excluding in/out laps filters out the safety-car/traffic/pit
        # laps that would otherwise swamp the signal with noise unrelated to the tyre itself.
        tyre_laps = session.laps[
            session.laps["PitInTime"].isna()
            & session.laps["PitOutTime"].isna()
            & session.laps["IsAccurate"]
            & session.laps["LapTime"].notna()
            & session.laps["TyreLife"].notna()
        ].copy()
        tyre_laps["LapTimeSec"] = tyre_laps["LapTime"].dt.total_seconds()
        compound_pace = []
        if not tyre_laps.empty:
            session_best_sec = float(tyre_laps["LapTimeSec"].min())
            for (driver, compound), group in tyre_laps.groupby(["Driver", "Compound"]):
                compound_name = str(compound or "").strip().upper()
                if not compound_name or compound_name in ("NONE", "NAN", "UNKNOWN") or len(group) < 3:
                    continue
                degradation = None
                if group["TyreLife"].nunique() >= 2:
                    slope, _ = np.polyfit(group["TyreLife"], group["LapTimeSec"], 1)
                    degradation = round(float(slope), 4)
                compound_pace.append(
                    {
                        "driver": driver,
                        "compound": compound,
                        "lapCount": int(len(group)),
                        "avgPaceDeltaSec": round(float(group["LapTimeSec"].mean() - session_best_sec), 3),
                        "degradationSecPerLap": degradation,
                    }
                )

        return {
            "session": "R",
            "results": results,
            "weather": weather,
            "tireStints": tire_stints,
            "trafficStats": traffic_stats,
            "safetyCarPeriods": safety_car_periods,
            "tireCompoundPace": compound_pace,
            "lapTimings": extract_lap_rows(session),
        }
    except Exception as exc:
        print(f"    race: not available ({exc})")
        return None


def fetch_sprint(year: int, round_num: int) -> list[dict] | None:
    """The sprint classification from FastF1 (fetch_race()'s result shape, without the fastest
    lap), or None when there is no classified sprint yet - which on GitHub's runners is always, and
    sprint_for_round() then asks Jolpica and OpenF1 instead."""
    try:
        session = fastf1.get_session(year, round_num, "Sprint")
        session.load(laps=False, weather=False, telemetry=False, messages=False)
        if session.results is None or session.results.empty or not has_official_classification(session.results):
            return None
        rows = []
        for row in session.results.sort_values("Position").itertuples():
            if pd.isna(row.Position):
                continue
            status = normalize_status(row.Status)
            rows.append(
                {
                    "driver": row.Abbreviation,
                    "driverName": row.FullName,
                    "team": row.TeamName,
                    "gridPosition": int(row.GridPosition) if pd.notna(row.GridPosition) else None,
                    "finishPosition": int(row.Position),
                    "status": status,
                    "points": points_for(row),
                    "finishGapSec": 0 if int(row.Position) == 1 else (
                        round(row.Time.total_seconds(), 3) if status == "finished" and pd.notna(row.Time) else None
                    ),
                }
            )
        return rows or None
    except Exception as exc:
        print(f"    sprint: not available ({exc})")
        return None


# FastF1's EventFormat for a weekend with a sprint (2021 "sprint", 2023 "sprint_shootout", since
# 2024 "sprint_qualifying").
SPRINT_FORMATS = ("sprint", "sprint_shootout", "sprint_qualifying")


def is_sprint_weekend(calendar_event) -> bool:
    return str(calendar_event.get("EventFormat") or "").lower() in SPRINT_FORMATS


def official_sprint_rows(official: list[dict], roster: dict[str, dict]) -> list[dict]:
    """Jolpica's sprint classification in the stored row shape, with the app's own driver names and
    this session's team (normalised), as with_official_classification() does for the race."""
    return [
        {
            "driver": o["driver"],
            "driverName": roster.get(o["driver"], {}).get("name") or o["driverName"],
            "team": normalize_team_name(o["constructor"]) if o["constructor"] else roster.get(o["driver"], {}).get("team"),
            "gridPosition": o["gridPosition"],
            "finishPosition": o["finishPosition"],
            "status": normalize_status(o["rawStatus"]),
            "points": o["points"],
            "finishGapSec": o["finishGapSec"],
        }
        for o in official
    ]


def event_race_date(calendar_event) -> date:
    """The UTC date of this weekend's Race session — the same Session{i}DateUtc source
    sync_calendar.py uses for `calendar.race_date`, and the UTC date Jolpica and OpenF1 use on
    Saturday-night races that cross midnight UTC (Las Vegas: 20:00 PST Saturday = 04:00 UTC
    Sunday, where FastF1's local `EventDate` is Saturday while `Session5DateUtc`,
    `calendar.race_date`, Jolpica and OpenF1 are all Sunday). Falls back to `EventDate` when
    per-session UTC timestamps are absent."""
    for i in range(1, 6):
        if calendar_event.get(f"Session{i}") == "Race":
            dt = calendar_event.get(f"Session{i}DateUtc")
            if dt is not None and not pd.isna(dt):
                return dt.date() if hasattr(dt, "date") else date.fromisoformat(str(dt)[:10])
    ed = calendar_event["EventDate"]
    return ed.date() if hasattr(ed, "date") else date.fromisoformat(str(ed)[:10])


def sprint_for_round(year: int, round_num: int, calendar_event, roster: dict[str, dict]) -> tuple[list[dict] | None, str | None]:
    """(rows, source) for this weekend's sprint (audit R-17 - the standings used to leave sprints
    out). FastF1 where it works (a local run); else Jolpica's official classification once it is
    published, with the Grand Prix on the Monday; else OpenF1's preliminary one, right after the
    session. (None, None) on a weekend without a sprint, or before the sprint has run."""
    if not is_sprint_weekend(calendar_event):
        return None, None
    rows = fetch_sprint(year, round_num)
    if rows:
        return rows, "official"
    race_date = event_race_date(calendar_event)
    official = jolpica.fetch_sprint(year, round_num, race_date)
    if official:
        print(f"    sprint: official classification from Jolpica ({len(official)} cars)")
        return official_sprint_rows(official, roster), "official"
    rows = fetch_sprint_openf1(year, round_num, str(calendar_event["Country"]), race_date)
    if not rows:
        return None, None
    for r in rows:
        r["driverName"] = roster.get(r["driver"], {}).get("name") or r["driverName"]
        r["team"] = normalize_team_name(r["team"]) if r["team"] else roster.get(r["driver"], {}).get("team")
    return rows, "openf1_preliminary"


def sprint_is_official(cur, race_id: str) -> bool:
    """Whether this round's stored sprint is already the official one - then there's nothing left to
    fetch for it."""
    cur.execute("select count(*) > 0 and bool_and(source = 'official') from sprint_results where race_id = %s", (race_id,))
    return bool(cur.fetchone()[0])


def sprint_result_rows(race_id: str, sprint: list[dict], source: str) -> list[dict]:
    return [
        {
            "race_id": race_id,
            "driver": r["driver"],
            "driver_name": r["driverName"],
            "team": r["team"],
            "grid": r["gridPosition"],
            "finish_position": r["finishPosition"],
            "finish_gap_sec": r["finishGapSec"],
            "status": r["status"],
            "points": r["points"],
            "source": source,
        }
        for r in sprint
    ]


def get_existing_race(cur, race_id: str) -> dict | None:
    cur.execute("select status, practice, photo_urls, results_source, data_completeness from races where id = %s", (race_id,))
    row = cur.fetchone()
    return {"status": row[0], "practice": row[1] or {}, "photo_urls": row[2], "results_source": row[3], "data_completeness": row[4] or {}} if row else None


def load_roster(cur) -> dict[str, dict]:
    """The app's own current driver roster, code -> {name, team}: the canonical display NAMES every
    other table already uses. Sources that aren't FastF1 name drivers differently (OpenF1 writes
    "Lando NORRIS"), and sync_roster() would otherwise copy those into `drivers` too. The team here
    is only a last resort: it can be stale after a mid-season move, so a session's own team wins."""
    cur.execute("select code, name, team from drivers")
    return {code: {"name": name, "team": team} for code, name, team in cur.fetchall()}


PRACTICE_LABELS = ("FP1", "FP2", "FP3")


def practice_for_round(year: int, round_num: int, calendar_event) -> dict:
    """{label: {bestLaps, weather}} for every practice session with data: FastF1 first, then OpenF1
    for any session FastF1 could not load - which on GitHub's runners is all of them (see
    jolpica.py), so before this, practice only ever reached the app from a local run."""
    practice = {}
    for label in PRACTICE_LABELS:
        result = fetch_practice(year, round_num, label)
        if result:
            practice[label] = {"bestLaps": result["bestLaps"], "weather": result["weather"]}
    missing = [label for label in PRACTICE_LABELS if label not in practice]
    if missing:
        found = fetch_practice_openf1(year, round_num, str(calendar_event["Country"]), event_race_date(calendar_event), missing)
        for label, result in found.items():
            practice[label] = {"bestLaps": result["bestLaps"], "weather": result["weather"]}
    return practice


def qualifying_without_fastf1(year: int, round_num: int, calendar_event, roster: dict[str, dict]):
    """Qualifying when FastF1 has none (always the case on GitHub's runners - see jolpica.py):
    Jolpica's official session first, else OpenF1's, available right after the session. Same shape
    as fetch_qualifying()."""
    race_date = event_race_date(calendar_event)
    rows = jolpica.fetch_qualifying(year, round_num, race_date)
    if rows:
        pole = min((r["bestSec"] for r in rows if r["bestSec"] is not None), default=None)
        grid = [
            {
                "driver": r["driver"],
                "driverName": roster.get(r["driver"], {}).get("name") or r["driverName"],
                # This session's own team (normalised to the app's names), not the roster's, which
                # can be stale after a mid-season move (drivers.team still had Lawson at Red Bull
                # Racing when he raced for Racing Bulls at Baku).
                "team": normalize_team_name(r["constructor"]) if r["constructor"] else roster.get(r["driver"], {}).get("team"),
                "gridPosition": r["gridPosition"],
                "qualifyingGapSec": round(r["bestSec"] - pole, 3) if r["bestSec"] is not None and pole is not None else None,
                "headshotUrl": None,
                "teamColor": None,
            }
            for r in rows
        ]
        print(f"    quali: official from Jolpica, {len(grid)} cars")
        return {"session": "Q", "grid": grid, "poleTimeSec": round(pole, 3) if pole is not None else None}
    quali = fetch_qualifying_openf1(year, round_num, str(calendar_event["Country"]), race_date)
    if quali:
        for g in quali["grid"]:
            g["driverName"] = roster.get(g["driver"], {}).get("name") or g["driverName"]
    return quali


def with_official_classification(race: dict | None, official: list[dict], roster: dict[str, dict]) -> dict:
    """Jolpica's official classification (positions, status, points, grid, gaps, fastest laps), keeping
    whatever analytics the preliminary source produced (laps, stints, weather, traffic, safety car)
    and its team names/headshots/colours. Works without a preliminary result too (analytics empty)."""
    prelim = {r["driver"]: r for r in (race or {}).get("results", [])}
    results = []
    for o in official:
        p = prelim.get(o["driver"], {})
        known = roster.get(o["driver"], {})
        results.append(
            {
                "driver": o["driver"],
                "driverName": known.get("name") or o["driverName"],
                "team": p.get("team") or (normalize_team_name(o["constructor"]) if o["constructor"] else known.get("team")),
                "gridPosition": o["gridPosition"],
                "finishPosition": o["finishPosition"],
                "status": normalize_status(o["rawStatus"]),
                "points": o["points"],
                "finishGapSec": o["finishGapSec"],
                "fastestLapSec": o["fastestLapSec"] if o["fastestLapSec"] is not None else p.get("fastestLapSec"),
                "headshotUrl": p.get("headshotUrl"),
                "teamColor": p.get("teamColor"),
            }
        )
    base = race or {"session": "R", "weather": None, "tireStints": [], "trafficStats": [], "safetyCarPeriods": None, "tireCompoundPace": [], "lapTimings": []}
    return {**base, "results": results}


def upsize_headshot(url: str | None) -> str | None:
    """F1's own media CDN serves session.results' HeadshotUrl at a tiny default rendition
    (.transform/1col/, 93x93) — verified live that swapping the preset to 12col instead (same
    Scene7-style dynamic-imaging path every size on that CDN uses) returns the same photo at
    1336x1336, the largest preset that doesn't 400. No new API, no extra request — same URL,
    different path segment."""
    return url.replace(".transform/1col/", ".transform/12col/") if url else url


def sync_roster(cur, entrants: list[dict], known_driver_codes: set[str]) -> None:
    """Upserts `drivers`/`teams` from whichever of this round's qualifying/race sessions
    succeeded. name/team/color refresh every call (so a mid-season team swap shows up
    immediately), but a driver's headshot is only fetched-and-reuploaded once — verified
    unnecessary to repeat (a driver's photo doesn't change race to race) and one more thing this
    won't do 20 times over on every single scheduled run for the rest of the season.

    Headshot writes are a plain UPDATE, not a second upsert() call, for a real reason: `drivers`
    has other NOT NULL columns (name/team) with no default, and Postgres's ON CONFLICT DO UPDATE
    still validates NOT NULL on the *candidate insert row* before it ever checks for a conflict -
    confirmed live (`null value in column "name" violates not-null constraint`) even though every
    driver here already has a row from the upsert right above. A plain UPDATE has no such
    candidate-row step; the row is guaranteed to already exist by this point.
    """
    if not entrants:
        return

    now = datetime.now(timezone.utc).isoformat()
    driver_rows = [{"code": e["driver"], "name": e["driverName"], "team": e["team"], "updated_at": now} for e in entrants]
    upsert(cur, "drivers", driver_rows, ["code"], skip_unchanged=True, unchanged_ignore=("updated_at",))

    for e in entrants:
        if e["driver"] in known_driver_codes or not e.get("headshotUrl"):
            continue
        uploaded = fetch_and_upload_media(upsize_headshot(e["headshotUrl"]), "media", f"drivers/{e['driver']}.png")
        if uploaded:
            cur.execute("update drivers set headshot_url = %s where code = %s", (uploaded, e["driver"]))
            known_driver_codes.add(e["driver"])

    team_rows = {e["team"]: {"name": e["team"], "color": e.get("teamColor"), "updated_at": now} for e in entrants}
    upsert(cur, "teams", list(team_rows.values()), ["name"], skip_unchanged=True, unchanged_ignore=("updated_at",))




def resolve_round_race_id(cur, year: int, round_num: int, event_name: str) -> str:
    """The races id this round writes to - see race_identity.resolve_race_id. Reads every races row
    of the season (a few dozen at most) plus the event's live calendar row, so the id is decided by
    what is actually stored, not rebuilt from the current round number. Raises
    RaceIdentityConflict instead of ever writing a second race for a round."""
    cur.execute("select id, round from races where year = %s", (year,))
    existing = [(r[0], r[1]) for r in cur.fetchall()]
    cur.execute(
        "select id from calendar where year = %s and status is distinct from 'cancelled' "
        "and regexp_replace(id, '^[0-9]{4}_r[0-9]+_', '') = %s order by id limit 1",
        (year, slugify(event_name)),
    )
    cal = cur.fetchone()
    return resolve_race_id(existing, year, round_num, event_name, cal[0] if cal else None)


def build_and_push(cur, year: int, round_num: int, known_driver_codes: set[str]):
    # Event calendar info exists regardless of whether quali/race have happened yet, so it's
    # fetched independently rather than borrowed from whichever session happened to load — that
    # also means the doc id (which needs the event name) doesn't depend on the race having run.
    calendar_event = fastf1.get_event(year, round_num)
    event_name = str(calendar_event["EventName"])
    race_date = event_race_date(calendar_event)
    race_id = resolve_round_race_id(cur, year, round_num, event_name)
    print(f"  {race_id}:")
    # Checked by id, after the id is resolved, not by (year, round): after a renumbering the round
    # number alone can point at a different event's finished race.
    if is_already_completed(cur, race_id):
        print("    already completed with an official result, skipping")
        return

    practice = practice_for_round(year, round_num, calendar_event)
    roster = load_roster(cur)
    qualifying = fetch_qualifying(year, round_num) or qualifying_without_fastf1(year, round_num, calendar_event, roster)
    race = fetch_race(year, round_num)
    results_source = "official"

    # A transient failure (rate limiting, a network blip) on a *re*-fetch must never regress
    # anything that's already known to have happened. Postgres makes this simpler than the old
    # whole-document overwrite did: not including a column in this run's upsert leaves whatever
    # was already there untouched, so there's nothing to read back and merge except `practice`
    # (one jsonb blob covering all three sessions, so a failed FP3 refetch needs to merge onto
    # whatever FP1/FP2 already got stored, not just get skipped wholesale like race/qualifying can).
    existing = get_existing_race(cur, race_id)

    # FastF1/Jolpica came back empty - try OpenF1's preliminary classification before giving up.
    # Never attempted if an official *completed* result already exists (nothing to gain, and no
    # reason to risk a downgrade) - only relevant the first time a round has no official data yet.
    # Checking status == 'completed' too, not just results_source == 'official' alone: the schema
    # migration's DEFAULT 'official' backfilled every pre-existing row regardless of whether it
    # actually has a real result yet (an 'upcoming' row with no race at all also reads as
    # results_source='official' from that default) - a real bug caught live on this exact round
    # before this fix. See pipeline/OPENF1_FALLBACK.md for the full architecture.
    already_official = bool(existing) and existing.get("status") == "completed" and existing.get("results_source") == "official"
    if not race and not already_official:
        race = fetch_race_openf1(
            year,
            round_num,
            str(calendar_event["Country"]),
            race_date,
            qualifying["grid"] if qualifying else [],
        )
        if race:
            results_source = "openf1_preliminary"
            print("    race: FastF1/Jolpica had nothing yet, used OpenF1 preliminary classification")
            for r in race["results"]:
                r["driverName"] = roster.get(r["driver"], {}).get("name") or r["driverName"]

    # FastF1 had no race (always true on GitHub's runners): take the official classification from
    # Jolpica directly as soon as it is published, on top of OpenF1's analytics when there are any.
    # Before this, a round never became official automatically (see jolpica.py).
    if not already_official and (race is None or results_source == "openf1_preliminary"):
        official = jolpica.fetch_results(year, round_num, race_date)
        if official:
            print(f"    race: official classification from Jolpica ({len(official)} cars)" + (", analytics from OpenF1" if race else ", no analytics source this run"))
            race = with_official_classification(race, official, roster)
            results_source = "official"

    # A sprint weekend's sprint, until the official classification is stored (then never again).
    sprint, sprint_source = (None, None) if sprint_is_official(cur, race_id) else sprint_for_round(year, round_num, calendar_event, roster)
    # Full qualifying, stage by stage (Q1-Q3, and SQ1-SQ3 on a sprint weekend) - see qualifying_sessions.py.
    # Read before the transaction like every other source; skipped while the table doesn't exist yet.
    cur.execute("select to_regclass('public.qualifying_results') is not null")
    stage_sessions, stored_q = [], []
    if cur.fetchone()[0]:
        cur.execute(
            "select session, driver, source, stage1_sec, stage2_sec, stage3_sec from qualifying_results where race_id = %s",
            (race_id,),
        )
        raw_stored_q = cur.fetchall()
        stored_q = [(session, driver, source) for session, driver, source, *_ in raw_stored_q]
        stored_sources = {}
        timed_sessions = {
            session
            for session, _driver, _source, s1, s2, s3 in raw_stored_q
            if s1 is not None or s2 is not None or s3 is not None
        }
        for session, _driver, source in stored_q:
            if session not in timed_sessions:
                continue
            # One non-official row is enough to keep looking for the official classification.
            stored_sources[session] = source if stored_sources.get(session, source) == source else "openf1"
        stage_sessions = stages_for_round(year, round_num, str(calendar_event["Country"]), race_date, is_sprint_weekend(calendar_event), stored_sources)
    # Lap-by-lap car position: OpenF1 has none, Jolpica does (once it has published the laps).
    race = with_jolpica_lap_positions(race, year, round_num, race_date)

    # Checked only after every source has been tried: FastF1 has nothing at all on GitHub's runners,
    # so returning before the fallbacks (as this used to) meant the OpenF1/Jolpica paths were reached
    # only on runs where FastF1 happened to return qualifying.
    if not practice and not qualifying and not race and not sprint:
        # Nothing has happened for this round yet — `calendar` (sync_calendar.py) is what covers
        # "what's coming up"; pushing an empty placeholder here is exactly the clutter this
        # table is meant to avoid.
        print("    nothing available yet, not pushing a placeholder")
        return

    # Applied once here, after whichever source (FastF1 or OpenF1) produced qualifying/race data,
    # so every downstream write (drivers/teams roster, race_inputs, race_results) sees the same
    # canonical string regardless of source - see normalize_team_name()'s own docstring for why
    # this specific small set of aliases and not a broader fuzzy-match.
    if qualifying:
        for g in qualifying["grid"]:
            g["team"] = normalize_team_name(g["team"])
    if race:
        for r in race["results"]:
            r["team"] = normalize_team_name(r["team"])

    merged_practice = {**(existing["practice"] if existing else {}), **practice}
    keep_old_race = not race and bool(existing) and existing["status"] == "completed"
    if keep_old_race:
        print("    race fetch failed but a completed race already exists — keeping it, not overwriting")
        results_source = existing.get("results_source") or "official"

    data_completeness = None
    if race:
        new_completeness = {
                "classification": True,
                # Checks the actual results, not `bool(qualifying)` (FastF1's own local qualifying
                # fetch) - a real bug caught while auditing this: qualifying fails in CI for the
                # exact same reason race does, which would wrongly report grid=False even when
                # OpenF1's starting_grid correctly populated every driver's gridPosition.
                "grid": any(r.get("gridPosition") is not None for r in race["results"]),
                "laps": bool(race.get("lapTimings")),
                "weather": race.get("weather") is not None,
                "tireData": bool(race.get("tireCompoundPace")),
                "trafficAnalysis": bool(race.get("trafficStats")),
                "safetyCarAnalysis": race.get("safetyCarPeriods") is not None,
                "fastestLap": any(r.get("fastestLapSec") is not None for r in race["results"]),
        }
        # A run whose source has no analytics (Jolpica-only) must not mark as missing what an
        # earlier run already stored - those rows persist (prune never empties a race).
        previous = (existing or {}).get("data_completeness") or {}
        data_completeness = json.dumps({k: bool(v or previous.get(k)) for k, v in new_completeness.items()})

    race_row = {
        "id": race_id,
        "year": year,
        "round": round_num,
        "name": event_name,
        # Same reviewed override sync_calendar.py applies (race_identity.VENUE_OVERRIDES), so a
        # races row can never be written with a location known to be wrong upstream.
        "circuit": corrected_location(year, event_name, str(calendar_event["Location"])),
        "country": venue_country(year, event_name, str(calendar_event["Country"])),
        "race_date": race_date.strftime("%Y-%m-%d"),
        "status": "completed" if (race or keep_old_race) else ("upcoming" if qualifying else "scheduled"),
        "practice": json.dumps(merged_practice) if merged_practice else None,
        "results_source": results_source,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if qualifying:
        race_row["pole_sitter"] = next((g["driver"] for g in qualifying["grid"] if g["gridPosition"] == 1), None)
        race_row["pole_time_sec"] = qualifying["poleTimeSec"]
    if race:
        # Analytics columns only when this run actually has them: leaving a column out of the upsert
        # keeps what an earlier run stored (see the "transient failure" note above).
        if race.get("weather") is not None:
            race_row["weather"] = json.dumps(race["weather"])
        if race.get("trafficStats"):
            race_row["traffic_stats"] = json.dumps(race["trafficStats"])
        if race.get("safetyCarPeriods") is not None:
            race_row["safety_car_periods"] = race["safetyCarPeriods"]
        if race.get("tireCompoundPace"):
            race_row["tire_compound_pace"] = json.dumps(race["tireCompoundPace"])
        race_row["data_completeness"] = data_completeness
        # Once, not every run - re-hit Commons every 6 hours for photos that never change once
        # found. `existing` (fetched above) already tells us if a prior run already got them.
        if not (existing and existing.get("photo_urls")):
            photo_sources = fetch_commons_photos(f"{year} {event_name}")
            uploaded = fetch_and_upload_media_multi(photo_sources, "media", f"races/{race_id}")
            if uploaded:
                race_row["photo_url"] = uploaded[0]
                race_row["photo_urls"] = uploaded
    # One transaction for the whole round, the `races` row included: a failure anywhere below rolls
    # back every write for this round (nothing half-written, no race marked completed without its
    # results), and the next tick starts again from what was there. Everything above only reads and
    # builds rows in memory (the media upload is the one outside call, and it is idempotent).
    with transaction(cur):
        upsert(cur, "races", [race_row], ["id"], skip_unchanged=True, unchanged_ignore=("updated_at",))

        roster = race["results"] if race else (qualifying["grid"] if qualifying else [])
        sync_roster(cur, roster, known_driver_codes)

        if qualifying:
            input_rows = [
                {
                    "race_id": race_id,
                    "driver": g["driver"],
                    "driver_name": g["driverName"],
                    "team": g["team"],
                    "grid": g["gridPosition"],
                    "qualifying_gap_sec": g["qualifyingGapSec"],
                }
                for g in qualifying["grid"]
            ]
            upsert(cur, "race_inputs", input_rows, ["race_id", "driver"], skip_unchanged=True)
            prune(cur, "race_inputs", "race_id", race_id, "driver", [r["driver"] for r in input_rows])
        if race:
            # status_source: per-driver provenance for the *derived* status specifically (not the
            # whole race) - 'official' when FastF1/Jolpica classified it directly, 'lap_distance_derived'
            # for every OpenF1-fallback row. The literal name is a holdover from v1 of
            # openf1_fallback.py (a lap-count-percentage DNF heuristic, since replaced - see that
            # module's docstring): status now comes directly from OpenF1's own dnf/dsq flags, not a
            # derivation, so this is really "not-yet-reconciled-with-official" rather than
            # "low-confidence" today. Kept as the existing enum value rather than renamed - the
            # check constraint only allows these two strings (supabase/schema.sql), and a rename
            # would need a migration for no behavior change. Still what lets predict_dnf.py's training
            # data be filtered/weighted later if that ever matters.
            status_source = "official" if results_source == "official" else "lap_distance_derived"
            result_rows = [
                {
                    "race_id": race_id,
                    "driver": r["driver"],
                    "driver_name": r["driverName"],
                    "team": r["team"],
                    "grid": r["gridPosition"],
                    "finish_position": r["finishPosition"],
                    "finish_gap_sec": r["finishGapSec"],
                    "status": r["status"],
                    "status_source": status_source,
                    "fastest_lap_sec": r["fastestLapSec"],
                    "points": r["points"],
                }
                for r in race["results"]
            ]
            # Every driver in this round's classification is in `result_rows`, so anything else under
            # this race_id came from a superseded write and is not part of the result - see prune().
            classified_drivers = {r["driver"] for r in result_rows}
            upsert(cur, "race_results", result_rows, ["race_id", "driver"], skip_unchanged=True)
            prune(cur, "race_results", "race_id", race_id, "driver", [r["driver"] for r in result_rows])
            stint_rows = [
                {"race_id": race_id, "driver": t["driver"], "stint_number": t["stintNumber"], "compound": t["compound"], "lap_count": t["lapCount"]}
                for t in race["tireStints"]
                if t["driver"] in classified_drivers
            ]
            upsert(cur, "tire_stints", stint_rows, ["race_id", "driver", "stint_number"], skip_unchanged=True)
            prune(cur, "tire_stints", "race_id", race_id, ("driver", "stint_number"), [(t["driver"], t["stint_number"]) for t in stint_rows])
            lap_rows = [
                {"race_id": race_id, "driver": t["driver"], "lap_number": t["lapNumber"], "position": t["position"], "time": t["time"]}
                for t in race["lapTimings"]
                if t["driver"] in classified_drivers
            ]
            # position/time are keep_known: the OpenF1 path has no per-lap car position at all, so a
            # preliminary refresh of a round must not erase positions FastF1 already stored for it.
            upsert(cur, "race_laps", lap_rows, ["race_id", "lap_number", "driver"], keep_known_cols=("position", "time"), skip_unchanged=True)
            # Keyed on (lap_number, driver), not driver alone: the wrong-meeting write this guards
            # against brought a longer race's lap numbers with it, for drivers who were in both.
            prune(cur, "race_laps", "race_id", race_id, ("lap_number", "driver"), [(r["lap_number"], r["driver"]) for r in lap_rows])

        if stage_sessions:
            written = [row for session, rows, source in stage_sessions for row in qualifying_result_rows(race_id, session, rows, source, team_of=normalize_team_name, roster=load_roster(cur))]
            upsert(cur, "qualifying_results", written, ["race_id", "session", "driver"])
            # prune() is scoped by race, so a session not rewritten this tick (Grand Prix qualifying while sprint
            # qualifying arrives) must be in the keep list too, or its stored rows would be deleted.
            sessions_written = {r["session"] for r in written}
            keep = [(r["session"], r["driver"]) for r in written] + [(sess, d) for sess, d, _src in stored_q if sess not in sessions_written]
            prune(cur, "qualifying_results", "race_id", race_id, ("session", "driver"), keep)

        if sprint:
            # Inside the round's transaction, like every other write: a failure rolls the sprint back
            # with the rest. Same team string as this weekend's race rows, when those are in hand, so a
            # constructor's sprint and race points always add up under one name.
            team_by_driver = {r["driver"]: r["team"] for r in race["results"]} if race else {}
            for r in sprint:
                r["team"] = team_by_driver.get(r["driver"], r["team"])
            # After the races row it references. The whole classification is in `sprint_rows`, so
            # anything else under this race_id is from a superseded write - see prune().
            sprint_rows = sprint_result_rows(race_id, sprint, sprint_source)
            upsert(cur, "sprint_results", sprint_rows, ["race_id", "driver"])
            prune(cur, "sprint_results", "race_id", race_id, "driver", [r["driver"] for r in sprint_rows])


    quali_rows = len(qualifying["grid"]) if qualifying else 0
    race_rows_n = len(race["results"]) if race else 0
    print(
        f"    pushed: status={race_row['status']}, practice={sorted(merged_practice.keys())}, "
        f"qualifying.grid={quali_rows} rows, race.results={race_rows_n} rows"
        + (f", sprint={len(sprint)} rows ({sprint_source})" if sprint else "")
    )


def backfill_race_photos(cur):
    """Separate, independently-idempotent pass (gated on `photo_urls is null`, not `status` -
    completed races are never revisited by the main per-round loop below, `is_already_completed`
    skips calling build_and_push at all once results are in, correctly avoiding a wasted refetch of
    data that never changes - but photo_urls specifically can still be missing on an old completed
    row, either because it predates this column, or because no Commons category existed for that
    race yet the first time it was tried and one's shown up since). Runs every tick regardless of
    which year/rounds were targeted, same as enrich_archive.py's own backfill_race_photos() for
    the archive side - cheap once caught up, since it only ever touches rows still missing photos."""
    cur.execute("select id, year, name from races where photo_urls is null order by year, round")
    rows = cur.fetchall()
    if not rows:
        return
    print(f"{len(rows)} races (any year) need re-hosted photos")
    for race_id, year, name in rows:
        sources = fetch_commons_photos(f"{year} {name}")
        if not sources:
            continue
        uploaded = fetch_and_upload_media_multi(sources, "media", f"races/{race_id}")
        if not uploaded:
            continue
        try:
            cur.execute("update races set photo_url = %s, photo_urls = %s where id = %s", (uploaded[0], uploaded, race_id))
        except psycopg2.Error as exc:
            # Seen live in enrich_archive.py's own version of this loop: a transient network blip
            # can take the whole Postgres connection down mid-loop - see reconnect_postgres.
            print(f"  {race_id}: DB write failed ({exc}), reconnecting and retrying once")
            cur = reconnect_postgres(cur.connection).cursor()
            cur.execute("update races set photo_url = %s, photo_urls = %s where id = %s", (uploaded[0], uploaded, race_id))
        print(f"  {race_id}: {len(uploaded)} photo(s) uploaded")


def merge_lap_positions(lap_rows: list[dict], official: list[dict]) -> tuple[list[dict], int]:
    """Fills lap-by-lap car position from Jolpica into lap rows that have none, and adds laps only Jolpica has.
    Returns (rows, how many positions were filled or laps added).

    OpenF1 - the only race source that works from GitHub's runners - has lap times but no per-lap position
    (see openf1_fallback._fetch_laps), so the race page's lap chart had nothing to draw on any round that
    CI fetched. A position already stored is never replaced (FastF1's own is the same data: on Baku the two
    agree on 974 of 976 laps, the other two being a tie), and an existing lap time is never rewritten."""
    by_key = {(t["driver"], t["lapNumber"]): dict(t) for t in lap_rows}
    changed = 0
    for o in official:
        key = (o["driver"], o["lapNumber"])
        current = by_key.get(key)
        if current is None:
            seconds = o["timeSec"]
            by_key[key] = {
                "driver": o["driver"],
                "lapNumber": o["lapNumber"],
                "position": o["position"],
                "time": format_timedelta(pd.to_timedelta(seconds, unit="s")) if seconds else None,
            }
            changed += 1
        elif current.get("position") is None:
            current["position"] = o["position"]
            changed += 1
    return sorted(by_key.values(), key=lambda t: (t["lapNumber"], t["driver"])), changed


def with_jolpica_lap_positions(race: dict | None, year: int, round_num: int, event_date) -> dict | None:
    """`race` with its lap timings' positions filled from Jolpica when it has them (see merge_lap_positions).
    A no-op when the laps already carry positions, and when Jolpica has not published the laps yet - the
    catch-up in backfill_lap_positions picks those up on a later run."""
    if race is None:
        return race
    laps = race.get("lapTimings") or []
    if laps and all(t.get("position") is not None for t in laps):
        return race
    official = jolpica.fetch_laps(year, round_num, event_date)
    if not official:
        return race
    merged, changed = merge_lap_positions(laps, official)
    print(f"    laps: {changed} lap position(s) from Jolpica")
    return {**race, "lapTimings": merged}


LAP_POSITION_WINDOW_DAYS = 21


def backfill_lap_positions(cur):
    """Catch-up for rounds already stored without lap-by-lap positions: a round fetched through OpenF1, or one
    whose laps Jolpica had not published yet when it finished. Looks at completed races from the last
    LAP_POSITION_WINDOW_DAYS (every season when FORCE_ALL_ROUNDS is set, for a one-off clean-up) that have a lap
    row with no position, so once caught up it costs one query per run. A race Jolpica still has no laps for
    costs one request per run until it does, or until it leaves the window."""
    window = "" if os.environ.get("FORCE_ALL_ROUNDS") == "true" else f"and r.race_date::date >= current_date - {LAP_POSITION_WINDOW_DAYS} "
    cur.execute(
        "select r.id, r.year, r.round, r.race_date from races r "
        "where r.status = 'completed' " + window +
        "and exists (select 1 from race_laps l where l.race_id = r.id and l.position is null) "
        "order by r.year, r.round"
    )
    rows = cur.fetchall()
    if not rows:
        return 0
    print(f"{len(rows)} completed race(s) with lap rows missing a position")
    updated = 0
    for race_id, year, round_num, race_date in rows:
        official = jolpica.fetch_laps(year, round_num, race_date)
        if not official:
            print(f"  {race_id}: Jolpica has no usable lap data yet")
            continue
        cur.execute("select driver, lap_number, position, time from race_laps where race_id = %s", (race_id,))
        stored = [{"driver": d, "lapNumber": n, "position": p, "time": t} for d, n, p, t in cur.fetchall()]
        merged, changed = merge_lap_positions(stored, official)
        if not changed:
            print(f"  {race_id}: nothing to fill")
            continue
        before = {(t["driver"], t["lapNumber"]): t for t in stored}
        write = [t for t in merged if before.get((t["driver"], t["lapNumber"])) != t]
        lap_rows = [{"race_id": race_id, "driver": t["driver"], "lap_number": t["lapNumber"], "position": t["position"], "time": t["time"]} for t in write]
        with transaction(cur):
            upsert(cur, "race_laps", lap_rows, ["race_id", "lap_number", "driver"], keep_known_cols=("position", "time"), skip_unchanged=True)
        print(f"  {race_id}: {changed} lap position(s) filled from Jolpica")
        updated += 1
    return updated


def backfill_race_laps(cur):
    """Same shape as backfill_race_photos above - completed races are never revisited by the main
    per-round loop, so any already-completed race with zero race_laps rows (every race that
    finished before this feature shipped, or a transient per-race failure) needs its own catch-up
    pass. Cheap once caught up: only touches completed races with no race_laps rows at all, and
    unlike the photo backfill this is a single already-cached-by-fastf1 session load per race, not
    a paginated Ergast fetch."""
    cur.execute(
        "select id, year, round from races where status = 'completed' "
        "and not exists (select 1 from race_laps where race_laps.race_id = races.id) "
        "order by year, round"
    )
    rows = cur.fetchall()
    if not rows:
        return
    print(f"{len(rows)} completed race(s) missing lap data")
    for race_id, year, round_num in rows:
        try:
            session = fastf1.get_session(year, round_num, "R")
            session.load(laps=True, weather=False, telemetry=False, messages=False)
            lap_rows = [
                {"race_id": race_id, "driver": t["driver"], "lap_number": t["lapNumber"], "position": t["position"], "time": t["time"]}
                for t in extract_lap_rows(session)
            ]
            if not lap_rows:
                print(f"  {race_id}: no lap data available")
                continue
            upsert(cur, "race_laps", lap_rows, ["race_id", "lap_number", "driver"])
        except Exception as exc:
            print(f"  {race_id}: lap backfill failed ({exc})")


def discover_rounds(year: int) -> list[int]:
    """Every real round FastF1 knows about for this year — excludes pre-season testing entries,
    which carry RoundNumber 0. No hardcoded count: a season can have 17 rounds or 24."""
    schedule = fastf1.get_event_schedule(year)
    rounds = schedule[schedule["RoundNumber"] > 0]["RoundNumber"]
    return sorted(int(r) for r in rounds)


def is_already_completed(cur, race_id: str) -> bool:
    """Race results never change after the fact once truly `completed` AND `official` - re-fetching
    that is pure waste, which matters once this runs on every scheduled tick rather than by hand.
    A round that's `completed` via `results_source = 'openf1_preliminary'` is NOT considered done
    here on purpose - see openf1_fallback.py/OPENF1_FALLBACK.md - it's a real, displayable result,
    but the pipeline keeps retrying FastF1/Jolpica for the official upgrade (fuller analytics,
    real points) within next_relevant_round()'s own fetch window. Also requires `pole_time_sec` to
    be populated so a round whose initial qualifying import lacked lap times self-heals."""
    cur.execute("select status, results_source, pole_time_sec from races where id = %s", (race_id,))
    row = cur.fetchone()
    return bool(row) and row[0] == "completed" and row[1] == "official" and row[2] is not None


# Candidate rounds for next_relevant_round(), one query for the whole season (see the file's header).
NEXT_ROUND_CANDIDATES_SQL = (Path(__file__).resolve().parent / "sql" / "next_round_candidates.sql").read_text()

# How long before a race weekend's first session to start actually attempting fetches, and how
# long after its last session to keep retrying before falling quiet again. The "after" window is
# generous specifically because our results source (FastF1 -> Jolpica-F1, Ergast's community
# successor) documents its own update cadence as "a single update per race weekend on the Monday
# after the event," with an explicit caveat that there can be further delay "outside of their
# control while refining import scripts" - see https://github.com/jolpica/jolpica-f1. A week of
# retries comfortably covers that, without polling forever if a weekend's data is unusually late.
FETCH_WINDOW_BEFORE = timedelta(hours=24)
FETCH_WINDOW_AFTER = timedelta(days=7)


def next_relevant_round(cur, year: int) -> int | None:
    """The earliest not-fully-done round whose session window (first session minus
    FETCH_WINDOW_BEFORE, through last session plus FETCH_WINDOW_AFTER) actually contains right
    now - or None if nothing is due yet. This is what makes it safe to run this script every 15
    minutes instead of every 6 hours: discover_rounds()/looping every remaining round in the
    season on every tick was real, measured waste - each round's fetch costs ~30 FastF1 API calls
    (5 sessions x ~7 calls each, see pipeline/PROGRESS.md's own 500-calls/hour figure), attempted
    for rounds that are still months away and can't possibly have data yet.

    Walks every not-fully-done round in order rather than only ever checking the single earliest
    one - a round whose window has already closed without reaching `results_source = 'official'`
    (its Jolpica upgrade never landed within FETCH_WINDOW_AFTER - a real, if rare, upstream gap)
    must NOT block every later round forever. Confirmed live: 2026 round 14 sat at
    `openf1_preliminary` past its own window's close, and because the earliest-only version of
    this function checked only that one round's window and returned None the moment it had
    closed, round 15 (already raced, sitting at zero results) and every round after it stopped
    being checked at all - not "delayed", genuinely never selected again by any tick, for the rest
    of the season. A round whose window hasn't OPENED yet still ends the walk immediately (chronological
    order means no later round's window could be open either), so this stays just as cheap as
    before for the common "next race is still months away" case - one Postgres round-trip, no
    FastF1 calls.

    Candidates come from `calendar` as well as `races` (pipeline/sql/next_round_candidates.sql):
    a round is due to be fetched whether or not a races row exists yet. Only rounds that already
    had a races row used to be considered - but build_and_push() is the only thing that creates
    that row, so no upcoming round could ever get its first fetch (audit finding DATA-01; confirmed
    live, 2026 rounds 16-22 had calendar rows and no races rows). Cancelled calendar rows are never
    candidates.

    A calendar event with no dated sessions (nothing announced yet) is skipped - nothing can have
    run. Falls back to "fetch anyway" only for a races row with no calendar row at all
    (sync_calendar.py hasn't run for it) - better to attempt a fetch we have no session data to gate
    on than to silently never check a round forever."""
    cur.execute(NEXT_ROUND_CANDIDATES_SQL, {"year": year})
    rows = cur.fetchall()
    if not rows:
        return None

    now = datetime.now(timezone.utc)
    for round_num, sessions, race_date, source in rows:
        # sync_calendar.py writes these from FastF1's own SessionXDateUtc columns, which pandas
        # returns as tz-naive Timestamps despite the "Utc" name (a real FastF1 convention/quirk,
        # not a sync_calendar.py bug) - .isoformat() on a naive Timestamp has no offset suffix at
        # all, so a naive parse here means UTC, not "unknown timezone."
        dates = []
        for s in sessions or []:
            if not s.get("date"):
                continue
            d = datetime.fromisoformat(s["date"])
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            dates.append(d)
        if not dates and race_date:
            # calendar.race_date is a `date` column (read back as text): midnight UTC of race day.
            dates.append(datetime.fromisoformat(str(race_date)).replace(tzinfo=timezone.utc))
        if not dates:
            if source == "races":
                return round_num
            continue  # a calendar event with no dates yet - nothing can have happened

        window_start = min(dates) - FETCH_WINDOW_BEFORE
        window_end = max(dates) + FETCH_WINDOW_AFTER
        if now < window_start:
            return None  # this and every later round (chronological) are still too far out
        if now <= window_end:
            return round_num
        # else: this round's own window already closed without it reaching `official` - move on
        # and let a later round be checked instead of stopping here.
    return None


def seasons_to_check(now: datetime) -> list[int]:
    """Seasons a no-argument run gates over, previous season first. The season is the UTC calendar
    year (not the runner's local clock). For the first FETCH_WINDOW_AFTER of January the previous
    season is checked too, so a round whose retry window runs past New Year is not dropped the
    moment the year changes."""
    years = [now.year]
    if now - datetime(now.year, 1, 1, tzinfo=timezone.utc) <= FETCH_WINDOW_AFTER:
        years.insert(0, now.year - 1)
    return years



# ---- Amended classifications --------------------------------------------------------------------------------
# A round becomes "official" once Jolpica publishes it, and build_and_push never fetches it again. But the stewards
# can revise a result after that - a time penalty, a disqualification - and 2026 round 6 was: Gasly dropped from P3 to
# P7 after we had stored the original order, which left five drivers' points wrong (Piastri's +2 among them) with
# nothing to notice. So every tick re-reads recent official rounds and applies any change, in one transaction.
AMENDMENT_WINDOW_DAYS = 21  # how long after a race its classification is re-checked


def classification_changes(stored: dict[str, tuple], official: list[dict]) -> list[str]:
    """What differs between a stored classification ({driver: (finish_position, points, status)}) and the official
    one (jolpica rows), as readable lines - empty when they agree. Status is compared after normalize_status. Pure."""
    changes = []
    seen = set()
    for o in official:
        d = o["driver"]
        seen.add(d)
        if d not in stored:
            changes.append(f"{d}: in the official classification but not stored")
            continue
        pos, pts, status = stored[d]
        new = (o["finishPosition"], float(o["points"]), normalize_status(o["rawStatus"]))
        if (pos, float(pts), status) != new:
            changes.append(f"{d}: P{pos} {float(pts):g} pts {status} -> P{new[0]} {new[1]:g} pts {new[2]}")
    for d in stored:
        if d not in seen:
            changes.append(f"{d}: stored but not in the official classification")
    return changes


def recheck_amended_classifications(cur, today: date | None = None, window_days: int = AMENDMENT_WINDOW_DAYS, dry_run: bool = False) -> int:
    """Re-reads the official Grand Prix and sprint classifications of every official round from the last
    AMENDMENT_WINDOW_DAYS and applies any change the stewards made since. Updates position, points, status, grid and
    gap of existing rows only; a change in WHO is classified (a driver added or missing) is reported, not guessed at -
    that needs the full round refetch. Returns how many rounds were corrected. Never raises: a Jolpica outage just
    means no re-check this tick."""
    today = today or datetime.now(timezone.utc).date()
    cur.execute(
        "select id, year, round, race_date from races where status = 'completed' and results_source = 'official' "
        "and race_date between %s and %s order by race_date",
        (today - timedelta(days=window_days), today),
    )
    rounds = list(cur.fetchall())
    # A table that doesn't exist yet (sprint_results before its migration) is skipped, never an error.
    cur.execute("select to_regclass('public.sprint_results') is not null")
    sources = [("race_results", jolpica.fetch_results)] + ([("sprint_results", jolpica.fetch_sprint)] if cur.fetchone()[0] else [])
    corrected = 0
    for race_id, year, round_num, race_date in rounds:
        for table, fetch in sources:
            try:
                official = fetch(year, round_num, race_date)
            except Exception as exc:  # never fatal
                print(f"    amendments: {race_id} {table} not checked ({exc})")
                continue
            if not official:
                continue
            cur.execute(f"select driver, finish_position, points, status from {table} where race_id = %s", (race_id,))
            stored = {d: (p, pts, st) for d, p, pts, st in cur.fetchall()}
            if not stored:
                continue  # nothing stored yet: the normal fetch writes it, this only corrects
            changes = classification_changes(stored, official)
            if not changes:
                continue
            print(f"    amendments: {race_id} {table} changed since it was stored:\n      " + "\n      ".join(changes))
            if any("not stored" in c or "not in the official" in c for c in changes):
                print("    amendments: the classified drivers differ - left for a full refetch of this round (FORCE_ALL_ROUNDS)")
                continue
            if dry_run:
                corrected += 1
                continue
            with transaction(cur):
                for o in official:
                    cur.execute(
                        f"update {table} set finish_position = %s, points = %s, status = %s, grid = coalesce(%s, grid), "
                        "finish_gap_sec = %s where race_id = %s and driver = %s",
                        (o["finishPosition"], o["points"], normalize_status(o["rawStatus"]), o["gridPosition"], o.get("finishGapSec"), race_id, o["driver"]),
                    )
                cur.execute("update races set updated_at = now() where id = %s", (race_id,))
            corrected += 1
    return corrected


def backfill_official_qualifying(cur, today: date | None = None, window_days: int = AMENDMENT_WINDOW_DAYS) -> int:
    """Upgrades recent completed rounds whose Grand Prix qualifying (`session = 'Q'`) is still missing or stored from
    `openf1` once Jolpica publishes valid official qualifying stage times (e.g. post-session qualifying DSQs such as
    2026 round 19 Lawson P8 -> P22, or delayed stage times such as 2026 round 22 Qatar). Never raises."""
    cur.execute("select to_regclass('public.qualifying_results') is not null")
    if not cur.fetchone()[0]:
        return 0
    today = today or datetime.now(timezone.utc).date()
    force_all = os.environ.get("FORCE_ALL_ROUNDS", "").lower() == "true"
    if force_all:
        cur.execute(
            "select r.id, r.year, r.round, r.race_date from races r "
            "where r.status = 'completed' and ("
            "  not exists (select 1 from qualifying_results q where q.race_id = r.id and q.session = 'Q') "
            "  or exists (select 1 from qualifying_results q where q.race_id = r.id and q.session = 'Q' and q.source != 'official')"
            ") order by r.year, r.round"
        )
    else:
        cur.execute(
            "select r.id, r.year, r.round, r.race_date from races r "
            "where r.status = 'completed' and r.race_date between %s and %s and ("
            "  not exists (select 1 from qualifying_results q where q.race_id = r.id and q.session = 'Q') "
            "  or exists (select 1 from qualifying_results q where q.race_id = r.id and q.session = 'Q' and q.source != 'official')"
            ") order by r.race_date",
            (today - timedelta(days=window_days), today),
        )
    rounds = list(cur.fetchall())
    if not rounds:
        return 0
    roster = load_roster(cur)
    upgraded = 0
    for race_id, year, round_num, race_date in rounds:
        try:
            payload = jolpica._get(f"{year}/{round_num}/qualifying.json")
            q_rows = jolpica.parse_qualifying(payload, year, round_num, race_date)
            stages = parse_jolpica_stages(payload, year, round_num, race_date)
        except Exception as exc:
            print(f"    quali catch-up: {race_id} not checked ({exc})")
            continue
        if not q_rows or not stages:
            continue
        pole = min((r["bestSec"] for r in q_rows if r["bestSec"] is not None), default=None)
        input_rows = [
            {
                "race_id": race_id,
                "driver": r["driver"],
                "driver_name": roster.get(r["driver"], {}).get("name") or r["driverName"],
                "team": normalize_team_name(r["constructor"]) if r["constructor"] else roster.get(r["driver"], {}).get("team"),
                "grid": r["gridPosition"],
                "qualifying_gap_sec": round(r["bestSec"] - pole, 3) if r["bestSec"] is not None and pole is not None else None,
            }
            for r in q_rows
        ]
        written = qualifying_result_rows(race_id, "Q", stages, "official", team_of=normalize_team_name, roster=roster)
        pole_sitter = next((r["driver"] for r in input_rows if r["grid"] == 1), None)
        with transaction(cur):
            cur.execute("select session, driver from qualifying_results where race_id = %s and session != 'Q'", (race_id,))
            other_sessions = list(cur.fetchall())
            upsert(cur, "race_inputs", input_rows, ["race_id", "driver"], skip_unchanged=True)
            prune(cur, "race_inputs", "race_id", race_id, "driver", [r["driver"] for r in input_rows])
            upsert(cur, "qualifying_results", written, ["race_id", "session", "driver"])
            prune(cur, "qualifying_results", "race_id", race_id, ("session", "driver"), [(r["session"], r["driver"]) for r in written] + other_sessions)
            cur.execute(
                "update races set pole_sitter = coalesce(%s, pole_sitter), pole_time_sec = coalesce(%s, pole_time_sec), updated_at = now() where id = %s",
                (pole_sitter, round(pole, 3) if pole is not None else None, race_id),
            )
        print(f"  {race_id}: qualifying upgraded to official from Jolpica ({len(written)} cars)")
        upgraded += 1
    return upgraded

@ledgered("fetch-races")

def main():
    # One-off: re-check every official round of the past year against the official classifications (the backfill
    # for amendments made before the recurring 21-day re-check existed, e.g. 2026 round 6). --dry-run writes nothing.
    if "--recheck-amendments" in sys.argv:
        dry = "--dry-run" in sys.argv
        conn = init_postgres()
        with conn.cursor() as cur:
            n = recheck_amended_classifications(cur, window_days=366, dry_run=dry)
        conn.close()
        print(f"amendments: {n} round classification(s) {'would be' if dry else 'were'} corrected")
        if n and not dry:
            trigger_revalidation("races")
        return 0
    args = sys.argv[1:]
    force_all = os.environ.get("FORCE_ALL_ROUNDS", "").lower() == "true"

    conn = init_postgres()

    # (year, round) pairs to process this run.
    if len(args) > 1:
        targets = [(int(args[0]), int(r)) for r in args[1:]]
    elif force_all:
        year = int(args[0]) if args else datetime.now(timezone.utc).year
        targets = [(year, r) for r in discover_rounds(year)]
    else:
        years = [int(args[0])] if args else seasons_to_check(datetime.now(timezone.utc))
        targets = []
        with conn.cursor() as gate_cur:
            for year in years:
                target = next_relevant_round(gate_cur, year)
                if target is not None:
                    targets = [(year, target)]
                    break
        if not targets:
            print(f"No race weekend within the fetch window right now for {years} - skipping "
                  "(saves ~30 FastF1 API calls this tick; see next_relevant_round's docstring).")
            # The lap-position catch-up does not touch FastF1 and is one query when nothing is missing, so
            # it must not wait for a race weekend: the weekend is over by the time Jolpica has the laps.
            with conn.cursor() as cur:
                filled = backfill_lap_positions(cur)
                quali_upgraded = backfill_official_qualifying(cur)
                amended = recheck_amended_classifications(cur)
            conn.close()
            if filled or quali_upgraded or amended:
                trigger_revalidation("races")
            return 0

    print(f"Processing {len(targets)} round(s): {targets}")
    conflicts = []
    with conn.cursor() as cur:
        # `headshot_url is not null`, not just "has a row" - a row can exist without a photo yet
        # (a prior run's upload failed, or the driver row was seeded before this backfill ever
        # ran), and treating that as "already known" would permanently skip it.
        cur.execute("select code from drivers where headshot_url is not null")
        known_driver_codes = {r[0] for r in cur.fetchall()}
        for year, round_num in targets:
            try:
                build_and_push(cur, year, round_num, known_driver_codes)
            except RaceIdentityConflict as exc:
                # Nothing was written for this round (the id is resolved before any write). Other
                # rounds still run; the job still fails at the end so a person looks at it.
                print(f"  round {year}/{round_num}: SKIPPED, race identity conflict - {exc}")
                conflicts.append(str(exc))

        backfill_race_photos(cur)
        backfill_race_laps(cur)
        backfill_lap_positions(cur)
        backfill_official_qualifying(cur)
        recheck_amended_classifications(cur)
    conn.close()
    # Busts the `races`-tagged unstable_cache entries (see src/lib/supabase/races.ts) so anyone
    # with the race page or home page open right now sees this run's data the moment their
    # RaceRealtimeWatcher notices the row changed, not up to 300s later.
    trigger_revalidation("races")
    # Same idea for drivers/teams (see update_entrants above, called from build_and_push per
    # round) - busts the `media`-tagged cache (src/lib/supabase/media.ts) so MediaRealtimeWatcher
    # can pull the fresh roster in the moment it notices, instead of waiting on that cache's own
    # timer.
    trigger_revalidation("media")
    if conflicts:
        print(f"Done with {len(conflicts)} race identity conflict(s) - see above; resolve them by hand.")
        return 1
    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

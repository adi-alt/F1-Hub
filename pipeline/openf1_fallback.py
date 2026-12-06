"""OpenF1-derived preliminary race classification - used only when FastF1/Jolpica has nothing yet
(see fetch_races.py's build_and_push(), which tries fetch_race() first and falls back to this only
on a None result). See pipeline/OPENF1_FALLBACK.md for the full architecture.

OpenF1 (https://openf1.org): free, no API key, sources from F1's live timing feed directly rather
than Ergast/Jolpica, so it doesn't share that source's multi-day publishing lag.

v3 of this module (see git history for v1/v2): a full endpoint audit found real, working endpoints
for everything FastF1 gives us except lap-by-lap car *position* (see `_fetch_laps`' own docstring
for why that one stays an honest gap) - weather, tire stints, tire-compound pace, traffic stats,
safety-car periods, and lap timing are all populated now, not left empty. Tire-compound pace and
traffic stats port fetch_race()'s own exact methodology (same grouping, same thresholds, same
uncorrected slope) rather than inventing new constants, so the numbers mean the same thing
regardless of which source produced them. Verified live against the 2026 Italian GP for every
endpoint before shipping.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

from ergast_utils import format_timedelta

OPENF1_BASE = "https://api.openf1.org/v1"

# race_results.status only allows ('finished', 'lapped', 'dnf') - supabase/schema.sql, no separate
# DNS/DSQ value (a schema change is out of scope for this pass). OpenF1's session_result gives
# clean dns/dsq booleans directly:
#   - dsq folds into "dnf" (didn't finish classified - same bucket a real FastF1 disqualification
#     already lands in via normalize_status()).
#   - dns is skipped entirely, never written - a driver who never started has no finishing
#     position to rank, same pattern fetch_race() already uses for a driver with no classified
#     Position.
#   - "lapped" (finished, but laps down) is read off gap_to_leader's own type: OpenF1 returns a
#     float (seconds) for a same-lap finisher, or a string like "+1 LAP"/"+2 LAPS" for a lapped one
#     (verified live: cars 15-19 in the Italian GP all had dnf=false with a "+N LAP(S)" string) -
#     no lap-count comparison needed, OpenF1 already classifies this for us.


# OpenF1 rate-limits bursts (429 Too Many Requests - seen while verifying this module). The fallback
# makes around ten calls per run and the workflow only runs every few hours, so a single refusal
# used to cost a whole cycle; now it waits and retries a few times. Anything else fails as before.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
RETRY_DELAYS_SECONDS = (2, 5, 10)


def _retry_after(resp) -> float | None:
    try:
        return min(float(resp.headers.get("Retry-After", "")), 20.0)
    except ValueError:
        return None


def _get(path: str, **params) -> list:
    for attempt, delay in enumerate((*RETRY_DELAYS_SECONDS, None)):
        resp = requests.get(f"{OPENF1_BASE}/{path}", params=params, timeout=25)
        if resp.status_code in RETRYABLE_STATUS and delay is not None:
            wait = _retry_after(resp) or delay
            print(f"    openf1: {path} returned {resp.status_code}, retrying in {wait:g}s ({attempt + 1}/{len(RETRY_DELAYS_SECONDS)})")
            time.sleep(wait)
            continue
        resp.raise_for_status()
        return resp.json()
    raise RuntimeError("unreachable")


def _as_date(value) -> date | None:
    """FastF1 hands EventDate over as a pandas Timestamp, build_and_push already formats it as a
    plain string elsewhere, and a caller with nothing to offer passes None - all three reach this
    module, so they are normalised to one `date` here rather than at each call site."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if hasattr(value, "to_pydatetime"):          # pandas Timestamp
        return value.to_pydatetime().date()
    return datetime.fromisoformat(str(value)[:19]).date()


def _validate(results: list[dict]) -> str | None:
    """Returns a description of what's wrong if `results` looks malformed, None if it's fine to
    write - never lets a bad/partial OpenF1 response reach the database."""
    codes = [r["driver"] for r in results]
    if len(codes) != len(set(codes)):
        return f"duplicate driver code(s): {codes}"
    positions = [r["finishPosition"] for r in results if r["finishPosition"] is not None]
    if len(positions) != len(set(positions)):
        return f"duplicate finishing position(s): {positions}"
    for r in results:
        if r["status"] not in ("finished", "lapped", "dnf"):
            return f"{r['driver']}: invalid status {r['status']!r}"
        if r["points"] < 0:
            return f"{r['driver']}: negative points {r['points']}"
    return None


def _fetch_weather(session_key: int) -> dict | None:
    """Matches fetch_race()'s weather shape (airTempC/trackTempC/humidityPct/rainfall), aggregated
    from OpenF1's own per-minute time series the same way FastF1's own weather_data is aggregated -
    a mean across the session, not a single reading. `rainfall` is a real numeric mm-ish reading
    (verified live: 0 for a dry session) - >0 means rain fell at some point, matching FastF1's own
    boolean convention."""
    rows = _get("weather", session_key=session_key)
    if not rows:
        return None
    return {
        "airTempC": round(float(np.mean([r["air_temperature"] for r in rows])), 1),
        "trackTempC": round(float(np.mean([r["track_temperature"] for r in rows])), 1),
        "humidityPct": round(float(np.mean([r["humidity"] for r in rows])), 1),
        "rainfall": any((r.get("rainfall") or 0) > 0 for r in rows),
    }


def _fetch_stints(session_key: int) -> list[dict]:
    """Raw /v1/stints rows - kept as-is (not yet driver-code-mapped or shaped) since both
    tireStints and tireCompoundPace need this same raw data for different purposes."""
    return _get("stints", session_key=session_key)


def _normalise_compound(raw) -> str:
    """OpenF1 occasionally leaves `compound` null on an opening stint (2026 round 23 Abu Dhabi: 15
    cars had compound=null on stint 1, crashing the NOT NULL `tire_stints.compound` upsert). Matches
    FastF1's own `'UNKNOWN'` token so stint order and lap counts stay intact in the timeline."""
    val = str(raw or "").strip().upper()
    return val if val and val not in ("NONE", "NAN") else "UNKNOWN"


def _stints_to_tire_stints(stints_raw: list[dict], driver_code_by_number: dict[int, str]) -> list[dict]:
    """Matches fetch_race()'s tireStints shape - same (driver, stintNumber, compound, lapCount)
    fields, real data from OpenF1's own dedicated endpoint rather than derived from lap groupby."""
    stints = []
    for r in stints_raw:
        code = driver_code_by_number.get(r.get("driver_number"))
        stint_num, lap_start, lap_end = r.get("stint_number"), r.get("lap_start"), r.get("lap_end")
        if code is None or stint_num is None or lap_start is None or lap_end is None or lap_end < lap_start:
            continue
        stints.append(
            {
                "driver": code,
                "stintNumber": stint_num,
                "compound": _normalise_compound(r.get("compound")),
                "lapCount": lap_end - lap_start + 1,
            }
        )
    return stints


def _fetch_tire_compound_pace(
    stints_raw: list[dict], laps_by_driver: dict[str, list[dict]], driver_code_by_number: dict[int, str]
) -> list[dict]:
    """Ports fetch_race()'s exact tireCompoundPace method onto OpenF1 data - same grouping by
    (driver, compound), not per-stint (a driver running the same compound across two separate
    stints already gets combined into one aggregate in the FastF1 path, so this must too), the
    same >=3-lap minimum before computing anything, the same nunique-tyre-life>=2 gate before
    fitting a slope, and the identical uncorrected linear fit - no fuel-burn adjustment, matching
    fetch_race()'s own documented reasoning for why that's a deliberate limitation, not an
    oversight (conflating tire wear with fuel burn-off and track evolution is a known, accepted
    imprecision of this proxy on the FastF1 path already - adding a fuel correction here would
    make the two paths compute genuinely different things under the same column name).

    `tyre_age_at_start` (from /v1/stints) plus the lap's position within the stint is OpenF1's
    equivalent of FastF1's own `TyreLife` column - the tyre-life x-axis for the regression.
    Excludes `is_pit_out_lap` laps (OpenF1's direct equivalent of FastF1's PitOutTime check).

    Also excludes any lap slower than 1.3x the session's own fastest lap - found necessary live,
    not a guess: the 2026 Italian GP had a genuine red flag (race suspended lap 3, restarted with
    a second standing start lap 5, confirmed via race_control's own "RED FLAG - RACE SUSPENDED" /
    "STANDING START" messages), and OpenF1's lap_duration for the lap spanning that suspension was
    1958 seconds - real data, not corrupted, but it includes the ~35-minute real-world stoppage,
    not driving time. FastF1's own `IsAccurate` flag exists specifically to exclude exactly this
    class of lap (red flag/VSC/safety car - none of which reflect genuine tyre-limited pace);
    OpenF1 has no per-lap equivalent, so this is the closest available substitute. 1.3x is a fixed
    external reference (the session's own fastest lap), not a self-referential stint-median cutoff
    - a stint-relative filter would risk excluding the very late-stint degradation it's meant to
    measure, since lap times legitimately climb as a tyre wears.
    """
    all_durations = [
        lap["lap_duration"]
        for laps in laps_by_driver.values()
        for lap in laps
        if lap.get("lap_duration") and not lap.get("is_pit_out_lap")
    ]
    if not all_durations:
        return []
    session_best_sec = min(all_durations)
    max_valid_duration = session_best_sec * 1.3

    groups: dict[tuple[str, str], list[tuple[int, float]]] = {}
    for stint in stints_raw:
        code = driver_code_by_number.get(stint.get("driver_number"))
        compound = _normalise_compound(stint.get("compound"))
        lap_start, lap_end = stint.get("lap_start"), stint.get("lap_end")
        if code is None or compound == "UNKNOWN" or lap_start is None or lap_end is None or lap_end < lap_start:
            continue
        laps_by_number = {lap["lap_number"]: lap for lap in laps_by_driver.get(code, [])}
        for lap_number in range(lap_start, lap_end + 1):
            lap = laps_by_number.get(lap_number)
            if lap is None or lap.get("is_pit_out_lap") or not lap.get("lap_duration"):
                continue
            if lap["lap_duration"] > max_valid_duration:
                continue
            tyre_life = (stint.get("tyre_age_at_start") or 0) + (lap_number - lap_start)
            groups.setdefault((code, compound), []).append((tyre_life, lap["lap_duration"]))

    compound_pace = []
    for (code, compound), points in groups.items():
        if len(points) < 3:
            continue
        tyre_lives = [p[0] for p in points]
        durations = [p[1] for p in points]
        degradation = None
        if len(set(tyre_lives)) >= 2:
            slope, _ = np.polyfit(tyre_lives, durations, 1)
            degradation = round(float(slope), 4)
        compound_pace.append(
            {
                "driver": code,
                "compound": compound,
                "lapCount": len(points),
                "avgPaceDeltaSec": round(float(np.mean(durations) - session_best_sec), 3),
                "degradationSecPerLap": degradation,
            }
        )
    return compound_pace


def _fetch_traffic_stats(session_key: int, driver_code_by_number: dict[int, str]) -> list[dict]:
    """Matches fetch_race()'s trafficStats shape and its exact 1.5s threshold - avgGapAheadSec is
    a plain mean, pctLapsCloseBehind is the fraction of observations under 1.5s, identical to the
    FastF1 path. Sampled from OpenF1's own `interval` time series (real gap to the car directly
    ahead, confirmed live - not `gap_to_leader`, a different field) rather than FastF1's
    one-value-per-lap derivation, since OpenF1 doesn't expose lap-by-lap position (see
    _fetch_laps()'s own docstring on why that join isn't attempted). This changes the *sampling
    rate* (roughly every few seconds, not once per lap) for the same underlying concept and the
    same threshold - not a different metric, just a coarser-grained version of it."""
    rows = _get("intervals", session_key=session_key)
    by_driver: dict[str, list[float]] = {}
    for r in rows:
        code = driver_code_by_number.get(r["driver_number"])
        gap = r.get("interval")
        # A lapped driver's interval can be a string like "+1 LAP" (same convention as
        # session_result's gap_to_leader) - not numeric, so not a real "gap ahead" reading, same
        # "can't cleanly convert, so treat as absent" pattern used elsewhere in this module.
        if code is None or not isinstance(gap, (int, float)):
            continue
        by_driver.setdefault(code, []).append(gap)
    return [
        {
            "driver": code,
            "avgGapAheadSec": round(float(np.mean(gaps)), 3),
            "pctLapsCloseBehind": round(float(np.mean([g < 1.5 for g in gaps])), 3),
        }
        for code, gaps in by_driver.items()
        if gaps
    ]


def _fetch_laps(session_key: int, driver_code_by_number: dict[int, str]) -> list[dict]:
    """Real per-lap timing from OpenF1 - `lap_duration` per lap, used for both the fastest-lap
    field on each result row and `lapTimings`. Known, documented gap: OpenF1's lap records don't
    carry track *position* (confirmed live - the `laps` endpoint has no position field), and
    `/v1/position` only logs sparse position-*change* events (32 rows for an entire race, not one
    per lap) rather than a clean per-lap snapshot - matching a lap's completion timestamp to the
    nearest preceding position record is a real, error-prone join for uncertain value, not
    attempted here. `lapTimings.position` is always None on the OpenF1 path - an honest limitation,
    same pattern already used for other not-yet-derivable fields, not a fabricated guess. The positions
    come from Jolpica's per-lap data instead, merged in by fetch_races.with_jolpica_lap_positions (new
    rounds) and backfill_lap_positions (rounds already stored without them)."""
    rows = _get("laps", session_key=session_key)
    lap_timings = []
    fastest_by_driver: dict[str, float] = {}
    laps_by_driver: dict[str, list[dict]] = {}
    for r in rows:
        code = driver_code_by_number.get(r["driver_number"])
        duration = r.get("lap_duration")
        if code is None or r.get("lap_number") is None:
            continue
        laps_by_driver.setdefault(code, []).append(r)
        lap_timings.append(
            {
                "driver": code,
                "lapNumber": r["lap_number"],
                "position": None,
                "time": format_timedelta(pd.to_timedelta(duration, unit="s")) if duration else None,
            }
        )
        if duration is not None and (code not in fastest_by_driver or duration < fastest_by_driver[code]):
            fastest_by_driver[code] = duration
    return lap_timings, fastest_by_driver, laps_by_driver


# How far OpenF1's own session date may sit from FastF1's EventDate before the two are no longer
# considered the same event. A day either side absorbs the only real, benign sources of drift here
# (a timezone-boundary race - Las Vegas starts Saturday local, Sunday UTC - and FastF1 dating an
# event by its race day while OpenF1 dates the session by its UTC start), while staying far tighter
# than the smallest gap between two Grands Prix in the same country in a season, which is weeks.
_RACE_DATE_TOLERANCE_DAYS = 1


def _pick_race_session(sessions: list[dict], race_date: date | None) -> dict | None:
    """The one OpenF1 "Race" session that is actually THIS round.

    `country_name` alone does not identify a round: a country can host several Grands Prix in one
    season (Spain 2026 = Barcelona round 7 + Madrid round 14; Italy = Imola + Monza; the USA runs
    three), and taking the first "Race" match silently returned the *earlier* round's full
    classification for the later one - a real, confirmed corruption of 2026 round 14, which was
    written with round 7's winner and one of round 7's drivers. Matching on the event's own race
    date is what disambiguates them; if nothing lands within the tolerance, this returns None and
    the caller falls back to "no preliminary result yet", which is the honest answer - never a
    different race's results under this round's id.
    """
    races = [s for s in sessions if s.get("session_name") == "Race"]
    if not races:
        return None
    if race_date is None:
        # Nothing to disambiguate with. One candidate is unambiguous anyway; several is a guess,
        # and guessing here is precisely the bug this function exists to prevent.
        return races[0] if len(races) == 1 else None

    best, best_delta = None, None
    for s in races:
        start = s.get("date_start")
        if not start:
            continue
        delta = abs((datetime.fromisoformat(start).date() - race_date).days)
        if best_delta is None or delta < best_delta:
            best, best_delta = s, delta
    if best is None or best_delta > _RACE_DATE_TOLERANCE_DAYS:
        return None
    return best


def fetch_race_openf1(year: int, round_num: int, country: str, race_date, qualifying_grid: list[dict]) -> dict | None:
    """Same return shape as fetch_races.fetch_race() (session/results/weather/tireStints/
    trafficStats/safetyCarPeriods/tireCompoundPace/lapTimings), so build_and_push() has exactly one
    downstream code path regardless of which source produced it. Returns None (matching
    fetch_race()'s own contract) if no matching OpenF1 session exists yet, it has no result data, or
    the result fails `_validate()` - never a fabricated or partial classification.

    `race_date` is this round's own race day (FastF1's EventDate) and is what pins the OpenF1
    meeting to this specific round rather than to whichever round in the same country happens to
    come back first - see _pick_race_session().
    """
    try:
        sessions = _get("sessions", year=year, country_name=country)
        race_session = _pick_race_session(sessions, _as_date(race_date))
        if race_session is None:
            print(f"    openf1: no Race session in {country} {year} matching {race_date} - not guessing")
            return None
        session_key = race_session["session_key"]
        print(
            f"    openf1: matched meeting {race_session.get('meeting_key')} "
            f"({race_session.get('location')}, {race_session.get('date_start')}) for round {round_num}"
        )
        quali_session = next(
            (s for s in sessions if s.get("meeting_key") == race_session["meeting_key"] and s.get("session_name") == "Qualifying"),
            None,
        )

        race_end = datetime.fromisoformat(race_session["date_end"])
        if race_end.tzinfo is None:
            race_end = race_end.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)

        # Second, independent guard against the same failure mode _pick_race_session() already
        # guards against: a session that has not actually finished cannot have a real
        # classification, regardless of which meeting matched. This is what stops a *future*
        # matching bug (a new endpoint, a looser tolerance someone adds later) from repeating what
        # happened to 2026 round 14, where the wrong-but-already-finished meeting's classification
        # was accepted as this round's preliminary result before this round had even raced.
        if now < race_end:
            print(f"    openf1: matched session ends {race_end.isoformat()}, still {race_end - now} away - nothing to report yet")
            return None
        print(f"    openf1: session_result requested {now - race_end} after race end")

        session_result = _get("session_result", session_key=session_key)
        if not session_result:
            return None

        drivers = _get("drivers", session_key=session_key)
        driver_info = {d["driver_number"]: d for d in drivers}
        driver_code_by_number = {n: d.get("name_acronym") for n, d in driver_info.items()}

        grid_by_number: dict[int, int] = {}
        if quali_session is not None:
            grid = _get("starting_grid", session_key=quali_session["session_key"])
            grid_by_number = {g["driver_number"]: g["position"] for g in grid}
        grid_by_driver_code = {g["driver"]: g["gridPosition"] for g in qualifying_grid}

        lap_timings, fastest_by_driver, laps_by_driver = _fetch_laps(session_key, driver_code_by_number)

        results = []
        for row in sorted(
            session_result,
            key=lambda r: (r["position"] is None, r["position"] or 0, -(r.get("number_of_laps") or 0)),
        ):
            if row.get("dns"):
                print(f"    openf1: skipping car {row['driver_number']}, did not start")
                continue
            info = driver_info.get(row["driver_number"])
            if info is None:
                print(f"    openf1: skipping car {row['driver_number']}, no driver info")
                continue

            driver_code = info.get("name_acronym")
            gap = row.get("gap_to_leader")
            if row.get("dnf") or row.get("dsq"):
                status = "dnf"
            elif isinstance(gap, str):
                status = "lapped"
            else:
                status = "finished"

            fastest = fastest_by_driver.get(driver_code)
            results.append(
                {
                    "driver": driver_code,
                    "driverName": info.get("full_name"),
                    "team": info.get("team_name"),
                    "gridPosition": grid_by_number.get(row["driver_number"], grid_by_driver_code.get(driver_code)),
                    "finishPosition": row["position"],
                    "status": status,
                    "points": float(row.get("points") or 0),
                    "finishGapSec": round(gap, 3) if isinstance(gap, (int, float)) else None,
                    "fastestLapSec": round(fastest, 3) if fastest is not None else None,
                    "headshotUrl": info.get("headshot_url"),
                    "teamColor": (f"#{info['team_colour']}" if info.get("team_colour") else None),
                }
            )

        if not results:
            return None

        next_position = max((r["finishPosition"] for r in results if r["finishPosition"] is not None), default=0) + 1
        for r in results:
            if r["finishPosition"] is None:
                r["finishPosition"] = next_position
                next_position += 1

        error = _validate(results)
        if error:
            print(f"    openf1: rejecting result ({error}), not writing partial/bad data")
            return None

        # Only drivers actually classified in `results` (a DNS car skipped above still has a pre-race
        # row in OpenF1's /v1/stints, e.g. Bottas in 2026 round 20) may appear in stints, laps or
        # pace/traffic analytics, which must always reference drivers present in `race_results`.
        classified_codes = {r["driver"] for r in results}
        classified_code_by_number = {
            n: code for n, code in driver_code_by_number.items() if code in classified_codes
        }
        lap_timings = [t for t in lap_timings if t["driver"] in classified_codes]
        laps_by_driver = {d: laps for d, laps in laps_by_driver.items() if d in classified_codes}

        weather = _fetch_weather(session_key)
        stints_raw = _fetch_stints(session_key)
        tire_stints = _stints_to_tire_stints(stints_raw, classified_code_by_number)
        tire_compound_pace = _fetch_tire_compound_pace(stints_raw, laps_by_driver, classified_code_by_number)
        traffic_stats = _fetch_traffic_stats(session_key, classified_code_by_number)

        # Same convention fetch_race() already uses for FastF1's own race_control_messages: count
        # DEPLOYED events only, not the paired ENDING message, to avoid double-counting a period -
        # verified live that OpenF1's race_control uses the identical category/message convention
        # ("SafetyCar" category, "DEPLOYED" in the message text, e.g. "SAFETY CAR DEPLOYED" /
        # "VSC DEPLOYED").
        race_control = _get("race_control", session_key=session_key)
        safety_car_periods = sum(
            1 for r in race_control if r.get("category") == "SafetyCar" and "DEPLOYED" in (r.get("message") or "")
        )

        return {
            "session": "R",
            "results": results,
            "weather": weather,
            "tireStints": tire_stints,
            "trafficStats": traffic_stats,
            "safetyCarPeriods": safety_car_periods,
            "tireCompoundPace": tire_compound_pace,
            "lapTimings": lap_timings,
        }
    except Exception as exc:
        print(f"    openf1 fallback: not available ({exc})")
        return None


def parse_qualifying(session_result: list[dict], drivers: list[dict]) -> dict | None:
    """OpenF1 qualifying rows -> the same shape fetch_races.fetch_qualifying() returns
    ({session, grid, poleTimeSec}), or None if this doesn't read as a complete session.

    Each driver's time is their best in the last part they reached (Q3, else Q2, else Q1) - the
    same rule fetch_qualifying() applies to FastF1's frame - read from OpenF1's per-part
    `duration` list. Cars with no position (no time set) are skipped, as fetch_qualifying() does."""
    info = {d["driver_number"]: d for d in drivers}
    grid = []
    for row in sorted((r for r in session_result if r.get("position") is not None), key=lambda r: r["position"]):
        d = info.get(row["driver_number"])
        if d is None or not d.get("name_acronym"):
            print(f"    openf1: quali skipping car {row['driver_number']}, no driver info")
            continue
        durations = row.get("duration")
        parts = durations if isinstance(durations, list) else [durations]
        best = next((p for p in reversed(parts) if isinstance(p, (int, float))), None)
        grid.append(
            {
                "driver": d["name_acronym"],
                "driverName": d.get("full_name"),
                "team": d.get("team_name"),
                "gridPosition": int(row["position"]),
                "bestSec": best,
                "headshotUrl": d.get("headshot_url"),
                "teamColor": (f"#{d['team_colour']}" if d.get("team_colour") else None),
            }
        )
    codes = [g["driver"] for g in grid]
    if len(grid) < 10 or len(set(codes)) != len(codes) or [g["gridPosition"] for g in grid] != list(range(1, len(grid) + 1)):
        print(f"    openf1: qualifying rejected (incomplete or inconsistent: {len(grid)} cars)")
        return None
    pole = min((g["bestSec"] for g in grid if g["bestSec"] is not None), default=None)
    for g in grid:
        best = g.pop("bestSec")
        g["qualifyingGapSec"] = round(best - pole, 3) if best is not None and pole is not None else None
    return {"session": "Q", "grid": grid, "poleTimeSec": round(pole, 3) if pole is not None else None}


def fetch_qualifying_openf1(year: int, round_num: int, country: str, race_date) -> dict | None:
    """Qualifying for this round from OpenF1, available right after the session - long before
    Jolpica publishes (it updates once, on the Monday). Pinned to this round the same way as
    fetch_race_openf1(): the race session is matched by date first, and qualifying must belong to
    that same meeting and have ended."""
    try:
        sessions = _get("sessions", year=year, country_name=country)
        race_session = _pick_race_session(sessions, _as_date(race_date))
        if race_session is None:
            print(f"    openf1: no Race session in {country} {year} matching {race_date} - not guessing qualifying")
            return None
        quali = next(
            (s for s in sessions if s.get("meeting_key") == race_session["meeting_key"] and s.get("session_name") == "Qualifying"),
            None,
        )
        if quali is None:
            return None
        quali_end = datetime.fromisoformat(quali["date_end"])
        if quali_end.tzinfo is None:
            quali_end = quali_end.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) < quali_end:
            print(f"    openf1: qualifying ends {quali_end.isoformat()} - nothing to report yet")
            return None
        result = parse_qualifying(_get("session_result", session_key=quali["session_key"]), _get("drivers", session_key=quali["session_key"]))
        if result:
            print(f"    openf1: qualifying from meeting {quali.get('meeting_key')} ({quali.get('location')}), {len(result['grid'])} cars")
        return result
    except Exception as exc:
        print(f"    openf1: qualifying not available ({exc})")
        return None


# FastF1's practice labels -> OpenF1's session names. A sprint weekend has Practice 1 only.
_PRACTICE_SESSION_NAMES = {"FP1": "Practice 1", "FP2": "Practice 2", "FP3": "Practice 3"}

# How long after a practice session ends before its laps are read. A best lap is just a minimum, so
# unlike a race or qualifying classification (which has positions to check) nothing can tell a
# partial lap list from a complete one. Every run re-reads practice, so a session still inside this
# window is simply picked up by the next run.
_PRACTICE_SETTLE = timedelta(minutes=30)


def parse_practice(laps: list[dict], drivers: list[dict]) -> list[dict] | None:
    """Each driver's best lap of a practice session, fastest first, in the shape
    fetch_races.fetch_practice() stores ({driver, lapTimeSec, deltaToBestSec}) - or None if fewer
    than 10 drivers set a time.

    A driver's best is the minimum `lap_duration` over their laps, which is FastF1's own rule (the
    minimum of session.laps' LapTime, laps deleted for track limits included). session_result's
    `duration` is deliberately not used: it is the official classification time, which excludes
    deleted laps. Checked against the FastF1 data stored for 2026 Monza, Madrid and Baku FP1-3: the
    lap minimum matched all 198 drivers to the millisecond, while session_result differed in 3 of
    the 9 sessions (by up to 0.487s, and two drivers had no time at all)."""
    code_by_number = {d["driver_number"]: d.get("name_acronym") for d in drivers}
    best: dict[str, float] = {}
    for lap in laps:
        duration, code = lap.get("lap_duration"), code_by_number.get(lap.get("driver_number"))
        if code and isinstance(duration, (int, float)):
            best[code] = min(best.get(code, duration), duration)
    if len(best) < 10:
        print(f"    openf1: practice rejected (only {len(best)} drivers with a timed lap)")
        return None
    session_best = min(best.values())
    return [
        {"driver": code, "lapTimeSec": round(t, 3), "deltaToBestSec": round(t - session_best, 3)}
        for code, t in sorted(best.items(), key=lambda kv: (kv[1], kv[0]))
    ]


def fetch_practice_openf1(year: int, round_num: int, country: str, race_date, labels) -> dict[str, dict]:
    """{label: {session, bestLaps, weather}} for each of `labels` ("FP1"/"FP2"/"FP3") that this
    round has and that has finished - the same shape as fetch_races.fetch_practice(), which loads
    nothing on GitHub's runners. Pinned to this round like the other fetchers here: the race session
    is matched by date, and practice must belong to that same meeting. For 2026 that is not
    theoretical: OpenF1 also lists the cancelled April Sakhir weekend and both February test weeks
    under "Bahrain", all with sessions of type Practice."""
    try:
        sessions = _get("sessions", year=year, country_name=country)
        race_session = _pick_race_session(sessions, _as_date(race_date))
    except Exception as exc:
        print(f"    openf1: practice not available ({exc})")
        return {}
    if race_session is None:
        print(f"    openf1: no Race session in {country} {year} matching {race_date} - not guessing practice")
        return {}
    out = {}
    for label in labels:
        session = next(
            (
                s
                for s in sessions
                if s.get("meeting_key") == race_session["meeting_key"] and s.get("session_name") == _PRACTICE_SESSION_NAMES[label]
            ),
            None,
        )
        if session is None:
            continue  # FP2/FP3 on a sprint weekend
        try:
            end = datetime.fromisoformat(session["date_end"])
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) < end + _PRACTICE_SETTLE:
                print(f"    openf1: {label} ends {end.isoformat()} - not read until {_PRACTICE_SETTLE} after that")
                continue
            key = session["session_key"]
            best_laps = parse_practice(_get("laps", session_key=key), _get("drivers", session_key=key))
            if best_laps:
                out[label] = {"session": label, "bestLaps": best_laps, "weather": _fetch_weather(key)}
                print(f"    openf1: {label} from meeting {session.get('meeting_key')} ({session.get('location')}), {len(best_laps)} drivers")
        except Exception as exc:  # one session failing must not cost the others
            print(f"    openf1: {label} not available ({exc})")
    return out


def parse_sprint(session_result: list[dict], drivers: list[dict]) -> list[dict] | None:
    """OpenF1's sprint session_result -> preliminary sprint classification rows
    ({driver, driverName, team, gridPosition, finishPosition, status, points, finishGapSec}), or None
    if this doesn't read as a complete session. Same status rules as fetch_race_openf1(). A car
    OpenF1 leaves without a position (retired, not classified) is placed after the classified ones,
    which is how the official classification numbers them: checked against Jolpica for the 2026
    Zandvoort sprint, every position and every point matched, Hulkenberg in 22nd included."""
    info = {d["driver_number"]: d for d in drivers}
    rows = []
    for r in sorted(session_result, key=lambda r: (r["position"] is None, r["position"] or 0, -(r.get("number_of_laps") or 0))):
        if r.get("dns"):
            continue
        d = info.get(r["driver_number"])
        if d is None or not d.get("name_acronym"):
            print(f"    openf1: sprint skipping car {r['driver_number']}, no driver info")
            continue
        gap = r.get("gap_to_leader")
        status = "dnf" if (r.get("dnf") or r.get("dsq")) else ("lapped" if isinstance(gap, str) else "finished")
        rows.append(
            {
                "driver": d["name_acronym"],
                "driverName": d.get("full_name"),
                "team": d.get("team_name"),
                "gridPosition": None,
                "finishPosition": r["position"],
                "status": status,
                "points": float(r.get("points") or 0),
                "finishGapSec": round(gap, 3) if isinstance(gap, (int, float)) else None,
            }
        )
    next_position = max((r["finishPosition"] for r in rows if r["finishPosition"] is not None), default=0) + 1
    for r in rows:
        if r["finishPosition"] is None:
            r["finishPosition"] = next_position
            next_position += 1
    error = _validate(rows) if len(rows) >= 10 else f"only {len(rows)} cars"
    if error:
        print(f"    openf1: sprint rejected ({error})")
        return None
    return rows


def fetch_sprint_openf1(year: int, round_num: int, country: str, race_date) -> list[dict] | None:
    """This round's sprint from OpenF1, available right after the session - Jolpica publishes the
    official one with the Grand Prix, on the Monday. Pinned like the other fetchers here: the race
    session is matched by date and the sprint must belong to that same meeting and have ended.
    None on a weekend without a sprint."""
    try:
        sessions = _get("sessions", year=year, country_name=country)
        race_session = _pick_race_session(sessions, _as_date(race_date))
        if race_session is None:
            print(f"    openf1: no Race session in {country} {year} matching {race_date} - not guessing the sprint")
            return None
        sprint = next(
            (s for s in sessions if s.get("meeting_key") == race_session["meeting_key"] and s.get("session_name") == "Sprint"),
            None,
        )
        if sprint is None:
            return None
        end = datetime.fromisoformat(sprint["date_end"])
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) < end:
            print(f"    openf1: sprint ends {end.isoformat()} - nothing to report yet")
            return None
        rows = parse_sprint(_get("session_result", session_key=sprint["session_key"]), _get("drivers", session_key=sprint["session_key"]))
        if rows:
            print(f"    openf1: sprint from meeting {sprint.get('meeting_key')} ({sprint.get('location')}), {len(rows)} cars")
        return rows
    except Exception as exc:
        print(f"    openf1: sprint not available ({exc})")
        return None

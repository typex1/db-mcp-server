# tools/timetable_tools.py
"""
Timetable-related MCP tools for the Deutsche Bahn API, backed by the
DB InfraGO **OpenBoards** API (POST /departures, POST /arrivals).

OpenBoards replaces the deprecated Timetables API (/plan, /rchg, /fchg). The
two APIs are not equivalent:

- Timetables returned the *planned* hour slice (today only) and separate
  *change* feeds. OpenBoards returns one departure (or arrival) board for a
  time window (max 8 h) that already merges schedule and real-time data, for
  any day (past days carry real times, future days schedule only).
- Timetables /rchg ("changes that became known in the last 2 minutes") has no
  counterpart; OpenBoards carries no change timestamps. `get_live_board`
  (next N minutes, real-time) is the closest replacement.
- OpenBoards is JSON and normalises IDs into lookup tables (stopPlaces,
  administrations, messages). `_normalize_board` resolves those so the LLM
  gets flat, self-describing stop entries.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from utils import tool_error_handler, fetch_from_db_api
from config import BASE_URL_OPENBOARDS

# Import MCP instance from shared module
from server_instance import mcp

# --- OpenBoards API Tools ---

BOARDS = ("departures", "arrivals")
MAX_WINDOW_HOURS = 8          # OpenBoards rejects longer windows with HTTP 400
MAX_ENTRIES_PER_TYPE = 50     # API maximum per transport type
LANGUAGES = ["deu", "eng"]    # Texts come as {"de": ..., "en": ...}; DB publishes English only for some notes
MESSAGE_MAX_CHARS = 300


def _berlin_tz():
    """Europe/Berlin if tz data is available, else the machine's local zone."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Europe/Berlin")
    except Exception:  # pragma: no cover - missing tzdata on exotic platforms
        return datetime.now().astimezone().tzinfo


def _parse_date(date: str) -> datetime:
    """Accept YYMMDD (Timetables legacy), YYYYMMDD or YYYY-MM-DD."""
    value = (date or "").strip()
    for fmt in ("%y%m%d", "%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    raise ValueError(f"date must be YYMMDD (e.g. 261126), YYYYMMDD or YYYY-MM-DD, got {date!r}")


def _parse_hour(hour: str) -> int:
    """Accept 'HH', 'H' or 'HH:MM' (minutes are ignored, slices are hourly)."""
    value = str(hour or "").strip().split(":")[0]
    if not value.isdigit() or not 0 <= int(value) <= 23:
        raise ValueError(f"hour must be HH in 24h format (00-23), got {hour!r}")
    return int(value)


def _validate_board(board: str) -> str:
    value = (board or "departures").strip().lower()
    if value not in BOARDS:
        raise ValueError(f"board must be one of {BOARDS}, got {board!r}")
    return value


def _validate_eva(eva_number: str) -> str:
    value = str(eva_number or "").strip()
    if not value.isdigit():
        raise ValueError(f"eva_number must be a numeric EVA number such as 8000105, got {eva_number!r}")
    return value


async def _fetch_board(eva_number: str, board: str, start: datetime, end: datetime) -> Dict[str, Any]:
    """POST one OpenBoards request for a single station and time window."""
    if end <= start:
        raise ValueError("time window end must be after start")
    if end - start > timedelta(hours=MAX_WINDOW_HOURS):
        raise ValueError(f"time window must not exceed {MAX_WINDOW_HOURS} hours")
    body = {
        "stopPlaceOrStation": {"evaNumbers": [eva_number]},
        "timeWindow": {"timeStart": start.isoformat(), "timeEnd": end.isoformat()},
        "maxEntriesPerTransportType": MAX_ENTRIES_PER_TYPE,
        "maxViaStops": 3,
        "sortBy": "TIME_SCHEDULE",
        "languages": LANGUAGES,
    }
    url = f"{BASE_URL_OPENBOARDS}/{board}"
    response = await fetch_from_db_api(url, json_body=body)
    return response if isinstance(response, dict) else {}


def _minutes_between(later: Optional[str], earlier: Optional[str]) -> Optional[int]:
    if not later or not earlier:
        return None
    try:
        delta = datetime.fromisoformat(later) - datetime.fromisoformat(earlier)
    except ValueError:
        return None
    return int(round(delta.total_seconds() / 60))


def _build_lookups(response: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Resolve the de-duplicated reference tables of an OpenBoards response."""
    names: Dict[str, str] = {}
    for place in response.get("stopPlaces") or []:
        localized = place.get("localizedNames") or []
        if localized:
            names[place.get("evaNumber")] = localized[0].get("name", "")

    operators: Dict[str, str] = {}
    for admin in response.get("administrations") or []:
        operators[admin.get("administrationId")] = admin.get("operatorName") or admin.get("operatorCode", "")

    # Only passenger-relevant texts: disruptions, free-text notes and delay
    # causes. Journey attributes (bike spaces, bistro...) and quality
    # deviations (WiFi down) are skipped to keep tool results compact.
    # Each message becomes {"de": text, "en": text}; "en" is only present when
    # DB delivers an English version (most disruption texts are German only).
    messages: Dict[int, Dict[str, str]] = {}
    container = response.get("messages") or {}
    lang_keys = {"deu": "de", "eng": "en"}
    for kind in ("disruptions", "notes", "risCauseCodes"):
        for msg in container.get(kind) or []:
            texts: Dict[str, str] = {}
            for desc in msg.get("descriptions") or []:
                key = lang_keys.get(desc.get("language"))
                text = desc.get("textShort") or desc.get("text") or ""
                if key and text and key not in texts:
                    if len(text) > MESSAGE_MAX_CHARS:
                        text = text[: MESSAGE_MAX_CHARS - 1] + "…"
                    texts[key] = text
            if texts:
                messages[msg.get("messageID")] = texts

    return {"names": names, "operators": operators, "messages": messages}


def _normalize_entry(entry: Dict[str, Any], board: str, lookups: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Flatten one OpenBoards departure/arrival into an LLM-friendly stop dict."""
    names = lookups["names"]
    transport = entry.get("transport") or {}
    journey = entry.get("journeyInfo") or {}

    scheduled_time = entry.get("timeSchedule")
    actual_time = entry.get("time")
    scheduled_platform = (entry.get("platformSchedule") or {}).get("name")
    actual_platform = (entry.get("platform") or {}).get("name")

    origin_eva = (journey.get("origin") or {}).get("evaNumber")
    destination_eva = (journey.get("destination") or {}).get("evaNumber")
    via = sorted(transport.get("via") or [], key=lambda v: v.get("displayPriority", 99))

    stop: Dict[str, Any] = {
        "type": "departure" if board == "departures" else "arrival",
        "train": transport.get("journeyDescription"),
        "line": (transport.get("line") or {}).get("name"),
        "category": transport.get("category"),
        "train_number": transport.get("journeyNumber"),
        "transport_type": transport.get("type"),
        "operator": lookups["operators"].get(transport.get("administrationId")),
        "origin": names.get(origin_eva, origin_eva),
        "destination": names.get(destination_eva, destination_eva),
        "via": [names.get(v.get("evaNumber"), v.get("evaNumber")) for v in via],
        "stop_place": names.get(entry.get("evaNumber"), entry.get("evaNumber")),
        "scheduled_time": scheduled_time,
        "time": actual_time,
        "time_type": entry.get("timeType"),  # SCHEDULE, PREVIEW (forecast) or REAL
        "delay_minutes": _minutes_between(actual_time, scheduled_time),
        "scheduled_platform": scheduled_platform,
        "platform": actual_platform,
        "platform_changed": bool(scheduled_platform and actual_platform and scheduled_platform != actual_platform),
        "cancelled": bool(entry.get("cancelled")),
        "journey_cancelled": bool(journey.get("journeyCancelled")),
        "additional_stop": bool(entry.get("additional")),
    }

    if transport.get("replacementTransport"):
        stop["replacement_transport"] = transport["replacementTransport"].get("realType")
    for key in ("replacedBy", "replacementFor"):
        refs = entry.get(key) or []
        if refs:
            stop[key] = [r.get("journeyDescription") for r in refs]

    texts = [lookups["messages"][mid] for mid in entry.get("messages") or [] if mid in lookups["messages"]]
    if texts:
        stop["messages"] = texts

    return stop


def _has_deviation(stop: Dict[str, Any]) -> bool:
    """True if the entry differs from the schedule or carries a disruption text."""
    delay = stop.get("delay_minutes") or 0
    return bool(
        stop.get("cancelled")
        or stop.get("journey_cancelled")
        or stop.get("additional_stop")
        or stop.get("platform_changed")
        or delay != 0
        or stop.get("messages")
        or stop.get("replacedBy")
    )


def _normalize_board(
    response: Any,
    board: str,
    eva_number: str,
    start: datetime,
    end: datetime,
    empty_note: str,
    only_deviations: bool = False,
) -> Dict[str, Any]:
    """
    Turn an OpenBoards response into the documented
    {station, eva, board, time_window, stops, note?} shape.

    An unknown EVA number or an empty window yields HTTP 200 with an empty list;
    both must not leak out as None, otherwise the MCP SDK's output validation
    fails with an opaque "Error executing tool ..." message.
    """
    response = response if isinstance(response, dict) else {}
    lookups = _build_lookups(response)
    entries = response.get(board) or []

    stops = [_normalize_entry(e, board, lookups) for e in entries if isinstance(e, dict)]
    total = len(stops)
    if only_deviations:
        stops = [s for s in stops if _has_deviation(s)]

    # Prefer the station (Bahnhof) name; fall back to the stop place names. The
    # requested EVA itself may not appear in stopPlaces because OpenBoards
    # expands a request to all stop places of the interchange area.
    station_name = None
    for station in response.get("stations") or []:
        localized = station.get("localizedNames") or []
        if localized and localized[0].get("name"):
            station_name = localized[0]["name"]
            break
    if not station_name:
        considered = (response.get("meta") or {}).get("consideredStopPlaces") or []
        for eva in [eva_number] + considered:
            if eva in lookups["names"]:
                station_name = lookups["names"][eva]
                break

    result: Dict[str, Any] = {
        "station": station_name or eva_number,
        "eva": eva_number,
        "board": board,
        "time_window": {"start": start.isoformat(), "end": end.isoformat()},
        "stops": stops,
    }
    if only_deviations:
        result["entries_checked"] = total

    truncated = (response.get("meta") or {}).get("truncatedTransportTypes") or []
    if truncated:
        result["truncated_transport_types"] = truncated
        result["note"] = (
            f"More than {MAX_ENTRIES_PER_TYPE} entries exist for {', '.join(truncated)} in this window; "
            "only the first ones are listed. Use a shorter time window to see all."
        )

    # Station-level disruption texts not attached to any single train.
    station_messages = [
        lookups["messages"][mid]
        for mid in response.get("disruptionCommunications") or []
        if mid in lookups["messages"]
    ]
    if station_messages:
        result["station_messages"] = station_messages

    if not stops:
        result["note"] = empty_note

    return result


@mcp.tool()
@tool_error_handler
async def get_planned_timetable(eva_number: str, date: str, hour: str, board: str = "departures") -> Dict[str, Any]:
    """
    Get the timetable for a station for one hour slice on a given date. Returns the departure (or arrival) board for that hour including scheduled times and platforms, plus real-time data when the hour is today.

    Use this to answer "which trains leave/arrive at X on <date> around <hour>". Any date works: past days return what actually happened (time_type REAL), today returns forecasts (PREVIEW), future days (weeks ahead) return the schedule (SCHEDULE).

    Args:
        eva_number: Station EVA number (get from get_station_by_name, e.g. "8000105" for Frankfurt (Main) Hbf)
        date: Date as YYMMDD (e.g. "261126" for 26 Nov 2026); YYYYMMDD and YYYY-MM-DD are accepted too
        hour: Hour in HH format, 24-hour clock, local German time (e.g. "14" for 2-3 PM)
        board: "departures" (default) or "arrivals"

    Returns:
        Dictionary with:
        - station, eva, board, time_window
        - stops: list of trains, each with train (e.g. "ICE 1234"), line, category, operator,
          origin, destination, via, stop_place, scheduled_time, time, time_type, delay_minutes,
          scheduled_platform, platform, platform_changed, cancelled, additional_stop, messages
        - note: only present when stops is empty or the list was truncated; explains why
        - messages entries are {"de": "...", "en": "..."}; "en" only where DB provides English
          (station names and most disruption texts exist in German only)

    Examples:
        - get_planned_timetable("8000105", "261126", "14") → Frankfurt Hbf departures 14:00-15:00
        - get_planned_timetable("8011160", "261127", "08", "arrivals") → Berlin Hbf arrivals 8-9 AM
        - get_planned_timetable("8000261", "2026-12-24", "18") → München Hbf departures on Christmas Eve

    Notes:
        - One call covers exactly one hour. The window applies to the best known time, so a
          delayed train scheduled 13:55 shows up in the 14:00 slice once it is forecast after 14:00
        - A station request is expanded to all stop places of that station (e.g. Frankfurt Hbf
          and Frankfurt Hbf (tief)); stop_place tells which one
        - Use get_live_board for "right now" and get_full_timetable_changes for deviations only
    """
    eva_number = _validate_eva(eva_number)
    board = _validate_board(board)
    day = _parse_date(date)
    start = datetime(day.year, day.month, day.day, _parse_hour(hour), tzinfo=_berlin_tz())
    end = start + timedelta(hours=1)

    response = await _fetch_board(eva_number, board, start, end)
    return _normalize_board(
        response,
        board,
        eva_number,
        start,
        end,
        "The DB OpenBoards API returned no "
        f"{board} for this station in the hour starting {start.isoformat()}. "
        "Check the EVA number (unknown numbers return an empty board, e.g. use 8000105 for Frankfurt Hbf), "
        "try another hour, or the other board (departures/arrivals).",
    )


@mcp.tool()
@tool_error_handler
async def get_live_board(eva_number: str, board: str = "departures", minutes: int = 30) -> Dict[str, Any]:
    """
    Get the live departure or arrival board for a station: all trains in the next N minutes with real-time times, platforms, delays and cancellations.

    This is the "station display board" view and the right tool for "what is happening at X right now", "when is the next train to Y" and "are there delays at X at the moment". It replaces the former get_recent_timetable_changes tool.

    Args:
        eva_number: Station EVA number (get from get_station_by_name)
        board: "departures" (default) or "arrivals"
        minutes: Length of the window starting now, 1-480 (default 30)

    Returns:
        Same shape as get_planned_timetable: {station, eva, board, time_window, stops, note?}.
        Each stop has time_type PREVIEW (forecast) or SCHEDULE (no real-time data yet),
        delay_minutes, platform_changed, cancelled and messages (disruption texts, delay reasons).

    Examples:
        - get_live_board("8000105") → next 30 minutes of departures at Frankfurt Hbf
        - get_live_board("8000105", "arrivals", 60) → arrivals within the next hour
        - get_live_board("8011160", "departures", 15) → Berlin Hbf, next 15 minutes

    Notes:
        - Updated by DB in near real time; no "changed in the last 2 minutes" diff exists in OpenBoards
        - At large hubs 30 minutes already means 40+ trains; keep the window short
        - Use get_full_timetable_changes to list only trains with deviations
    """
    eva_number = _validate_eva(eva_number)
    board = _validate_board(board)
    if not isinstance(minutes, int) or not 1 <= minutes <= MAX_WINDOW_HOURS * 60:
        raise ValueError(f"minutes must be between 1 and {MAX_WINDOW_HOURS * 60}, got {minutes!r}")
    start = datetime.now(_berlin_tz()).replace(second=0, microsecond=0)
    end = start + timedelta(minutes=minutes)

    response = await _fetch_board(eva_number, board, start, end)
    return _normalize_board(
        response,
        board,
        eva_number,
        start,
        end,
        f"The DB OpenBoards API lists no {board} at this station in the next {minutes} minutes. "
        "Check the EVA number (unknown numbers return an empty board), or widen the window with `minutes`.",
    )


@mcp.tool()
@tool_error_handler
async def get_full_timetable_changes(eva_number: str, hours: int = 1, board: str = "departures") -> Dict[str, Any]:
    """
    Get all currently known timetable changes for a station: delays, cancellations, platform changes, extra stops, replacement trains and disruption messages for trains in the next N hours.

    This filters the live board down to trains that deviate from the schedule, so the agent can summarise the service situation without reading every on-time train. Changes are only known for the near future (DB publishes forecasts a few hours ahead).

    Args:
        eva_number: Station EVA number (get from get_station_by_name)
        hours: Look-ahead window starting now, 1-8 (default 1)
        board: "departures" (default) or "arrivals"

    Returns:
        {station, eva, board, time_window, entries_checked, stops, station_messages?, note?}
        - entries_checked: how many trains were in the window in total
        - stops: only the trains with a deviation (delay_minutes != 0, cancelled, platform_changed,
          additional_stop, replacedBy or messages)
        - station_messages: disruption texts for the station that are not tied to one train
        - note: only present when stops is empty and explains the likely reason

    Examples:
        - get_full_timetable_changes("8000105") → deviations at Frankfurt Hbf in the next hour
        - get_full_timetable_changes("8011160", 4, "arrivals") → Berlin Hbf arrivals, next 4 hours

    Notes:
        - Small delays (1-2 minutes) are included; filter by delay_minutes if you only want significant ones
        - An empty stops list with entries_checked > 0 means everything runs as scheduled
        - The API caps each transport type at 50 entries per call; at big hubs windows over
          1-2 hours get truncated (see note). Prefer several short windows over one long one
        - For the full board including on-time trains use get_live_board
    """
    eva_number = _validate_eva(eva_number)
    board = _validate_board(board)
    if not isinstance(hours, int) or not 1 <= hours <= MAX_WINDOW_HOURS:
        raise ValueError(f"hours must be between 1 and {MAX_WINDOW_HOURS}, got {hours!r}")
    start = datetime.now(_berlin_tz()).replace(second=0, microsecond=0)
    end = start + timedelta(hours=hours)

    response = await _fetch_board(eva_number, board, start, end)
    result = _normalize_board(
        response,
        board,
        eva_number,
        start,
        end,
        "",
        only_deviations=True,
    )
    if not result["stops"]:
        if result.get("entries_checked"):
            result["note"] = (
                f"All {result['entries_checked']} {board} at this station in the next {hours} hour(s) "
                "run as scheduled: no delays, cancellations or platform changes are currently known."
            )
        else:
            result["note"] = (
                f"The DB OpenBoards API lists no {board} at this station in the next {hours} hour(s). "
                "Check the EVA number (unknown numbers return an empty board, e.g. use 8000105 for Frankfurt Hbf)."
            )
    return result

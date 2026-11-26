# prompts/travel_prompts.py
"""
Travel-related MCP prompts for Deutsche Bahn services
"""

# Import MCP instance from shared module
from server_instance import mcp
from tools.station_tools import get_station_by_name, get_stations_by_position
from tools.timetable_tools import get_live_board, get_full_timetable_changes, _fetch_board, _normalize_board, _parse_date, _berlin_tz
from tools.parking_tools import get_parking_by_station, get_parking_prognoses
from tools.facility_tools import find_facilities

# --- MCP Prompts ---

@mcp.prompt(
    name="accessibility_check",
    title="Check Route Accessibility & Barrier-Free Travel",
    description="Verify if barrier-free travel is possible between two German railway stations by checking elevator and escalator status. Essential for travelers with mobility aids, wheelchairs, or heavy luggage. Provides real-time facility status and alternative route suggestions."
)
async def accessibility_check_prompt(start_station: str, end_station: str):
    """Check accessibility for travel between two stations"""
    
    # Find station numbers for both stations
    start_station_search = await get_station_by_name(name=start_station, limit=1)
    end_station_search = await get_station_by_name(name=end_station, limit=1)
    
    if not start_station_search or not end_station_search:
        return [{"role": "user", "content": {"type": "text", "text": "Error: One or both stations could not be found."}}]
    
    start_station_number = start_station_search[0].number
    end_station_number = end_station_search[0].number
    
    # Find elevators at both stations
    start_facilities = await find_facilities(station_number=start_station_number, type='ELEVATOR')
    end_facilities = await find_facilities(station_number=end_station_number, type='ELEVATOR')
    
    # Check for inactive elevators
    inactive_start = [f.description for f in start_facilities if f.state == 'INACTIVE']
    inactive_end = [f.description for f in end_facilities if f.state == 'INACTIVE']
    
    # Build the response message
    summary = f"Accessibility Check for Route: {start_station} → {end_station}\\n\\n"
    
    if not inactive_start:
        summary += f"✅ {start_station}: All elevators operational\\n"
    else:
        summary += f"⚠️ {start_station}: {len(inactive_start)} elevator(s) out of service:\\n"
        for elevator in inactive_start:
            summary += f"   • {elevator}\\n"
    
    if not inactive_end:
        summary += f"✅ {end_station}: All elevators operational\\n"
    else:
        summary += f"⚠️ {end_station}: {len(inactive_end)} elevator(s) out of service:\\n"
        for elevator in inactive_end:
            summary += f"   • {elevator}\\n"
    
    summary += "\\n"
    if inactive_start or inactive_end:
        summary += "🚨 **Barrier-free travel may be impacted**\\n"
        summary += "• Check with station staff for alternative access\\n"
        summary += "• Consider requesting assistance via DB Mobility Service\\n"
        summary += "• Allow extra time for alternative routes\\n"
    else:
        summary += "✅ **Barrier-free travel should be possible**\\n"
        summary += "• All elevators at both stations are operational\\n"
        summary += "• Standard accessibility features available\\n"
    
    return [{"role": "user", "content": {"type": "text", "text": summary}}]

@mcp.prompt(
    name="parking_prognosis", 
    title="Parking Availability Forecast at Train Stations",
    description="Get parking space availability predictions for German train stations up to 2 hours in advance. Perfect for Park & Ride planning and avoiding overcrowded parking facilities. Includes predictions for different parking types (garage, outdoor, disabled spaces)."
)
async def parking_prognosis_prompt(station_name: str, datetime: str):
    """Get parking availability forecast for a station"""
    
    # Find station ID
    station_search = await get_station_by_name(name=station_name, limit=1)
    if not station_search or not station_search[0].evaNumbers:
        return [{"role": "user", "content": {"type": "text", "text": f"Error: Station {station_name} could not be found or has no EVA number."}}]
    
    stop_place_id = str(station_search[0].evaNumbers[0].number)
    
    # Find parking facilities
    parking_facilities = await get_parking_by_station(stop_place_id=stop_place_id)
    if not parking_facilities:
        return [{"role": "user", "content": {"type": "text", "text": f"No parking facilities found at {station_name}."}}]
    
    summary = f"Parking Forecast for {station_name} at {datetime}:\\n\\n"
    
    found_prognosis = False
    for facility in parking_facilities:
        if facility.hasPrognosis:
            try:
                prognoses = await get_parking_prognoses(facility_id=facility.id, datetime=datetime)
                if prognoses and len(prognoses) > 0:
                    found_prognosis = True
                    facility_name = facility.name[0]['text'] if facility.name else f"Facility {facility.id}"
                    
                    # Extract prognosis information
                    prognosis = prognoses[0].get('prognosis', {})
                    if 'text' in prognosis:
                        summary += f"🅿️ **{facility_name}**\\n"
                        summary += f"   Forecast: {prognosis['text']}\\n\\n"
            except Exception as e:
                continue
    
    if not found_prognosis:
        summary += "ℹ️ No parking forecasts available for this station at the requested time.\\n"
        summary += "\\n**Available Parking Facilities:**\\n"
        for facility in parking_facilities[:3]:  # Show first 3
            facility_name = facility.name[0]['text'] if facility.name else f"Facility {facility.id}"
            summary += f"• {facility_name}\\n"
    
    return [{"role": "user", "content": {"type": "text", "text": summary}}]

def _msg_text(message) -> str:
    """Render a bilingual {"de","en"} message as 'German / English' (or whichever exists)."""
    if isinstance(message, dict):
        return " / ".join(t for t in (message.get("de"), message.get("en")) if t)
    return str(message)


def _format_stop_line(stop: dict) -> str:
    """One compact line for a normalised OpenBoards stop entry."""
    train = stop.get("train") or stop.get("line") or "?"
    direction = stop.get("destination") if stop.get("type") == "departure" else stop.get("origin")
    arrow = "to" if stop.get("type") == "departure" else "from"
    sched = (stop.get("scheduled_time") or "")[11:16]
    platform = stop.get("platform") or stop.get("scheduled_platform") or "?"
    line = f"{sched} **{train}** {arrow} {direction} (Platform {platform})"
    if stop.get("cancelled") or stop.get("journey_cancelled"):
        return f"❌ {line}: CANCELLED"
    delay = stop.get("delay_minutes") or 0
    if delay:
        line = f"⏰ {line}: {delay:+d} min"
    elif stop.get("platform_changed"):
        line = f"🚉 {line}: platform change {stop.get('scheduled_platform')} → {stop.get('platform')}"
    else:
        line = f"🚂 {line}"
    if stop.get("platform_changed") and delay:
        line += f", platform {stop.get('scheduled_platform')} → {stop.get('platform')}"
    return line


@mcp.prompt(
    name="live_departures",
    title="Live Departure Board, Delays & Service Disruptions",
    description="Show the live departure board of a German railway station for the next 30 minutes: real-time departure times, delays, cancellations and platform changes. Essential for current travel situations and real-time journey adjustments."
)
async def live_departures_prompt(station_name: str):
    """Get the live departure board for a station"""
    
    station_search = await get_station_by_name(name=station_name, limit=1)
    if not station_search:
        return [{"role": "user", "content": {"type": "text", "text": f"Error: Station {station_name} could not be found in the station database."}}]
    
    # Get main EVA number from StaDa station
    main_eva = None
    for eva in station_search[0].evaNumbers:
        if eva.isMain:
            main_eva = eva.number
            break
    if not main_eva:
        return [{"role": "user", "content": {"type": "text", "text": f"Error: No EVA number found for {station_name}."}}]
    eva_number = str(main_eva)
    board = await get_live_board(eva_number=eva_number, board="departures", minutes=30)
    
    if not board.get("stops"):
        return [{"role": "user", "content": {"type": "text", "text": f"ℹ️ No departures listed for {station_name} in the next 30 minutes. {board.get('note', '')}"}}]
    
    summary = f"🚉 Live Departures at {board.get('station', station_name)} (next 30 minutes):\n\n"
    
    for stop in board["stops"][:15]:  # Limit to 15 departures
        summary += _format_stop_line(stop) + "\n"
    
    deviations = [s for s in board["stops"] if s.get("cancelled") or (s.get("delay_minutes") or 0) >= 5 or s.get("platform_changed")]
    summary += f"\n{len(deviations)} of {len(board['stops'])} departures with cancellations, delays >= 5 min or platform changes."
    for text in board.get("station_messages", [])[:3]:
        summary += f"\nℹ️ {_msg_text(text)}"
    summary += "\n\n💡 Times are real-time forecasts from DB OpenBoards; check departure boards for the most current information."
    
    return [{"role": "user", "content": {"type": "text", "text": summary}}]

@mcp.prompt(
    name="planned_timetable_window",
    title="Train Schedule for Specific Time Window",
    description="Display all trains departing/arriving within a specific time period at a German railway station. Perfect for planning connections, finding the best departure time, or checking available options during your preferred travel window."
)
async def planned_timetable_window_prompt(station_name: str, date: str, start_time: str, end_time: str):
    """Get planned timetable for a specific time window"""
    
    station_search = await get_station_by_name(name=station_name, limit=1)
    if not station_search:
        return [{"role": "user", "content": {"type": "text", "text": f"Error: Station {station_name} could not be found in timetable database."}}]
    
    # Get main EVA number from StaDa station
    main_eva = None
    for eva in station_search[0].evaNumbers:
        if eva.isMain:
            main_eva = eva.number
            break
    if not main_eva:
        return [{"role": "user", "content": {"type": "text", "text": f"Error: No EVA number found for {station_name}."}}]
    eva_number = str(main_eva)
    
    # OpenBoards takes an arbitrary window (max 8 h), so query exactly the requested span.
    from datetime import datetime, timedelta
    try:
        day = _parse_date(date)
        tz = _berlin_tz()
        start_dt = datetime.strptime(start_time.strip(), "%H:%M" if ":" in start_time else "%H%M").replace(year=day.year, month=day.month, day=day.day, tzinfo=tz)
        end_dt = datetime.strptime(end_time.strip(), "%H:%M" if ":" in end_time else "%H%M").replace(year=day.year, month=day.month, day=day.day, tzinfo=tz)
    except ValueError as e:
        return [{"role": "user", "content": {"type": "text", "text": f"Error: invalid date/time ({e}). Use date=YYMMDD and times as HHMM or HH:MM."}}]
    if end_dt <= start_dt or end_dt - start_dt > timedelta(hours=8):
        return [{"role": "user", "content": {"type": "text", "text": "Error: end_time must be after start_time and the window must not exceed 8 hours."}}]
    
    try:
        response = await _fetch_board(eva_number, "departures", start_dt, end_dt)
    except Exception as e:
        return [{"role": "user", "content": {"type": "text", "text": f"❌ Error retrieving timetable: {e}"}}]
    timetable = _normalize_board(response, "departures", eva_number, start_dt, end_dt, "no departures in window")
    
    if not timetable.get("stops"):
        return [{"role": "user", "content": {"type": "text", "text": f"No scheduled departures found for {station_name} between {start_time} and {end_time} on {date}."}}]
    
    summary = f"🚂 Scheduled Departures at {timetable.get('station', station_name)}\n"
    summary += f"📅 {start_dt.strftime('%Y-%m-%d')} from {start_dt.strftime('%H:%M')} to {end_dt.strftime('%H:%M')}:\n\n"
    
    for stop in timetable["stops"]:
        summary += _format_stop_line(stop) + "\n"
    
    if timetable.get("note"):
        summary += f"\nℹ️ {timetable['note']}"
    
    return [{"role": "user", "content": {"type": "text", "text": summary}}]

@mcp.prompt(
    name="station_services",
    title="Complete Station Information & Services",
    description="Get comprehensive information about a German railway station including all available services, facilities, contact details, and amenities. Perfect for trip planning and understanding what's available at your departure or destination station."
)
async def station_services_prompt(station_name: str):
    """Get comprehensive station information"""
    
    # Search for the station
    station_search = await get_station_by_name(name=station_name, limit=1)
    if not station_search:
        return [{"role": "user", "content": {"type": "text", "text": f"Error: Station '{station_name}' could not be found."}}]
    
    station = station_search[0]
    
    # Build comprehensive station information
    summary = f"🏢 **{station.name}** - Complete Station Guide\\n\\n"
    
    # Basic information
    summary += f"📍 **Location:** {station.mailingAddress.city if station.mailingAddress else 'N/A'}\\n"
    summary += f"🏷️ **Category:** {station.category} (1=International Hub ↔ 7=Local Station)\\n"
    
    if station.evaNumbers:
        summary += f"🔢 **EVA Number:** {station.evaNumbers[0].number}\\n"
    
    summary += "\\n"
    
    # Services and facilities
    summary += "🏪 **Services Available:**\\n"
    if hasattr(station, 'hasDBLounge') and station.hasDBLounge:
        summary += "✅ DB Lounge\\n"
    if hasattr(station, 'hasTravelCenter') and station.hasTravelCenter:
        summary += "✅ Travel Center\\n"
    if hasattr(station, 'hasLockerSystem') and station.hasLockerSystem:
        summary += "✅ Luggage Lockers\\n"
    if hasattr(station, 'hasWiFi') and station.hasWiFi:
        summary += "✅ Free WiFi\\n"
    
    # Try to get parking information
    if station.evaNumbers:
        try:
            parking_facilities = await get_parking_by_station(stop_place_id=str(station.evaNumbers[0].number))
            if parking_facilities:
                summary += f"\\n🚗 **Parking:** {len(parking_facilities)} facilities available\\n"
                for facility in parking_facilities[:2]:  # Show first 2
                    facility_name = facility.name[0]['text'] if facility.name else f"Facility {facility.id}"
                    summary += f"   • {facility_name}\\n"
        except:
            pass  # Parking info not critical
    
    # Contact information
    if hasattr(station, 'ril100Identifiers') and station.ril100Identifiers:
        summary += f"\\n📡 **Station Code (RIL100):** {station.ril100Identifiers[0].rilIdentifier}\\n"
    
    return [{"role": "user", "content": {"type": "text", "text": summary}}]

@mcp.prompt(
    name="nearby_stations",
    title="Find Railway Stations Near Location", 
    description="Discover German railway stations within a specified radius of any geographic location. Ideal for finding the closest train station to your hotel, airport, attraction, or current position. Includes distance calculations and station details."
)
async def nearby_stations_prompt(latitude: float, longitude: float, radius: float = 2.0):
    """Find stations near geographic coordinates"""
    
    # Find nearby stations
    nearby_stations = await get_stations_by_position(
        latitude=latitude, 
        longitude=longitude, 
        radius=radius
    )
    
    if not nearby_stations:
        return [{"role": "user", "content": {"type": "text", "text": f"No railway stations found within {radius} km of coordinates ({latitude:.4f}, {longitude:.4f})."}}]
    
    summary = f"🗺️ Railway Stations Near ({latitude:.4f}, {longitude:.4f})\\n"
    summary += f"📏 Search Radius: {radius} km\\n\\n"
    
    for i, station in enumerate(nearby_stations[:8], 1):  # Limit to 8 results
        distance = getattr(station, 'distance_km', 0)
        summary += f"{i}. **{station.name}**\\n"
        summary += f"   📍 Distance: ~{distance:.1f} km\\n"
        summary += f"   🔢 ID: {station.id}\\n"
        summary += f"   📐 Coordinates: {station.lat:.4f}, {station.lon:.4f}\\n\\n"
    
    if len(nearby_stations) > 8:
        summary += f"... and {len(nearby_stations) - 8} more stations in the area."
    
    return [{"role": "user", "content": {"type": "text", "text": summary}}]

@mcp.prompt(
    name="current_disruptions",
    title="Comprehensive Service Disruption Overview",
    description="Get a complete overview of current train service disruptions, delays, and cancellations at a station for the next two hours (departures and arrivals, live data from DB OpenBoards). Essential for understanding the current service situation."
)
async def current_disruptions_prompt(station_name: str):
    """Get comprehensive disruption information for a station"""
    
    # Find the station
    station_search = await get_station_by_name(name=station_name, limit=1)
    if not station_search:
        return [{"role": "user", "content": {"type": "text", "text": f"Error: Station '{station_name}' could not be found in timetable database."}}]
    
    # Get main EVA number from StaDa station
    main_eva = None
    for eva in station_search[0].evaNumbers:
        if eva.isMain:
            main_eva = eva.number
            break
    if not main_eva:
        return [{"role": "user", "content": {"type": "text", "text": f"Error: No EVA number found for {station_name}."}}]
    eva_number = str(main_eva)
    
    # Deviations for departures and arrivals in the next 2 hours (OpenBoards)
    try:
        dep_changes = await get_full_timetable_changes(eva_number=eva_number, hours=2, board="departures")
        arr_changes = await get_full_timetable_changes(eva_number=eva_number, hours=2, board="arrivals")
        
        summary = f"📊 Service Status Overview for **{dep_changes.get('station', station_name)}** (next 2 hours)\n\n"
        
        for label, changes in (("DEPARTURES", dep_changes), ("ARRIVALS", arr_changes)):
            stops = changes.get("stops", [])
            checked = changes.get("entries_checked", 0)
            cancelled = [s for s in stops if s.get("cancelled") or s.get("journey_cancelled")]
            delayed = [s for s in stops if s not in cancelled and (s.get("delay_minutes") or 0) >= 5]
            platform = [s for s in stops if s not in cancelled and s.get("platform_changed")]
            
            summary += f"📋 **{label}** ({checked} trains checked):\n"
            summary += f"• {len(cancelled)} cancelled, {len(delayed)} delayed >= 5 min, {len(platform)} platform changes\n"
            for stop in (cancelled + sorted(delayed, key=lambda s: -(s.get('delay_minutes') or 0)))[:8]:
                summary += _format_stop_line(stop) + "\n"
                for text in stop.get("messages", [])[:1]:
                    summary += f"   ↳ {_msg_text(text)}\n"
            summary += "\n"
        
        station_messages = dep_changes.get("station_messages") or arr_changes.get("station_messages") or []
        if station_messages:
            summary += "ℹ️ **STATION NOTICES:**\n"
            for text in station_messages[:3]:
                summary += f"• {_msg_text(text)}\n"
        
        if not dep_changes.get("stops") and not arr_changes.get("stops"):
            summary += "✅ **No current disruptions reported** for this station."
        
    except Exception as e:
        summary = f"❌ Error retrieving disruption information: {str(e)}"
    
    return [{"role": "user", "content": {"type": "text", "text": summary}}]
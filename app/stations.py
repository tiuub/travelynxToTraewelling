from typing import Set


def journey_station_evas(journey: object) -> Set[str]:
    if not isinstance(journey, dict):
        return set()

    values = [journey.get("from_eva"), journey.get("to_eva")]
    route = journey.get("route")
    if isinstance(route, list):
        values.extend(stop[1] for stop in route if isinstance(stop, list) and len(stop) >= 2)

    evas: Set[str] = set()
    for value in values:
        try:
            evas.add(str(int(value)))
        except (TypeError, ValueError, OverflowError):
            continue
    return evas

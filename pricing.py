"""Trip prices and the cost calculator shared by the trip planner and the chat assistant.

DEFAULT_PRICES holds starting figures in US dollars. Staff change them in the admin dashboard;
changes are stored in the `prices` table and override the defaults here.
"""

import math

MAX_AMOUNT = 100_000
MAX_NIGHTS = 30
MAX_STOPS = 5

DESTINATIONS = {
    "maasai-mara": "Maasai Mara",
    "amboseli": "Amboseli",
    "tsavo": "Tsavo",
    "samburu": "Samburu",
    "mount-kenya": "Mount Kenya",
    "diani-beach": "Diani Beach",
}
# Places where a safari vehicle and guide are needed each day.
SAFARI_STOPS = {"maasai-mara", "amboseli", "tsavo", "samburu", "mount-kenya"}
COMFORT_LEVELS = {"budget": "Budget", "midrange": "Mid-range", "luxury": "Luxury"}
TRANSPORT = {"road": "Road safari", "air": "Air safari (fly-in)"}
EXPERIENCES = {
    "night-safari": {"label": "Night safari", "stops": ["maasai-mara", "samburu", "amboseli", "tsavo"],
                     "note": "Night drives run in conservancies, so your stay must be in one that allows them."},
    "balloon-safari": {"label": "Balloon safari", "stops": ["maasai-mara"],
                       "note": "Balloon flights depend on weather and have age and health limits."},
    "guided-walk": {"label": "Guided nature walk", "stops": ["maasai-mara", "samburu", "amboseli", "tsavo", "mount-kenya"], "note": ""},
    "village-visit": {"label": "Community village visit", "stops": ["maasai-mara", "samburu", "amboseli"], "note": ""},
    "marine-trip": {"label": "Dhow and snorkelling trip", "stops": ["diani-beach"],
                    "note": "Marine trips depend on tides and sea conditions."},
}

_STAYS = {  # per person sharing, per night: budget, mid-range, luxury
    "maasai-mara": (120, 300, 750),
    "amboseli": (100, 250, 550),
    "tsavo": (90, 200, 450),
    "samburu": (100, 250, 600),
    "mount-kenya": (70, 160, 350),
    "diani-beach": (60, 150, 300),
}


def _build_defaults():
    items = {}

    def add(key, group, label, unit, amount):
        items[key] = {"key": key, "group": group, "label": label, "unit": unit, "default": amount}

    for slug, amounts in _STAYS.items():
        for level, amount in zip(COMFORT_LEVELS, amounts):
            add(f"stay.{slug}.{level}", "Accommodation", f"{DESTINATIONS[slug]}: {COMFORT_LEVELS[level]}", "per person, per night", amount)
    add("fee.maasai-mara.adult.low", "Park fees", "Maasai Mara adult, January to June", "per day", 100)
    add("fee.maasai-mara.adult.high", "Park fees", "Maasai Mara adult, July to December", "per day", 200)
    add("fee.maasai-mara.child", "Park fees", "Maasai Mara child", "per day", 50)
    for slug, adult, child in (("amboseli", 90, 45), ("tsavo", 80, 40), ("samburu", 85, 40), ("mount-kenya", 70, 35)):
        add(f"fee.{slug}.adult", "Park fees", f"{DESTINATIONS[slug]} adult", "per day", adult)
        add(f"fee.{slug}.child", "Park fees", f"{DESTINATIONS[slug]} child", "per day", child)
    add("vehicle.day", "Transport", "4x4 with driver-guide and fuel (up to 6 people)", "per vehicle, per day", 250)
    add("transfer.coast", "Transport", "Road transfer to or from the coast", "per vehicle, per trip", 350)
    add("flight.leg", "Transport", "Domestic safari flight", "per person, per flight", 230)
    add("camp.drives", "Transport", "Shared game drives on fly-in stays", "per person, per night", 90)
    for key, amount in (("night-safari", 80), ("balloon-safari", 550), ("guided-walk", 40), ("village-visit", 35), ("marine-trip", 100)):
        add(f"experience.{key}", "Experiences", EXPERIENCES[key]["label"], "per person", amount)
    add("percent.peak", "Adjustments", "Extra on accommodation in July to October and December", "%", 20)
    add("percent.child", "Adjustments", "Child price as a share of the adult room rate", "%", 50)
    add("percent.single", "Adjustments", "Extra on accommodation for one person travelling alone", "%", 40)
    add("percent.margin", "Adjustments", "Your agency margin, added to every line", "%", 0)
    return items


DEFAULT_PRICES = _build_defaults()


class PricingError(ValueError):
    """A trip or price that cannot be used, with a message that is safe to show."""


def clean_price_updates(updates):
    if not isinstance(updates, dict) or not updates:
        raise PricingError("Send at least one price to change.")
    cleaned = {}
    for key, value in updates.items():
        item = DEFAULT_PRICES.get(key)
        if not item:
            raise PricingError("One of the prices is not recognised.")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise PricingError(f"Enter a number for {item['label']}.")
        limit = 100 if key == "percent.child" else 500 if item["unit"] == "%" else MAX_AMOUNT
        if not 0 <= value <= limit:
            raise PricingError(f"{item['label']} must be between 0 and {limit}.")
        cleaned[key] = round(float(value), 2)
    return cleaned


def _whole(value, low, high, label):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise PricingError(f"{label} must be a whole number from {low} to {high}.")
    return value


def _choice(value, options, label):
    if not isinstance(value, str) or value not in options:
        raise PricingError(f"Choose a valid {label}.")
    return value


def normalise_trip(trip):
    if not isinstance(trip, dict):
        raise PricingError("Send the trip details.")
    raw_stops = trip.get("stops")
    if not isinstance(raw_stops, list) or not 1 <= len(raw_stops) <= MAX_STOPS:
        raise PricingError(f"Choose between 1 and {MAX_STOPS} places to visit.")
    stops = []
    for stop in raw_stops:
        if not isinstance(stop, dict):
            raise PricingError("Choose a valid destination.")
        slug = _choice(stop.get("destination"), DESTINATIONS, "destination")
        stops.append({"destination": slug, "nights": _whole(stop.get("nights"), 1, 14, f"Nights in {DESTINATIONS[slug]}")})
    if sum(stop["nights"] for stop in stops) > MAX_NIGHTS:
        raise PricingError(f"The planner covers trips of up to {MAX_NIGHTS} nights. Contact us for longer trips.")
    raw_experiences = trip.get("experiences") or []
    if not isinstance(raw_experiences, list):
        raise PricingError("Choose valid experiences.")
    experiences = []
    for key in raw_experiences:
        _choice(key, EXPERIENCES, "experience")
        if key not in experiences:
            experiences.append(key)
    visited = {stop["destination"] for stop in stops}
    for key in experiences:
        if not visited.intersection(EXPERIENCES[key]["stops"]):
            places = ", ".join(DESTINATIONS[slug] for slug in EXPERIENCES[key]["stops"])
            raise PricingError(f"{EXPERIENCES[key]['label']} needs a stop in one of these places: {places}.")
    return {
        "adults": _whole(trip.get("adults"), 1, 20, "Adults"),
        "children": _whole(trip.get("children", 0), 0, 12, "Children"),
        "month": _whole(trip.get("month", 0), 0, 12, "Travel month"),
        "comfort": _choice(trip.get("comfort"), COMFORT_LEVELS, "comfort level"),
        "transport": _choice(trip.get("transport"), TRANSPORT, "type of transport"),
        "stops": stops,
        "experiences": experiences,
    }


def estimate_trip(trip, prices):
    """Return an itemised estimate. `prices` maps every price key to its current amount."""
    trip = normalise_trip(trip)
    adults, children, month = trip["adults"], trip["children"], trip["month"]
    people = adults + children
    # An unknown month is priced as high season, so the estimate is not misleadingly low.
    high_fee = month == 0 or month >= 7
    peak_stay = month in (0, 7, 8, 9, 10, 12)
    margin = 1 + prices["percent.margin"] / 100
    lines = []

    def add(category, label, detail, amount):
        if amount > 0:
            lines.append({"category": category, "label": label, "detail": detail, "amount": round(amount * margin)})

    def nights_text(count):
        return f"{count} {'night' if count == 1 else 'nights'}"

    group = f"{people} {'traveller' if people == 1 else 'travellers'}"
    for stop in trip["stops"]:
        slug, nights = stop["destination"], stop["nights"]
        rate = prices[f"stay.{slug}.{trip['comfort']}"]
        if peak_stay:
            rate *= 1 + prices["percent.peak"] / 100
        if people == 1:
            rate *= 1 + prices["percent.single"] / 100
        add("Accommodation", f"{DESTINATIONS[slug]} stay", f"{COMFORT_LEVELS[trip['comfort']]}, {nights_text(nights)}, {group}",
            rate * nights * (adults + children * prices["percent.child"] / 100))
        if slug in SAFARI_STOPS:
            season = (".high" if high_fee else ".low") if slug == "maasai-mara" else ""
            add("Park fees", f"{DESTINATIONS[slug]} park fees", f"{nights} {'day' if nights == 1 else 'days'}, {group}",
                nights * (adults * prices[f"fee.{slug}.adult{season}"] + children * prices[f"fee.{slug}.child"]))

    safari_nights = sum(stop["nights"] for stop in trip["stops"] if stop["destination"] in SAFARI_STOPS)
    if trip["transport"] == "air":
        flights = len(trip["stops"]) + 1
        add("Transport", "Domestic flights", f"{flights} flights each, {group}", flights * people * prices["flight.leg"])
        add("Transport", "Shared game drives", f"{nights_text(safari_nights)}, {group}", safari_nights * people * prices["camp.drives"])
    else:
        vehicles = math.ceil(people / 6)
        vehicle_text = f"{vehicles} {'vehicle' if vehicles == 1 else 'vehicles'}"
        if safari_nights:
            add("Transport", "4x4 with driver-guide", f"{vehicle_text}, {safari_nights + 1} days", vehicles * (safari_nights + 1) * prices["vehicle.day"])
        # Count each time the route enters or leaves the coast, including the start and end of the trip.
        route = [False, *(stop["destination"] == "diani-beach" for stop in trip["stops"]), False]
        transfers = sum(first != second for first, second in zip(route, route[1:]))
        add("Transport", "Coast road transfers", f"{vehicle_text}, {transfers} transfers", vehicles * transfers * prices["transfer.coast"])

    for key in trip["experiences"]:
        add("Experiences", EXPERIENCES[key]["label"], group, people * prices[f"experience.{key}"])

    total = sum(line["amount"] for line in lines)
    notes = [EXPERIENCES[key]["note"] for key in trip["experiences"] if EXPERIENCES[key]["note"]]
    if month == 0:
        notes.insert(0, "No month chosen, so high-season prices are used.")
    return {
        "currency": "USD", "total": total, "per_person": round(total / people), "travellers": people,
        "nights": sum(stop["nights"] for stop in trip["stops"]), "lines": lines, "notes": notes,
        "excluded": "International flights, visas or eTA, travel insurance, drinks, tips and personal spending.",
        "disclaimer": "This is an estimate, not a quotation. Prices and availability are confirmed in writing.",
        "trip": trip,
    }


def trip_options():
    """Choices for the public planner. Amounts are left out so the agency's rates and margin stay private."""
    return {
        "destinations": [{"id": key, "label": label} for key, label in DESTINATIONS.items()],
        "comfort": [{"id": key, "label": label} for key, label in COMFORT_LEVELS.items()],
        "transport": [{"id": key, "label": label} for key, label in TRANSPORT.items()],
        "experiences": [{"id": key, "label": item["label"], "stops": item["stops"]} for key, item in EXPERIENCES.items()],
        "max_stops": MAX_STOPS,
    }

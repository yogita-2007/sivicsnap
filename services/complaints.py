import math
from datetime import datetime, timezone


PROBLEM_SEVERITY = {
    "Broken road": 5,
    "Street light not working": 3,
    "Garbage pile": 2,
    "Water leak": 4,
    "Open drain or manhole": 5,
    "Fallen tree": 3,
}


def calculate_priority(report: dict, now: datetime | None = None) -> tuple[float, str, list[str]]:
    now = now or datetime.now(timezone.utc)
    created = datetime.fromisoformat(report["created_at"])
    updated = datetime.fromisoformat(report.get("updated_at") or report["created_at"])
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    age_days = max(0.0, (now - created).total_seconds() / 86400)
    stale_days = max(0.0, (now - updated).total_seconds() / 86400)
    votes = int(report["upvote_count"])
    severity = PROBLEM_SEVERITY.get(report["problem_type"], 1)
    score = severity * 8 + min(votes * 3, 30) + min(age_days * 1.5, 25) + min(stale_days * 3, 24)
    reasons = [f"Severity score: {severity}/5"]
    if votes:
        reasons.append(f"{votes} community upvote{'s' if votes != 1 else ''}")
    if age_days >= 1:
        reasons.append(f"Open for {int(age_days)} day{'s' if int(age_days) != 1 else ''}")
    if stale_days >= 1 and report["status"] != "Fixed":
        reasons.append(f"No status update for {int(stale_days)} day{'s' if int(stale_days) != 1 else ''}")
    level = "Critical" if score >= 75 else "High" if score >= 55 else "Medium" if score >= 35 else "Low"
    return round(score, 2), level, reasons


def distance_meters(latitude_a: float, longitude_a: float, latitude_b: float, longitude_b: float) -> float:
    earth_radius_m = 6_371_000
    lat_a, lat_b = math.radians(latitude_a), math.radians(latitude_b)
    dlat = lat_b - lat_a
    dlon = math.radians(longitude_b - longitude_a)
    haversine = math.sin(dlat / 2) ** 2 + math.cos(lat_a) * math.cos(lat_b) * math.sin(dlon / 2) ** 2
    return earth_radius_m * 2 * math.atan2(math.sqrt(haversine), math.sqrt(1 - haversine))


def escalation_reason(status: str, created_at: str, updated_at: str, now: datetime | None = None) -> str | None:
    if status == "Fixed":
        return None
    now = now or datetime.now(timezone.utc)
    start = datetime.fromisoformat(created_at)
    updated = datetime.fromisoformat(updated_at or created_at)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    age_days = (now - start).total_seconds() / 86400
    stale_days = (now - updated).total_seconds() / 86400
    if status == "Sent" and age_days >= 2:
        return "Sent for more than 2 days"
    if status == "Received" and stale_days >= 3:
        return "Received without progress for more than 3 days"
    if status == "Work started" and stale_days >= 7:
        return "Work started without completion for more than 7 days"
    return None

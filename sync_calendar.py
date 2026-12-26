import hashlib
import os
from datetime import date, datetime, timedelta, timezone

import caldav
import requests
from icalendar import Calendar

GOOGLE_ICS_URL = os.environ["GOOGLE_ICS_URL"]
APPLE_ID = os.environ["APPLE_ID"]
APPLE_APP_PASSWORD = os.environ["APPLE_APP_PASSWORD"]
TARGET_CAL_NAME = os.environ.get("ICLOUD_CALENDAR_NAME", "Home").strip().lower()

SYNC_TAG = "X-GCAL-SYNC"
HASH_TAG = "X-GCAL-HASH"


def event_is_recent_or_future(vevent, cutoff_date: date) -> bool:
    dtstart = vevent.get("dtstart")
    if not dtstart:
        return False
    val = dtstart.dt
    ev_date = val.date() if isinstance(val, datetime) else val
    return ev_date >= cutoff_date


def build_vcal(vevent, content_hash: str) -> bytes:
    cal = Calendar()
    cal.add("prodid", "-//GCalToiCloud//ES")
    cal.add("version", "2.0")

    ev = vevent.copy()
    ev[SYNC_TAG] = "1"
    ev[HASH_TAG] = content_hash
    # Evita que iCloud intente enviar invitaciones al copiar
    for prop in ("ATTENDEE", "ORGANIZER"):
        if prop in ev:
            del ev[prop]

    cal.add_component(ev)
    return cal.to_ical()


def compute_hash(vevent) -> str:
    fields = [
        str(vevent.get("summary", "")),
        str(vevent.get("dtstart").dt if vevent.get("dtstart") else ""),
        str(vevent.get("dtend").dt if vevent.get("dtend") else ""),
        str(vevent.get("description", "")),
        str(vevent.get("location", "")),
    ]
    return hashlib.sha256("|".join(fields).encode("utf-8")).hexdigest()[:16]


def main():
    resp = requests.get(GOOGLE_ICS_URL, timeout=30)
    resp.raise_for_status()
    gcal = Calendar.from_ical(resp.content)

    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).date()
    google_events = {}
    for comp in gcal.walk("VEVENT"):
        uid = str(comp.get("uid", "")).strip()
        if uid and event_is_recent_or_future(comp, cutoff):
            google_events[uid] = (comp, compute_hash(comp))

    client = caldav.DAVClient(
        url="https://caldav.icloud.com/",
        username=APPLE_ID,
        password=APPLE_APP_PASSWORD,
    )
    principal = client.principal()
    calendars = principal.calendars()

    target_cal = next(
        (c for c in calendars if (c.name or "").strip().lower() == TARGET_CAL_NAME),
        None,
    )
    if not target_cal:
        names = [c.name for c in calendars]
        raise RuntimeError(f"No encontré '{TARGET_CAL_NAME}'. Calendarios disponibles: {names}")

    # Mapa de eventos ya sincronizados en iCloud (solo los marcados con X-GCAL-SYNC)
    icloud_synced = {}
    for ev_obj in target_cal.events():
        try:
            ical = Calendar.from_ical(ev_obj.data)
            for comp in ical.walk("VEVENT"):
                if str(comp.get(SYNC_TAG, "")) == "1":
                    uid = str(comp.get("uid", "")).strip()
                    icloud_synced[uid] = (ev_obj, str(comp.get(HASH_TAG, "")))
        except Exception:
            continue

    created, updated, deleted = 0, 0, 0

    for uid, (comp, ev_hash) in google_events.items():
        if uid not in icloud_synced:
            target_cal.save_event(build_vcal(comp, ev_hash))
            created += 1
        elif icloud_synced[uid][1] != ev_hash:
            ev_obj = icloud_synced[uid][0]
            ev_obj.data = build_vcal(comp, ev_hash).decode("utf-8")
            ev_obj.save()
            updated += 1

    # Borra en iCloud solo eventos que vinieron de Google y ya no existen en Google
    for uid, (ev_obj, _) in icloud_synced.items():
        if uid not in google_events:
            ev_obj.delete()
            deleted += 1

    print(f"Sync OK -> Creados: {created} | Actualizados: {updated} | Eliminados: {deleted}")


if __name__ == "__main__":
    main()
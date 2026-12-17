"""Erzeugt den Fahrplan als kleine Dateien, eine je Steig (RBL), Linie und Richtung.

Läuft jede Woche automatisch auf GitHub (updates_repo/.github/workflows/fahrplan.yml).
Die Displays laden sich nur die Dateien für ihre eigenen Haltestellen.

    python3 fahrplan.py <Zielordner>
    python3 fahrplan.py <Zielordner> <Ordner mit CSV> <gtfs.zip>    (schon geladene Dateien)

Dateiname: <RBL>-<Linie>-<Richtung>.fp, Aufbau (alle Zahlen little endian):
    "FP1\\0"         Kennung
    uint32          Größe der Datei
    int32           erster Tag, gezählt ab 1.1.1970
    uint16          Anzahl Tage
    uint8, uint8    Anzahl Ziele, Anzahl Tagesfahrpläne
    je Ziel         uint8 Länge, Text (UTF-8)
    je Tagesplan    uint16 Anzahl Zeiten
    je Tag          uint8 Nummer des Tagesplans
    je Tagesplan    Zeiten als uint16: untere 12 Bit Minuten seit Mitternacht
                    (über 1440 = nach Mitternacht), obere 4 Bit Nummer des Ziels
"""

import collections
import datetime
import os
import struct
import sys
import zipfile

import haltestellen as h

MAX_HEADS = 16      # 4 Bit
MAX_PATTERNS = 255  # 8 Bit
MIN_FILES = 5000    # weniger: mit den Daten stimmt etwas nicht, nichts veröffentlichen
EPOCH = datetime.date(1970, 1, 1)


def active_services(zf, days):
    """Welche service_id fährt an welchem Tag? Gibt je Tag ein Set zurück."""
    active = {day: set() for day in days}
    for r in h.rows(zf, "calendar.txt"):
        start, end = r["start_date"], r["end_date"]
        for day in days:
            if start <= day.strftime("%Y%m%d") <= end and r[h.WEEKDAYS[day.weekday()]] == "1":
                active[day].add(r["service_id"])
    by_name = {day.strftime("%Y%m%d"): day for day in days}
    for r in h.rows(zf, "calendar_dates.txt"):
        day = by_name.get(r["date"])
        if day and r["exception_type"] == "1":
            active[day].add(r["service_id"])
        elif day:
            active[day].discard(r["service_id"])
    return active


def pack(departures, days, active):
    counts = collections.Counter(head for _, _, head in departures)
    heads = [head for head, _ in counts.most_common(MAX_HEADS)]
    number = {head: i for i, head in enumerate(heads)}

    by_service = collections.defaultdict(set)
    for service, time, head in departures:
        hours, minutes, _ = time.split(":")
        # seltene Ziele über der Grenze bekommen das häufigste Ziel
        by_service[service].add(int(hours) * 60 + int(minutes) | number.get(head, 0) << 12)

    patterns, day_numbers, known = [], [], {}
    for day in days:
        services = frozenset(active[day] & by_service.keys())
        if services not in known:
            times = set().union(*(by_service[s] for s in services))
            times = tuple(sorted(times, key=lambda t: (t & 0xFFF, t)))
            if times not in patterns:
                if len(patterns) == MAX_PATTERNS:
                    break  # Rest des Jahres weglassen, kommt mit einem späteren Lauf
                patterns.append(times)
            known[services] = patterns.index(times)
        day_numbers.append(known[services])

    body = struct.pack("<iHBB", (days[0] - EPOCH).days, len(day_numbers), len(heads), len(patterns))
    for head in heads:
        text = head.encode()[:100]
        body += bytes([len(text)]) + text
    body += b"".join(struct.pack("<H", len(p)) for p in patterns)
    body += bytes(day_numbers)
    body += b"".join(struct.pack(f"<{len(p)}H", *p) for p in patterns)
    return b"FP1\0" + struct.pack("<I", len(body) + 8) + body


def main():
    out = sys.argv.pop(1)
    zf = zipfile.ZipFile(h.gtfs_path())
    departures = collections.defaultdict(list)
    _, used = h.build(zf, departures)

    today = datetime.date.today()
    dates = [(r["start_date"], r["end_date"]) for r in h.rows(zf, "calendar.txt")]
    first, last = (datetime.datetime.strptime(d, "%Y%m%d").date()
                   for d in (min(d[0] for d in dates), max(d[1] for d in dates)))
    if not first <= today <= last:
        sys.exit(f"Der Fahrplan gilt von {first} bis {last}, nicht für heute. Nichts geändert.")
    first = max(first, today - datetime.timedelta(days=1))
    days = [first + datetime.timedelta(days=i) for i in range((last - first).days + 1)]
    active = active_services(zf, days)

    os.makedirs(out, exist_ok=True)
    sizes = []
    for key, rbls in used.items():
        data = pack(departures[key], days, active)
        for rbl in rbls:
            with open(os.path.join(out, f"{rbl}-{key[1]}-{key[2]}.fp"), "wb") as f:
                f.write(data)
            sizes.append(len(data))
    print(f"{len(sizes)} Dateien, gültig bis {last}, zusammen {sum(sizes) // 1024} KB, "
          f"die größte {max(sizes)} Bytes")
    if len(sizes) < MIN_FILES:
        sys.exit("Zu wenige Dateien, die Daten sind vermutlich unvollständig.")


if __name__ == "__main__":
    main()

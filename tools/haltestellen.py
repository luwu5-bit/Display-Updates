"""Erzeugt include/haltestellen.h: alle Haltestellen der Wiener Linien mit Linien und Richtungen.

Die Handy Seite durchsucht diese Liste. Bei neuen Linien oder Haltestellen neu ausführen:

    python3 tools/haltestellen.py

Schon geladene Dateien verwenden: python3 tools/haltestellen.py <Ordner mit CSV> <gtfs.zip>

Format der Liste (JSON, gzip): {"heads": [Ziele], "stops": [[Name, Ort, [[Linie, Richtung, Ziel Nummer, RBL, ...], ...]], ...]}
Ort ist leer für Wien. Richtung 0 und 1 wie im GTFS, in der Echtzeit API "H" und "R".
"""

import collections
import csv
import datetime
import gzip
import io
import json
import math
import os
import re
import sys
import tempfile
import urllib.request
import zipfile

BASE = "https://www.wienerlinien.at/ogd_realtime/doku/ogd/wienerlinien-ogd-"
GTFS_URL = "https://www.wienerlinien.at/ogd_realtime/doku/ogd/gtfs/gtfs.zip"
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MIN_TRIPS = 100  # seltener im Jahr: Umleitung oder Sonderfahrt, weglassen
MAX_RBL = 3      # wie in src/main.cpp
OUT = os.path.join(os.path.dirname(__file__), "..", "include", "haltestellen.h")


def load(name):
    if len(sys.argv) > 1:
        with open(os.path.join(sys.argv[1], name + ".csv"), "rb") as f:
            data = f.read()
    else:
        with urllib.request.urlopen(BASE + name + ".csv", timeout=60) as r:
            data = r.read()
    return list(csv.DictReader(io.StringIO(data.decode("utf-8-sig")), delimiter=";"))


def gtfs_path():
    if len(sys.argv) > 2:
        return sys.argv[2]
    path = os.path.join(tempfile.gettempdir(), "wienerlinien-gtfs.zip")
    print("Lade Fahrplan (GTFS) ...")
    urllib.request.urlretrieve(GTFS_URL, path)
    return path


def rows(zf, name):
    with zf.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))


def headsign(text):
    return text[5:] if text.startswith("Wien ") else text


def line_key(line):
    """U-Bahn zuerst, dann Straßenbahn und Bus nach Nummer, Nachtbusse zuletzt"""
    kind = 0 if line.startswith("U") else 2 if line.startswith("N") else 1
    number = re.search(r"\d+", line)
    return kind, int(number.group()) if number else 999, line


def service_days(zf):
    """Wie viele Tage im Jahr gilt ein service_id?"""
    days = {}
    for r in rows(zf, "calendar.txt"):
        d, end = (datetime.datetime.strptime(r[k], "%Y%m%d").date() for k in ("start_date", "end_date"))
        week = [r[w] == "1" for w in WEEKDAYS]
        days[r["service_id"]] = sum(week[(d.weekday() + i) % 7] for i in range((end - d).days + 1))
    for r in rows(zf, "calendar_dates.txt"):
        days[r["service_id"]] = days.get(r["service_id"], 0) + (1 if r["exception_type"] == "1" else -1)
    return days


def scheduled(zf, departures=None):
    """Echte Fahrten laut Fahrplan: (DIVA, Linie, Richtung) -> Ziele mit Anzahl Fahrten im Jahr, Orte der Steige

    departures (für tools/fahrplan.py): sammelt je Schlüssel alle Abfahrten als (service_id, Zeit, Ziel)."""
    days = service_days(zf)
    lines = {r["route_id"]: r["route_short_name"] for r in rows(zf, "routes.txt")}
    trips = {r["trip_id"]: (lines[r["route_id"]], r["direction_id"], headsign(r["trip_headsign"]),
                            days.get(r["service_id"], 0), r["service_id"]) for r in rows(zf, "trips.txt")}
    stops = {r["stop_id"]: (float(r["stop_lat"]), float(r["stop_lon"])) for r in rows(zf, "stops.txt")}

    heads = collections.defaultdict(collections.Counter)
    places = collections.defaultdict(set)
    previous = None  # an der letzten Haltestelle einer Fahrt fährt nichts mehr ab
    for r in rows(zf, "stop_times.txt"):
        if previous and previous["trip_id"] == r["trip_id"]:
            line, direction, head, count, service = trips[previous["trip_id"]]
            area, number = previous["stop_id"].split(":")[1:3]
            if area == "49" and count > 0:  # 49 = Wien, die Nummer ist das Ende der DIVA
                key = "602%05d" % int(number), line, direction
                heads[key][head] += count
                places[key].add(stops[previous["stop_id"]])
                if departures is not None:
                    departures[key].append((service, previous["departure_time"], head))
        previous = r
    return heads, places


def meters(a, b):
    return math.hypot((a[0] - b[0]) * 111200, (a[1] - b[1]) * 74100)  # reicht für Wien


def build(zf, departures=None):
    """Gibt die Liste fürs Handy zurück und je (DIVA, Linie, Richtung) die RBL Nummern"""
    lines = {r["LineID"]: r["LineText"].strip() for r in load("linien") if r["Realtime"] == "1"}
    stations = {r["DIVA"]: r for r in load("haltestellen")}
    platforms = {r["StopID"]: r for r in load("haltepunkte")}

    # RBL Nummern je Haltestelle, Linie und Richtung. Enthält auch Umleitungen und Garagenfahrten.
    rbls, on_line = collections.defaultdict(set), collections.defaultdict(set)
    for r in load("fahrwegverlaeufe"):
        p = platforms.get(r["StopID"])
        if r["LineID"] in lines and p and r["Direction"]:
            direction = str(int(r["Direction"]) - 1)  # Richtung 1 und 2, im GTFS 0 und 1
            rbls[p["DIVA"], lines[r["LineID"]], direction].add(r["StopID"])
            on_line[lines[r["LineID"]], direction].add(r["StopID"])

    heads, places = scheduled(zf, departures)
    used = {}
    head_index, by_station, missing = {}, collections.defaultdict(list), []
    for key, counter in heads.items():
        total = sum(counter.values())
        if total < MIN_TRIPS or key[1] not in lines.values():
            continue
        # Nur die Steige, an denen die Linie laut Fahrplan wirklich hält
        def by_distance(candidates):
            return sorted((min(meters((float(platforms[rbl]["Latitude"]), float(platforms[rbl]["Longitude"])), q)
                               for q in places[key]), int(rbl)) for rbl in candidates)

        near = by_distance(rbls.get(key, ()))
        diva = key[0]
        if not near:  # Haltestelle hat in den beiden Listen verschiedene Nummern
            near = [n for n in by_distance(on_line[key[1:]]) if n[0] < 40]
            if near:
                diva = platforms[str(near[0][1])]["DIVA"]
        use = [rbl for distance, rbl in near if distance < 40][:MAX_RBL] or [rbl for _, rbl in near[:1]]
        if not use:
            missing.append((key, total))
            continue
        used[key] = use
        best = counter.most_common(2)
        names = [name for name, count in best if count * 4 >= total] or [best[0][0]]
        by_station[diva].append((key[1], int(key[2]), head_index.setdefault(" / ".join(names), len(head_index)), use))

    missing.sort(key=lambda m: -m[1])
    print(f"Ohne RBL Nummer: {len(missing)}, die größten: {missing[:5]}")

    stops = []
    for diva, entries in by_station.items():
        s = stations.get(diva)
        if not s:
            continue
        entries.sort(key=lambda e: (line_key(e[0]), e[1], e[2]))
        place = s["Municipality"].strip()
        stops.append([s["PlatformText"].strip(), "" if place == "Wien" else place,
                      [[line, direction, head, *use] for line, direction, head, use in entries]])
    stops.sort(key=lambda s: (s[0].lower(), s[1]))
    return {"heads": list(head_index), "stops": stops}, used


def main():
    data, _ = build(zipfile.ZipFile(gtfs_path()))
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    packed = gzip.compress(raw, 9, mtime=0)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("#pragma once\n// Erzeugt von tools/haltestellen.py, nicht von Hand ändern\n\n#include <stdint.h>\n\n")
        f.write(f"const uint8_t HALTESTELLEN_GZ[] = {{\n")
        for i in range(0, len(packed), 24):
            f.write(",".join(map(str, packed[i:i + 24])) + ",\n")
        f.write("};\n")
    print(f"{len(data['stops'])} Haltestellen, {len(raw)} Bytes, gepackt {len(packed)} Bytes")


if __name__ == "__main__":
    main()

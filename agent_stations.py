"""Polling-station assignments for candidate agent rosters."""
import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from functools import lru_cache
from itertools import groupby
from pathlib import Path


def area_key(value):
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


def polling_stations(filename):
    path = Path(filename).resolve()
    return _polling_stations(path, path.stat().st_mtime_ns)


@lru_cache(maxsize=2)
def _polling_stations(path, version):
    with path.open(encoding="utf-8-sig", errors="replace", newline="") as handle:
        rows = list(csv.DictReader(handle))
    counties = {area_key(row["name"]): row for row in rows if row["list_name"] == "county"}
    constituencies = {area_key(row["name"]): row for row in rows if row["list_name"] == "constituency"}
    wards = [row for row in rows if row["list_name"] == "ward"]
    ward_indexes = defaultdict(set)
    for index, ward in enumerate(wards, start=1):
        ward_indexes[area_key(ward["name"])].add(index)

    stations = []
    source = (row for row in rows if row["list_name"] == "poll_station")
    for ward_key, records in groupby(source, key=lambda row: area_key(row["ward_key"])):
        group = list(records)
        possible = ward_indexes[ward_key]
        if len(possible) != 1:
            # Existing station codes contain the four-digit ward number.
            # Repeated ward names in different constituencies require this check.
            codes = (str(row["poll_station_code"] or "").strip() for row in group)
            evidence = {int(code.zfill(12)[5:9]) for code in codes
                        if code.isascii() and code.isdigit() and 11 <= len(code) <= 12}
            possible = possible & evidence
        if len(possible) != 1:
            raise ValueError("A polling-station ward could not be identified unambiguously.")
        ward = wards[next(iter(possible)) - 1]
        constituency = constituencies[area_key(ward["constituency_key"])]
        county = counties[area_key(constituency["county_key"])]
        for record in group:
            geography = {"county": county, "constituency": constituency, "ward": ward}
            keys = {field: area_key(row["name"]) for field, row in geography.items()}
            labels = {field: row["label"] or row["name"] for field, row in geography.items()}
            identity = (*keys.values(), area_key(record["name"]))
            stations.append((identity, {
                "keys": keys, "labels": labels, "name": record["label"] or record["name"],
                "source_name": record["name"], "source_label": record["label"],
                "code": str(record["poll_station_code"] or "").strip(),
            }))

    if not stations:
        raise ValueError("The polling-station directory is empty.")
    duplicates = Counter(identity for identity, _ in stations)
    result = {}
    for identity, station in stations:
        if duplicates[identity] > 1:
            if not station["code"]:
                raise ValueError("A repeated station name has no station code.")
            identity = (*identity, station["code"])
            station["name"] += " (" + station["code"] + ")"
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        if key in result:
            raise ValueError("The directory contains indistinguishable polling stations.")
        result[key] = station
    return result


def permitted_station(candidate, station, scope):
    geography = ("county", "constituency", "ward")
    depth = {"national": 0, "county": 1, "constituency": 2, "ward": 3}.get(scope)
    return depth is not None and all(
        area_key(getattr(candidate, field)) in {station["keys"][field], area_key(station["labels"][field])}
        for field in geography[:depth]
    )

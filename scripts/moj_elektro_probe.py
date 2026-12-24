#!/usr/bin/env python3
"""Check what the Moj Elektro API returns about your energy sharing.

Read-only. Uses three documented calls
(https://docs.informatika.si/mojelektro/api/):

    GET /souporaba                  your sharing applications, with the share
    GET /souporaba/{sifra}          details of one application
    GET /meter-readings             15-minute energy at the sharing point

Usage:

    python3 scripts/moj_elektro_probe.py

The API token is asked for without being shown, or taken from the
MOJELEKTRO_TOKEN environment variable. It is sent only to the Moj Elektro
server and is never printed. Metering-point numbers are shortened in the
output and contact details are never printed, so the output is safe to share.

Options:
    --test        use the test server instead of production
    --days N      how many days of 15-minute data to ask for (default 4)
    --from DATE   first day of 15-minute data (YYYY-MM-DD), with --to
    --to DATE     last day of 15-minute data, e.g. a week when sharing ran
    --show-ids    print metering-point numbers in full
    --shape       also print the structure of each answer (field names only)
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from typing import Any

PRODUCTION = "https://api.informatika.si/mojelektro/v1"
TEST = "https://api-test.informatika.si/mojelektro/v1"
# The only register available for a sharing metering point (A-, 15 minutes).
SHARING_READING_TYPE = "32.0.2.4.19.2.12.0.0.0.0.0.0.0.0.3.72.0"


def short(value: Any, show: bool) -> str:
    text = "" if value is None else str(value)
    if show or len(text) <= 4:
        return text or "-"
    return "…" + text[-4:]


def shape(value: Any) -> Any:
    """Field names and value types only, no values."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [shape(value[0]), f"... {len(value)} items"] if value else []
    return type(value).__name__


def show_shape(label: str, value: Any) -> None:
    print(f"shape of {label}:", json.dumps(shape(value), indent=2))


class ApiError(Exception):
    """A call the server refused or that could not be made."""


class Api:
    def __init__(self, base: str, token: str) -> None:
        self._base = base
        self._token = token

    def get(self, path: str, query: list[tuple[str, str]] | None = None) -> Any:
        url = self._base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(
            url,
            headers={
                "X-API-TOKEN": self._token,
                "Accept": "application/json",
                "User-Agent": "energy-sharing-probe",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            hint = {
                401: "the token was not accepted",
                403: "the token has no access to this data",
                404: "not found",
            }.get(err.code, "")
            message = f"GET {path} -> HTTP {err.code} {hint}".rstrip()
            raise ApiError(message) from None
        except urllib.error.URLError as err:
            raise ApiError(f"GET {path} failed: {err.reason}") from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--days", type=int, default=4)
    parser.add_argument("--from", dest="start", type=date.fromisoformat)
    parser.add_argument("--to", dest="end", type=date.fromisoformat)
    parser.add_argument("--show-ids", action="store_true")
    parser.add_argument("--shape", action="store_true")
    args = parser.parse_args()

    token = os.environ.get("MOJELEKTRO_TOKEN") or getpass.getpass(
        "Moj Elektro API token (not shown): "
    )
    token = token.strip()
    if not token:
        print("No token given.", file=sys.stderr)
        return 2
    api = Api(TEST if args.test else PRODUCTION, token)

    # ---- 1. the list: is there a share at all?
    try:
        applications = api.get("/souporaba")
    except ApiError as err:
        print(err, file=sys.stderr)
        # The length alone gives nothing away and shows a cut-off or doubled
        # paste at a glance.
        print(f"(the token entered was {len(token)} characters long)", file=sys.stderr)
        return 1
    if args.shape:
        show_shape("/souporaba", applications)
    if not isinstance(applications, list) or not applications:
        print("GET /souporaba answered, but lists no sharing applications.")
        return 0
    print(f"GET /souporaba: {len(applications)} application(s)")
    for item in applications:
        print(
            f"  sifra {item.get('sifra')}: status {item.get('statusZahteve')}, "
            f"from {item.get('datumZacetka')} to {item.get('datumKonca')}, "
            f"share (delez) {item.get('delez')!r}, "
            f"giver {short(item.get('eiMmOddajnika'), args.show_ids)}, "
            f"receiver {short(item.get('eiMmPrejemnika'), args.show_ids)}"
        )

    # ---- 2. details of each application
    sharing_points: list[tuple[str, str]] = []
    for item in applications:
        code = item.get("sifra")
        if code is None:
            continue
        try:
            detail = api.get(f"/souporaba/{int(code)}")
        except ApiError as err:
            print(err)
            continue
        if args.shape:
            show_shape(f"/souporaba/{int(code)}", detail)
        receiver = detail.get("prejemnik") or {}
        giver = detail.get("oddajnik") or {}
        print(f"GET /souporaba/{int(code)}: status {detail.get('status')}")
        print(
            f"  receiver: share (delez) {receiver.get('delez')!r}, "
            f"from {receiver.get('datumZacetka')} to {receiver.get('datumKonca')}, "
            f"confirmation {receiver.get('statusPotrjevanja')}, "
            f"changed {receiver.get('datumSpremembe')}, "
            f"sharing point {short(receiver.get('gsrnMtsPr'), args.show_ids)}"
        )
        print(
            f"  giver: confirmation {giver.get('statusPotrjevanja')}, "
            f"sharing point {short(giver.get('gsrnMtsOdd'), args.show_ids)}"
        )
        for side in ("spremembePrejemnik", "spremembeOddajnik"):
            for change in detail.get(side) or []:
                print(
                    f"  {side}: {change.get('oznakaSpremembe')} "
                    f"at {change.get('datumSpremembe')}"
                )
        if receiver.get("gsrnMtsPr"):
            sharing_points.append(("receiver", str(receiver["gsrnMtsPr"])))
        if giver.get("gsrnMtsOdd"):
            sharing_points.append(("giver", str(giver["gsrnMtsOdd"])))

    # ---- 3. official 15-minute energy at the sharing points
    asked_on = date.today()
    today = args.end or asked_on
    start = args.start or today - timedelta(days=max(args.days, 1))
    # Several applications usually share the same two metering points.
    sharing_points = list(dict.fromkeys(sharing_points))
    for role, point in sharing_points:
        try:
            readings = api.get(
                "/meter-readings",
                [
                    ("usagePoint", point),
                    ("startTime", start.isoformat()),
                    ("endTime", today.isoformat()),
                    ("option", f"ReadingType={SHARING_READING_TYPE}"),
                ],
            )
        except ApiError as err:
            print(f"{err} ({role} sharing point)")
            continue
        if args.shape:
            show_shape(f"/meter-readings ({role})", readings)
        blocks = readings.get("intervalBlocks") or []
        values = [
            reading
            for block in blocks
            for reading in block.get("intervalReadings") or []
        ]
        print(
            f"GET /meter-readings for the {role} sharing point "
            f"{short(point, args.show_ids)}, {start} to {today}: "
            f"{len(values)} readings"
        )
        if not values:
            continue
        stamps = sorted(str(reading.get("timestamp")) for reading in values)
        total = 0.0
        for reading in values:
            with contextlib.suppress(TypeError, ValueError):
                total += float(reading.get("value"))
        print(f"  first {stamps[0]}, newest {stamps[-1]}, sum of values {total:.3f}")
        for block in blocks:
            print(
                f"  register {block.get('readingType')}: "
                f"{len(block.get('intervalReadings') or [])} readings"
            )
        print(f"  asked on {asked_on}: the newest reading shows how late the data is")
    if not sharing_points:
        print("No sharing metering point in the details: no 15-minute data to ask for.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

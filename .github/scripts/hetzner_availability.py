"""Best-effort Hetzner Cloud capacity check backed by radar.iodev.org.

Queries Server Radar's SvelteKit ``__data.json`` endpoint for live availability
of a Hetzner Cloud server type (default: ``cax21``) across candidate EU
locations (``nbg1``, ``fsn1``, ``hel1``). Because ``radar.iodev.org`` is an
unofficial community tracker with no documented public REST API:

- In ``ci`` mode, confirmed unavailability across every candidate location fails
  fast (exit 1) before provisioning begins; tracker/network/schema errors warn
  and exit 0 so ``terraform_apply.py apply-fallback`` stays the authoritative
  Hetzner API backstop.
- Callers running locally can inspect the returned ``AvailabilityReport`` and
  prompt the operator on ``AvailabilityError``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

RADAR_URL = "https://radar.iodev.org/cloud-status/__data.json"
DEFAULT_SERVER_TYPE = "cax21"
DEFAULT_LOCATIONS = ("nbg1", "fsn1", "hel1")
USER_AGENT = "kurza-infrastructure-rehearsal/1.0"


class AvailabilityError(RuntimeError):
    """Raised when the availability tracker cannot be reached or parsed."""


@dataclass(frozen=True)
class AvailabilityReport:
    server_type: str
    locations: tuple[str, ...]
    available_locations: tuple[str, ...]
    supported_locations: tuple[str, ...]
    unavailable_locations: tuple[str, ...]
    last_updated: str | None = None

    @property
    def any_available(self) -> bool:
        return bool(self.available_locations)

    def summary(self) -> str:
        avail = ", ".join(self.available_locations) or "none"
        unavail = ", ".join(self.unavailable_locations) or "none"
        stamp = f" (lastUpdated={self.last_updated})" if self.last_updated else ""
        return (
            f"Hetzner {self.server_type} availability via radar.iodev.org: "
            f"available=[{avail}] unavailable=[{unavail}]{stamp}"
        )


def _decode_devalue(table: list[Any], index: Any, seen: set[int]) -> Any:
    if isinstance(index, bool) or not isinstance(index, int):
        return index
    if index == -1:
        return None
    if index < 0:
        return None
    if index >= len(table):
        raise AvailabilityError(f"devalue index {index} out of range (table size {len(table)}).")
    if index in seen:
        raise AvailabilityError(f"devalue cycle detected at index {index}.")

    value = table[index]
    if isinstance(value, list):
        next_seen = seen | {index}
        return [_decode_devalue(table, item, next_seen) for item in value]
    if isinstance(value, dict):
        next_seen = seen | {index}
        return {k: _decode_devalue(table, v, next_seen) for k, v in value.items()}
    return value


def _extract_status_object(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("type") != "data":
        raise AvailabilityError("Unexpected radar.iodev.org payload envelope.")
    nodes = payload.get("nodes")
    if not isinstance(nodes, list):
        raise AvailabilityError("radar.iodev.org payload is missing 'nodes' list.")

    for node in nodes:
        if not isinstance(node, dict) or node.get("type") != "data":
            continue
        table = node.get("data")
        if not isinstance(table, list) or not table:
            continue
        root = table[0]
        if not isinstance(root, dict) or "status" not in root:
            continue
        status = _decode_devalue(table, root["status"], {0})
        if isinstance(status, dict):
            return status

    raise AvailabilityError("radar.iodev.org payload does not contain a 'status' data node.")


def parse_radar_payload(
    payload: Any,
    *,
    server_type: str = DEFAULT_SERVER_TYPE,
    locations: tuple[str, ...] = DEFAULT_LOCATIONS,
) -> AvailabilityReport:
    """Parse a SvelteKit ``__data.json`` payload into an ``AvailabilityReport``."""
    status = _extract_status_object(payload)
    server_types = status.get("serverTypes")
    all_locations = status.get("locations")
    availability = status.get("availability")
    supported = status.get("supported")
    if (
        not isinstance(server_types, list)
        or not isinstance(all_locations, list)
        or not isinstance(availability, dict)
        or not isinstance(supported, dict)
    ):
        raise AvailabilityError("radar.iodev.org status object is missing expected fields.")

    target_type = server_type.strip().lower()
    type_id: int | None = None
    for entry in server_types:
        if isinstance(entry, dict) and str(entry.get("name", "")).strip().lower() == target_type:
            raw_id = entry.get("id")
            if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                type_id = raw_id
                break
    if type_id is None:
        raise AvailabilityError(f"Server type '{server_type}' not found in radar.iodev.org data.")

    loc_ids: dict[str, str] = {}
    for entry in all_locations:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name", "")).strip().lower()
        raw_id = entry.get("id")
        if name and isinstance(raw_id, int) and not isinstance(raw_id, bool):
            loc_ids[name] = str(raw_id)

    normalized_locs = tuple(loc.strip().lower() for loc in locations if loc.strip())
    if not normalized_locs:
        raise AvailabilityError("At least one Hetzner location must be specified.")
    missing_locs = [loc for loc in normalized_locs if loc not in loc_ids]
    if missing_locs:
        raise AvailabilityError(
            f"Location(s) not found in radar.iodev.org data: {', '.join(missing_locs)}."
        )

    avail_list: list[str] = []
    supp_list: list[str] = []
    unavail_list: list[str] = []
    for loc in normalized_locs:
        lid = loc_ids[loc]
        loc_avail = availability.get(lid)
        loc_supp = supported.get(lid)
        if not isinstance(loc_avail, list) or not isinstance(loc_supp, list):
            raise AvailabilityError(f"radar.iodev.org missing availability/supported list for '{loc}'.")
        if type_id in loc_supp:
            supp_list.append(loc)
        if type_id in loc_avail:
            avail_list.append(loc)
        else:
            unavail_list.append(loc)

    last_updated = status.get("lastUpdated")
    return AvailabilityReport(
        server_type=target_type,
        locations=normalized_locs,
        available_locations=tuple(avail_list),
        supported_locations=tuple(supp_list),
        unavailable_locations=tuple(unavail_list),
        last_updated=last_updated if isinstance(last_updated, str) else None,
    )


def check_availability(
    *,
    server_type: str = DEFAULT_SERVER_TYPE,
    locations: tuple[str, ...] = DEFAULT_LOCATIONS,
    url: str = RADAR_URL,
    timeout: int = 15,
) -> AvailabilityReport:
    """Fetch and parse live Hetzner Cloud availability from radar.iodev.org."""
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
    except (HTTPError, URLError, OSError, TimeoutError, UnicodeDecodeError) as exc:
        raise AvailabilityError(f"Failed to query {url}: {exc}") from exc

    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise AvailabilityError(f"Invalid JSON from {url}: {exc}") from exc

    return parse_radar_payload(payload, server_type=server_type, locations=locations)


def _write_step_summary(line: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-type", default=DEFAULT_SERVER_TYPE)
    parser.add_argument("--locations", default=",".join(DEFAULT_LOCATIONS))
    parser.add_argument("--url", default=RADAR_URL)
    parser.add_argument("--timeout", type=int, default=15)
    parser.add_argument("--mode", choices=("ci", "strict"), default="ci")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    locations = tuple(item.strip() for item in args.locations.split(",") if item.strip())
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"

    try:
        report = check_availability(
            server_type=args.server_type,
            locations=locations,
            url=args.url,
            timeout=args.timeout,
        )
    except AvailabilityError as exc:
        message = f"Could not check Hetzner availability via radar.iodev.org ({exc})."
        if args.mode == "strict":
            print(f"ERROR: {message}", file=sys.stderr)
            return 2
        if in_actions:
            print(f"::warning::{message} Deferring to apply-fallback.")
        else:
            print(f"WARNING: {message} Deferring to apply-fallback.", file=sys.stderr)
        _write_step_summary(f"- **Hetzner availability check**: warning ({exc}); deferred to `apply-fallback`")
        return 0

    summary = report.summary()
    print(summary, flush=True)
    _write_step_summary(f"- **{summary}**")

    if not report.any_available:
        msg = (
            f"Hetzner {report.server_type} is reported out of stock in all candidate locations "
            f"({', '.join(report.locations)})."
        )
        if in_actions:
            print(f"::error::{msg}")
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

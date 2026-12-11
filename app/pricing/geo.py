"""Coordinates for a place by postal code.

A load card does not always carry coordinates, and a load opened outside a feed may
miss origin coordinates too. The models were trained with coordinates, so missing
points are filled from a postal -> point table that ships with the model.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path

from .features import LoadFacts

Point = tuple[float, float]  # latitude, longitude
AREA = 3  # leading postal characters define an area: 780 in the US, H7G in Canada


def postal_key(code: str | None) -> str | None:
    """Postal code normalized to upper case without spaces; ZIP+4 keeps the first five digits."""
    key = "".join((code or "").split()).upper()
    if not key:
        return None
    return key[:5] if key[:5].isdigit() else key


@dataclass(frozen=True)
class Places:
    postal: dict[str, Point]  # full postal code
    area: dict[str, Point]  # postal area
    state: dict[str, Point]

    def write(self, path: Path) -> None:
        tables = {"postal": self.postal, "area": self.area, "state": self.state}
        path.write_text(json.dumps(tables, separators=(",", ":"), sort_keys=True) + "\n")

    @classmethod
    def read(cls, path: Path) -> Places:
        tables: dict[str, dict[str, list[float]]] = json.loads(path.read_text())
        return cls(
            **{
                name: {key: (lat, lon) for key, (lat, lon) in tables[name].items()}
                for name in ("postal", "area", "state")
            }
        )

    def locate(self, postal: str | None, state: str | None) -> Point | None:
        """Most precise known point: postal code, then area, then state."""
        key = postal_key(postal)
        if key is not None:
            point = self.postal.get(key) or self.area.get(key[:AREA])
            if point is not None:
                return point
        return self.state.get((state or "").upper())

    def complete(self, load: LoadFacts) -> LoadFacts:
        """Load with both endpoints located; known coordinates win over the lookup."""
        if load.origin_lat is None or load.origin_lon is None:
            point = self.locate(load.origin_zip, load.origin_state)
            if point is not None:
                load = replace(load, origin_lat=point[0], origin_lon=point[1])
        if load.destination_lat is None or load.destination_lon is None:
            point = self.locate(load.destination_zip, load.destination_state)
            if point is not None:
                load = replace(load, destination_lat=point[0], destination_lon=point[1])
        return load

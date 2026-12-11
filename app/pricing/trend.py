"""Weekly market level: how far company bids sat above the base price curve.

Display only: the dispatcher sees where prices for a vehicle class are going. The quote
itself takes the market level from the model itself.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Trend:
    weeks: list[str]  # ascending Monday starts, YYYY-MM-DD
    levels: dict[str, list[float]]  # vehicle class -> bid to curve ratio per week

    def write(self, path: Path) -> None:
        path.write_text(
            json.dumps({"weeks": self.weeks, "levels": self.levels}, separators=(",", ":")) + "\n"
        )

    @classmethod
    def read(cls, path: Path) -> Trend:
        table = json.loads(path.read_text())
        return cls(weeks=table["weeks"], levels=table["levels"])

    @classmethod
    def flat(cls, weeks: list[str], classes: list[str]) -> Trend:
        return cls(weeks=weeks, levels={klass: [1.0] * len(weeks) for klass in classes})

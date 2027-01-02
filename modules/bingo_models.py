"""Shared data structures for Community Day Bingo."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field, fields
from datetime import date

CACHE_FORMAT = 2
MALE_SYMBOL = "\u2642"
FEMALE_SYMBOL = "\u2640"

TYPE_ICON_IDS: dict[str, int] = {
    name: index
    for index, name in enumerate(
        [
            "NORMAL",
            "FIGHTING",
            "FLYING",
            "POISON",
            "GROUND",
            "ROCK",
            "BUG",
            "GHOST",
            "STEEL",
            "FIRE",
            "WATER",
            "GRASS",
            "ELECTRIC",
            "PSYCHIC",
            "ICE",
            "DRAGON",
            "DARK",
            "FAIRY",
        ],
        start=1,
    )
}


def normalise_key(name: str) -> str:
    """Turn a Pokémon name into a stable UPPER_SNAKE key."""
    text = (
        name.replace("\u2019", "")
        .replace("'", "")
        .replace(FEMALE_SYMBOL, " female")
        .replace(MALE_SYMBOL, " male")
    )
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").upper()


def type_icon_id(type_ref: str | int | None) -> int | None:
    """Convert a type name/constant/number into UICONS type id (1..18)."""
    if type_ref is None:
        return None
    if isinstance(type_ref, int):
        return type_ref if 1 <= type_ref <= 18 else None
    clean = str(type_ref).replace("POKEMON_TYPE_", "").strip().upper()
    return TYPE_ICON_IDS.get(clean)


@dataclass(frozen=True)
class Evolution:
    dex: int
    form_id: int | None = None
    requirement: str | None = None


@dataclass(frozen=True)
class MoveInfo:
    id: int
    name: str
    type_id: int | None
    fast: bool
    power: int | None = None


@dataclass(frozen=True)
class SpeciesStats:
    key: str
    dex: int
    species: str
    attack: int
    defense: int
    stamina: int
    male: float | None = None
    female: float | None = None
    types: tuple[int, ...] = ()
    form_id: int | None = None
    form_name: str | None = None
    default_form: bool = True
    family: int | None = None
    evolutions: tuple[Evolution, ...] = ()
    quick_moves: tuple[int, ...] = ()
    charged_moves: tuple[int, ...] = ()
    elite_quick_moves: tuple[int, ...] = ()
    elite_charged_moves: tuple[int, ...] = ()

    @property
    def genderless(self) -> bool:
        return self.male == 0 and self.female == 0

    def knows_move(self, move_id: int) -> str | None:
        for label, ids in (
            ("quick", self.quick_moves),
            ("charged", self.charged_moves),
            ("elite quick", self.elite_quick_moves),
            ("elite charged", self.elite_charged_moves),
        ):
            if move_id in ids:
                return label
        return None


@dataclass
class StatsData:
    species: dict[str, SpeciesStats]
    cp_multipliers: list[float]
    timestamp_ms: int | None = None
    source: str = "unknown"
    moves: dict[int, MoveInfo] = field(default_factory=dict)
    type_names: dict[int, str] = field(default_factory=dict)
    _by_form: dict[tuple[int, int], str] | None = field(
        default=None, repr=False, compare=False
    )
    _move_names: dict[str, list[MoveInfo]] | None = field(
        default=None, repr=False, compare=False
    )

    def _forms(self) -> dict[tuple[int, int], str]:
        if self._by_form is None:
            self._by_form = {
                (s.dex, s.form_id): k
                for k, s in self.species.items()
                if s.form_id is not None
            }
        return self._by_form

    def form_key(self, dex: int, form_id: int | None) -> str | None:
        if form_id is None:
            return self.default_key(dex)
        return self._forms().get((dex, form_id))

    def default_key(self, dex: int) -> str | None:
        return next(
            (k for k, s in self.species.items() if s.dex == dex and s.default_form),
            None,
        )

    def forms_of(self, dex: int) -> list[SpeciesStats]:
        return [s for s in self.species.values() if s.dex == dex]

    @staticmethod
    def _move_key(name: str) -> str:
        return re.sub(r"[^a-z0-9+]", "", name.lower())

    def moves_named(self, name: str) -> list[MoveInfo]:
        if self._move_names is None:
            index: dict[str, list[MoveInfo]] = {}
            for move in sorted(self.moves.values(), key=lambda m: m.id):
                index.setdefault(self._move_key(move.name), []).append(move)
            self._move_names = index
        return list(self._move_names.get(self._move_key(name), ()))

    def move_named(
        self,
        name: str,
        fast: bool | None = None,
        known_by: SpeciesStats | None = None,
    ) -> MoveInfo | None:
        found = self.moves_named(name)
        if not found:
            return None
        if fast is not None:
            found = [m for m in found if m.fast == fast] or found
        if known_by is not None:
            found = [m for m in found if known_by.knows_move(m.id)] or found
        return min(found, key=lambda m: (m.type_id is None, m.id))

    def evolution_targets(self, key: str) -> list[str]:
        out: list[str] = []
        for evo in self.species[key].evolutions:
            target = self.form_key(evo.dex, evo.form_id) or self.default_key(evo.dex)
            if target and target not in out:
                out.append(target)
        return out

    def evolution_line(self, key: str) -> list[str]:
        seen: list[str] = []
        queue = self.evolution_targets(key)
        while queue:
            current = queue.pop(0)
            if current not in seen:
                seen.append(current)
                queue.extend(self.evolution_targets(current))
        return seen

    def evolves_into(self, key: str, target_key: str) -> bool:
        return target_key in self.evolution_line(key)

    def to_json(self) -> dict:
        return {
            "format": CACHE_FORMAT,
            "timestamp_ms": self.timestamp_ms,
            "source": self.source,
            "cp_multipliers": self.cp_multipliers,
            "species": [asdict(s) for s in self.species.values()],
            "moves": [asdict(m) for m in self.moves.values()],
            "type_names": {str(k): v for k, v in self.type_names.items()},
        }

    @classmethod
    def from_json(cls, raw: dict) -> StatsData:
        known = {f.name for f in fields(SpeciesStats)}
        species: dict[str, SpeciesStats] = {}
        for row in raw["species"]:
            entry = {k: v for k, v in row.items() if k in known}
            entry["types"] = tuple(
                t for t in (type_icon_id(t) for t in row.get("types", ())) if t
            )
            entry["evolutions"] = tuple(
                Evolution(**e) for e in row.get("evolutions", ())
            )
            for name in (
                "quick_moves",
                "charged_moves",
                "elite_quick_moves",
                "elite_charged_moves",
            ):
                entry[name] = tuple(row.get(name, ()))
            species[entry["key"]] = SpeciesStats(**entry)
        return cls(
            species=species,
            cp_multipliers=[float(x) for x in raw["cp_multipliers"]],
            timestamp_ms=raw.get("timestamp_ms"),
            source=raw.get("source", "unknown"),
            moves={m["id"]: MoveInfo(**m) for m in raw.get("moves", [])},
            type_names={int(k): v for k, v in raw.get("type_names", {}).items()},
        )


@dataclass
class PokemonRef:
    name: str
    key: str | None = None
    dex: int | None = None
    form_id: int | None = None
    bonus: bool = False
    day: str | None = None

    @property
    def resolved(self) -> bool:
        return self.key is not None


@dataclass
class FeaturedAttack:
    pokemon: PokemonRef
    evolution: PokemonRef
    move: str
    category: str = "charged"
    move_id: int | None = None
    move_type_id: int | None = None
    availability: str | None = None
    via: str | None = None


@dataclass
class Theme:
    kind: str  # "monthly" | "year_end"
    title: str
    event_key: str
    pokemon: list[PokemonRef] = field(default_factory=list)
    source_url: str | None = None
    updated_at: str | None = None
    manual: bool = False
    hero_url: str | None = None
    event_dates: list[str] = field(default_factory=list)
    attacks: list[FeaturedAttack] = field(default_factory=list)
    event_type: str = "community_day"  # "community_day" | "classic"

    @property
    def ends_on(self) -> date | None:
        return max((date.fromisoformat(d) for d in self.event_dates), default=None)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> Theme:
        known = {f.name for f in fields(cls)}
        data = {k: v for k, v in raw.items() if k in known}
        data["pokemon"] = [PokemonRef(**p) for p in raw.get("pokemon", [])]
        data["attacks"] = [
            FeaturedAttack(
                **{
                    **a,
                    "pokemon": PokemonRef(**a["pokemon"]),
                    "evolution": PokemonRef(**a["evolution"]),
                }
            )
            for a in raw.get("attacks", [])
        ]
        return cls(**data)


@dataclass
class ScrapedPokemon:
    name: str
    day: str | None = None
    bonus: bool = False
    shiny: bool = False


@dataclass
class ScrapedAttack:
    from_name: str
    to_name: str
    category: str
    move: str
    parent_name: str | None = None


@dataclass
class ScrapedEvent:
    title: str
    url: str
    kind: str  # "monthly" | "year_end"
    pokemon: list[ScrapedPokemon]
    year: int | None = None
    month: int | None = None
    hero_url: str | None = None
    attacks: list[ScrapedAttack] = field(default_factory=list)
    dates: list[date] = field(default_factory=list)
    variant: str = "community_day"


@dataclass
class Cell:
    lines: list[str] = field(default_factory=list)
    label: str | None = None
    key: str | None = None
    free: bool = False
    placeholder: bool = False


@dataclass
class Card:
    layout: str  # "monthly" | "year_end"
    event_key: str
    columns: int
    cells: list[Cell]
    keys: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Profile:
    keys: tuple[str, ...]

    @property
    def key(self) -> str:
        return self.keys[0]


@dataclass(frozen=True)
class ExtendedPlan:
    profiles: tuple[Profile, ...]
    marker: str  # "none" | "type" | "gender" | "pokemon"
    genders: tuple[str | None, ...]
    layout: str  # "table" | "lineup"
    types: tuple[tuple[int, ...], ...] = ()


@dataclass
class CpReading:
    candidates: list[int] = field(default_factory=list)
    confident: bool = False

    @property
    def best(self) -> int | None:
        return self.candidates[0] if self.candidates else None


@dataclass
class Appraisal:
    cp: CpReading = field(default_factory=CpReading)
    species_hints: dict[str, str] = field(default_factory=dict)
    caught_on: list[date] = field(default_factory=list)
    caught_raw: str | None = None
    date_order: str | None = None  # "dmy" | "mdy" | None
    tag: str | None = None  # "XXL" | "XXS" | "XL" | "XS" | None
    tag_checked: bool = False
    tag_record: bool = False
    gender: str | None = None  # "♂" | "♀" | None


@dataclass
class GroupCell:
    row: int
    col: int
    cp: int | None
    cp_confident: bool
    glow: bool
    shiny: bool = False
    name: str | None = None


@dataclass
class GroupScreen:
    cells: list[GroupCell] = field(default_factory=list)


@dataclass(frozen=True)
class SquareSpec:
    index: int
    key: str
    species: str
    low: int
    high: int
    clue: str | None = None
    genderless: bool = False

    @property
    def label(self) -> str:
        return f"CP {self.low}-{self.high}" + (f" {self.clue}" if self.clue else "")


@dataclass
class Verdict:
    outcome: str  # "reject" | "review" | "pending_group"
    reason: str
    square: int | None = None
    cps: list[int] = field(default_factory=list)
    date_ok: bool = False
    date_order: str | None = None


@dataclass
class PendingSquare:
    index: int
    cps: list[int]
    low: int
    high: int
    date_ok: bool = False


@dataclass
class GroupResult:
    verified: list[int] = field(default_factory=list)
    review: list[tuple[int, str]] = field(default_factory=list)
    unmatched: list[int] = field(default_factory=list)
    used: set[tuple[int, int]] = field(default_factory=set)


@dataclass(frozen=True)
class Placement:
    user_id: int
    complete_at: int  # epoch ms
    rank: int


@dataclass
class JoinResult:
    theme: Theme
    newly_joined: bool


@dataclass
class Completion:
    user_id: int
    rank: int
    medal: str
    complete_at: int
    draw: bool


@dataclass
class ReviewRequest:
    review_id: str
    user_id: int
    stage: str
    square_label: str
    reason: str


@dataclass
class Outcome:
    kind: str  # rejected | unclear | pending | review | verified | waiting
    message: str
    review: ReviewRequest | None = None
    reviews: list[ReviewRequest] | None = None
    completed: Completion | None = None


@dataclass
class DecisionOutcome:
    user_id: int
    approved: bool
    message: str
    completed: Completion | None = None


@dataclass
class ProgressRow:
    index: int
    label: str
    status: str  # open | pending_group | review | verified
    note: str = ""


@dataclass
class Progress:
    theme: Theme
    rows: list[ProgressRow]
    complete_at: int | None


@dataclass
class RenderedCard:
    png: bytes
    card: Card
    theme: Theme
    notice: str | None = None


@dataclass
class RefreshResult:
    changed: bool
    theme: Theme | None
    message: str


@dataclass
class UiconsResult:
    base: str
    summary: str

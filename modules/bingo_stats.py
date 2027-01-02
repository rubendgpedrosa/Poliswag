"""Pokémon base stats, CP maths, name/form resolution and extended stat profiles."""

from __future__ import annotations

import gzip
import json
import logging
import math
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

import requests

from modules.bingo_models import (
    CACHE_FORMAT,
    FEMALE_SYMBOL,
    MALE_SYMBOL,
    Evolution,
    ExtendedPlan,
    MoveInfo,
    PokemonRef,
    Profile,
    SpeciesStats,
    StatsData,
    normalise_key,
    type_icon_id,
)

LOGGER = logging.getLogger(__name__)

ASSETS_DIR = Path(__file__).resolve().parents[1] / "templates" / "bingo"
BUNDLED_SNAPSHOT = ASSETS_DIR / "snapshot.json.gz"
BUNDLED_SUPPLEMENTARY = ASSETS_DIR / "supplementary.json"

OVERRIDABLE = (
    "attack",
    "defense",
    "stamina",
    "types",
    "quickMoves",
    "chargedMoves",
    "eliteQuickMoves",
    "eliteChargedMoves",
    "evolutions",
)
DEFAULT_REGIONAL = ("alola", "galar", "hisui", "paldea")
DEFAULT_MAX_COLUMNS = 2
DIFFERENTIATION_METHODS = ("auto", "type", "gender", "pokemon")
MIN_SPECIES_COUNT = 500
MAX_DOWNLOAD_BYTES = 35 * 1024 * 1024


class MasterfileError(Exception):
    """Raised when a masterfile payload fails validation."""


def level_multiplier(cp_multipliers: list[float], level: float) -> float:
    """CP multiplier for a whole or half level."""
    whole = int(level)
    low = cp_multipliers[whole - 1]
    if level == whole:
        return low
    high = cp_multipliers[whole]
    return math.sqrt((low * low + high * high) / 2)


def cp_for_level(
    stats: SpeciesStats,
    cp_multipliers: list[float],
    level: float,
    attack_iv: int = 15,
    defense_iv: int = 15,
    stamina_iv: int = 15,
) -> int:
    mult = level_multiplier(cp_multipliers, level)
    attack = (stats.attack + attack_iv) * mult
    defense = (stats.defense + defense_iv) * mult
    stamina = (stats.stamina + stamina_iv) * mult
    return max(10, math.floor(0.1 * math.sqrt(attack * attack * defense * stamina)))


def is_masterfile(raw) -> bool:
    return isinstance(raw, dict) and all(
        isinstance(raw.get(k), dict) for k in ("pokemon", "forms", "moves")
    )


def _parse_evolutions(items) -> tuple[Evolution, ...]:
    out: list[Evolution] = []
    for item in items or ():
        try:
            out.append(
                Evolution(
                    int(item["evoId"]),
                    item.get("formId"),
                    item.get("questRequirement"),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return tuple(out)


def parse_masterfile(raw, source: str = "masterfile") -> StatsData:
    if not is_masterfile(raw):
        raise MasterfileError("Masterfile inválido (faltam pokemon, forms ou moves).")
    species: dict[str, SpeciesStats] = {}
    for record in raw["pokemon"].values():
        try:
            dex = int(record["pokedexId"])
            name = str(record["pokemonName"])
        except (KeyError, TypeError, ValueError):
            continue
        default_form = record.get("defaultFormId")
        form_ids = list(
            record.get("forms")
            or ([default_form] if default_form is not None else [None])
        )
        base_key = normalise_key(name)
        for form_id in form_ids:
            form = raw["forms"].get(str(form_id), {}) if form_id is not None else {}
            if form.get("isCostume"):
                continue
            merged = {k: record.get(k) for k in OVERRIDABLE}
            merged.update({k: form[k] for k in OVERRIDABLE if k in form})
            try:
                attack = int(merged["attack"])
                defense = int(merged["defense"])
                stamina = int(merged["stamina"])
            except (KeyError, TypeError, ValueError):
                continue
            is_default = form_id is None or form_id == default_form
            key = (
                base_key
                if is_default
                else normalise_key(form.get("proto") or f"{name}_{form_id}")
            )
            if key in species:
                continue
            species[key] = SpeciesStats(
                key=key,
                dex=dex,
                species=base_key,
                attack=attack,
                defense=defense,
                stamina=stamina,
                types=tuple(
                    t
                    for t in (type_icon_id(t) for t in merged["types"] or ())
                    if t is not None
                ),
                form_id=form_id if form_id is not None else None,
                form_name=form.get("formName"),
                default_form=is_default,
                family=record.get("family"),
                evolutions=_parse_evolutions(merged["evolutions"]),
                quick_moves=tuple(merged["quickMoves"] or ()),
                charged_moves=tuple(merged["chargedMoves"] or ()),
                elite_quick_moves=tuple(merged["eliteQuickMoves"] or ()),
                elite_charged_moves=tuple(merged["eliteChargedMoves"] or ()),
            )
    moves: dict[int, MoveInfo] = {}
    for record in raw["moves"].values():
        try:
            move = MoveInfo(
                int(record["moveId"]),
                str(record["moveName"]),
                type_icon_id(record.get("type")),
                bool(record.get("fast")),
                record.get("power"),
            )
        except (KeyError, TypeError, ValueError):
            continue
        moves[move.id] = move
    type_names: dict[int, str] = {}
    for record in (raw.get("types") or {}).values():
        try:
            type_names[int(record["typeId"])] = str(record["typeName"])
        except (KeyError, TypeError, ValueError):
            continue
    return StatsData(
        species=species,
        cp_multipliers=[],
        source=source,
        moves=moves,
        type_names=type_names,
    )


@dataclass
class Supplementary:
    cp_multipliers: list[float] = field(default_factory=list)
    gender: dict[int, tuple[float | None, float | None]] = field(default_factory=dict)
    source: str = "bundled"

    @classmethod
    def load(cls, path: Path) -> Supplementary | None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return cls(
                [float(x) for x in raw["cp_multipliers"]],
                {int(d): (v[0], v[1]) for d, v in raw.get("gender", {}).items()},
                raw.get("source", "bundled"),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None


def apply_supplementary(data: StatsData, supp: Supplementary | None) -> StatsData:
    if supp is None:
        return data
    if not data.cp_multipliers:
        data.cp_multipliers = list(supp.cp_multipliers)
    for key, spec in list(data.species.items()):
        if spec.male is None and spec.female is None and spec.dex in supp.gender:
            male, female = supp.gender[spec.dex]
            data.species[key] = replace(spec, male=male, female=female)
    return data


def validate_stats(data: StatsData, previous: StatsData | None = None) -> None:
    if len(data.species) < MIN_SPECIES_COUNT:
        raise MasterfileError(f"Poucas espécies no masterfile ({len(data.species)}).")
    if len(data.cp_multipliers) < 40:
        raise MasterfileError("Faltam multiplicadores de CP.")
    if not data.moves:
        raise MasterfileError("Faltam movimentos no masterfile.")
    if previous and len(data.species) < int(len(previous.species) * 0.8):
        raise MasterfileError("Masterfile muito mais pequeno que a cópia anterior.")


class BingoStatsProvider:
    """Loads bundled stats offline and refreshes from WatWowMap raw masterfile."""

    def __init__(
        self,
        masterfile_url: str,
        cache_path: Path,
        *,
        snapshot_path: Path = BUNDLED_SNAPSHOT,
        supplementary_path: Path = BUNDLED_SUPPLEMENTARY,
        user_agent: str = "Poliswag-Bingo/1.0 (+https://pogoleiria.pt)",
    ) -> None:
        self.masterfile_url = masterfile_url
        self.cache_path = cache_path
        self.snapshot_path = snapshot_path
        self.supplementary_path = supplementary_path
        self.user_agent = user_agent
        self._data: StatsData | None = None
        self._supp = Supplementary.load(supplementary_path)

    def _load_bundled(self) -> StatsData:
        if self.snapshot_path.suffix == ".gz":
            with gzip.open(self.snapshot_path, "rt", encoding="utf-8") as fh:
                raw = json.load(fh)
        else:
            raw = json.loads(self.snapshot_path.read_text(encoding="utf-8"))
        data = StatsData.from_json(raw)
        return apply_supplementary(data, self._supp)

    def _load_cache(self) -> StatsData | None:
        if not self.cache_path.exists():
            return None
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if raw.get("format") != CACHE_FORMAT:
                return None
            data = StatsData.from_json(raw)
            data = apply_supplementary(data, self._supp)
            validate_stats(data)
            return data
        except (OSError, ValueError, KeyError, MasterfileError) as exc:
            LOGGER.warning("Bingo stats cache unreadable, using snapshot: %s", exc)
            return None

    def get(self) -> StatsData:
        if self._data is None:
            self._data = self._load_cache() or self._load_bundled()
        return self._data

    def refresh(self, *, timeout_s: int = 30) -> bool:
        if not self.masterfile_url:
            return False
        current = self.get()
        try:
            resp = requests.get(
                self.masterfile_url,
                headers={"User-Agent": self.user_agent},
                timeout=timeout_s,
            )
            resp.raise_for_status()
            if len(resp.content) > MAX_DOWNLOAD_BYTES:
                raise MasterfileError("Ficheiro masterfile demasiado grande.")
            raw = resp.json()
            parsed = parse_masterfile(raw, source=self.masterfile_url)
            parsed.timestamp_ms = int(time.time() * 1000)
            parsed = apply_supplementary(parsed, self._supp)
            validate_stats(parsed, previous=current)
        except (requests.RequestException, ValueError, MasterfileError) as exc:
            LOGGER.warning("Bingo stats refresh failed: %s", exc)
            return False

        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(parsed.to_json()), encoding="utf-8")
        tmp.replace(self.cache_path)
        self._data = parsed
        return True


def form_aliases(form_name: str) -> set[str]:
    """Match English and Portuguese form phrasing (Alola / Alolan / de Alola)."""
    base = form_name.lower().strip()
    out = {
        base,
        base + "n",
        base + "an",
        f"{base} form",
        f"{base} forme",
        f"{base}n form",
        f"{base}n forme",
        f"de {base}",
        f"forma {base}",
        f"forma de {base}",
    }
    if base.endswith("ian"):
        root = base[:-3]
        out.update({root, root + "n", f"de {root}", f"forma de {root}"})
    elif base.endswith("an"):
        root = base[:-2]
        out.update({root, f"de {root}", f"forma de {root}"})
    return out


class NameResolver:
    """Resolve scraped/user Pokémon names (EN or PT) into species + form."""

    def __init__(self, stats: StatsData) -> None:
        self.stats = stats
        self._species: dict[str, int] = {}
        for spec in stats.species.values():
            if spec.default_form:
                self._species.setdefault(spec.species, spec.dex)

    def _split(self, words: list[str]) -> tuple[int, list[str]] | None:
        # Prefix form: "Alolan Vulpix" -> (37, ["Alolan"])
        for i in range(len(words)):
            dex = self._species.get(normalise_key(" ".join(words[i:])))
            if dex is not None:
                return dex, words[:i]
        # Suffix form (Portuguese): "Vulpix de Alola" -> (37, ["de", "Alola"])
        for i in range(len(words), 0, -1):
            dex = self._species.get(normalise_key(" ".join(words[:i])))
            if dex is not None:
                return dex, words[i:]
        return None

    def _form(self, dex: int, qualifier: list[str]) -> SpeciesStats | None:
        default_key = self.stats.default_key(dex)
        if default_key is None:
            return None
        default = self.stats.species[default_key]
        if not qualifier:
            return default
        phrase = " ".join(qualifier).lower()
        non_stop = [w.lower() for w in qualifier if w.lower() not in ("de", "da", "do")]
        for form in self.stats.forms_of(dex):
            if form.default_form or not form.form_name:
                continue
            aliases = form_aliases(form.form_name)
            if phrase in aliases or (non_stop and all(w in aliases for w in non_stop)):
                return form
        return None

    def resolve(self, name: str, bonus: bool = False) -> PokemonRef:
        clean = name.strip().rstrip("*").strip()
        if not clean:
            return PokemonRef(name=clean, bonus=bonus)
        direct_key = normalise_key(clean)
        if direct_key in self.stats.species:
            spec = self.stats.species[direct_key]
            return PokemonRef(
                name=clean,
                key=spec.key,
                dex=spec.dex,
                form_id=spec.form_id,
                bonus=bonus,
            )
        found = self._split(clean.split())
        if found is None:
            return PokemonRef(name=clean, bonus=bonus)
        dex, qualifier = found
        form = self._form(dex, qualifier)
        if form is None:
            default_key = self.stats.default_key(dex)
            if default_key is None:
                return PokemonRef(name=clean, bonus=bonus)
            form = self.stats.species[default_key]
        return PokemonRef(
            name=clean,
            key=form.key,
            dex=form.dex,
            form_id=form.form_id,
            bonus=bonus,
        )

    def resolve_key(self, key: str, bonus: bool = False) -> PokemonRef:
        spec = self.stats.species[key]
        return PokemonRef(
            name=spec.species.replace("_", " ").title(),
            key=spec.key,
            dex=spec.dex,
            form_id=spec.form_id,
            bonus=bonus,
        )


def _is_regional(stats: StatsData, key: str, markers: tuple[str, ...]) -> bool:
    form = stats.species[key]
    text = f"{form.form_name or ''} {form.key}".lower()
    return any(m in text for m in markers)


def implied_variants(
    stats: StatsData, key: str, markers: tuple[str, ...] = DEFAULT_REGIONAL
) -> list[str]:
    form = stats.species[key]
    if not form.default_form or (form.form_name or "").strip().lower() in (
        "",
        "normal",
    ):
        return []
    return [
        f.key
        for f in stats.forms_of(form.dex)
        if f.key != key and not _is_regional(stats, f.key, markers)
    ]


def variant_keys(
    stats: StatsData, featured: list[str], markers: tuple[str, ...] = DEFAULT_REGIONAL
) -> list[str]:
    out = [k for k in dict.fromkeys(featured) if k in stats.species]
    for key in list(out):
        for implied in implied_variants(stats, key, markers):
            if implied not in out:
                out.append(implied)
    return out


def stat_profiles(stats: StatsData, keys: list[str]) -> list[Profile]:
    groups: dict[tuple[int, int, int], list[str]] = {}
    for key in keys:
        spec = stats.species[key]
        groups.setdefault((spec.attack, spec.defense, spec.stamina), []).append(key)
    return [Profile(tuple(members)) for members in groups.values()]


def _gender_of(stats: StatsData, profile: Profile) -> str | None:
    found = set()
    for key in profile.keys:
        name = (stats.species[key].form_name or "").strip().lower()
        if name == "male":
            found.add(MALE_SYMBOL)
        elif name == "female":
            found.add(FEMALE_SYMBOL)
    return found.pop() if len(found) == 1 else None


def _types_tell_apart(stats: StatsData, profiles: tuple[Profile, ...]) -> bool:
    typings = []
    for profile in profiles:
        own = {stats.species[k].types for k in profile.keys}
        if len(own) != 1:
            return False
        typings.append(own.pop())
    return len(set(typings)) == len(typings)


def distinguishing_types(
    stats: StatsData, profiles: tuple[Profile, ...]
) -> tuple[tuple[int, ...], ...]:
    typings = [stats.species[p.key].types for p in profiles]
    marks = []
    for idx, own in enumerate(typings):
        others = {t for j, other in enumerate(typings) if j != idx for t in other}
        marks.append(tuple(t for t in own if t not in others) or own)
    return tuple(marks)


def plan_extended(
    stats: StatsData,
    featured: list[str],
    method: str = "auto",
    max_columns: int = DEFAULT_MAX_COLUMNS,
    markers: tuple[str, ...] = DEFAULT_REGIONAL,
) -> ExtendedPlan:
    if method not in DIFFERENTIATION_METHODS:
        raise ValueError(
            f"differentiation deve ser um de: {', '.join(DIFFERENTIATION_METHODS)}"
        )
    profiles = tuple(stat_profiles(stats, variant_keys(stats, featured, markers)))
    if not profiles:
        return ExtendedPlan((), "none", (), "table")
    genders = tuple(_gender_of(stats, p) for p in profiles)
    if len(profiles) == 1:
        return ExtendedPlan(profiles, "none", genders, "table")
    if len(profiles) > max(1, int(max_columns)):
        return ExtendedPlan(profiles, "pokemon", genders, "lineup")

    gender_ok = all(genders) and len(set(genders)) == len(genders)
    if method == "type":
        marker = "type"
    elif method == "pokemon":
        marker = "pokemon"
    elif method == "gender" and gender_ok:
        marker = "gender"
    elif _types_tell_apart(stats, profiles):
        marker = "type"
    elif gender_ok:
        marker = "gender"
    else:
        marker = "pokemon"
    types = distinguishing_types(stats, profiles) if marker == "type" else ()
    return ExtendedPlan(profiles, marker, genders, "table", types)

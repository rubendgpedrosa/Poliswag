"""Conservative deterministic verification and PT-PT standings formatting."""

from __future__ import annotations

import datetime as dt
import re
from difflib import SequenceMatcher
from typing import Callable
from zoneinfo import ZoneInfo

from modules.bingo_models import (
    FEMALE_SYMBOL,
    MALE_SYMBOL,
    Appraisal,
    Card,
    GroupCell,
    GroupResult,
    GroupScreen,
    PendingSquare,
    Placement,
    Progress,
    SquareSpec,
    StatsData,
    Verdict,
    normalise_key,
)

CP_MARGIN = 3
LISBON_TZ = ZoneInfo("Europe/Lisbon")

GOLD = "\U0001f947"
SILVER = "\U0001f948"
BRONZE = "\U0001f949"
FINISHER = "\U0001f3c5"

VERIFIED = "verified"
PENDING_GROUP = "pending_group"
REVIEW = "review"


def medal_for_rank(rank: int) -> str:
    return {1: GOLD, 2: SILVER, 3: BRONZE}.get(rank, FINISHER)


def rank_placements(times: dict[int, int]) -> list[Placement]:
    ordered = sorted(times.items(), key=lambda kv: (kv[1], kv[0]))
    return [
        Placement(user, at, 1 + sum(1 for _, other in ordered if other < at))
        for user, at in ordered
    ]


def format_time_lisbon(ms: int) -> str:
    when = dt.datetime.fromtimestamp(ms / 1000, LISBON_TZ)
    return when.strftime("%d/%m %H:%M:%S")


def format_results(
    title: str,
    placements: list[Placement],
    mention: Callable[[int], str],
    entrants: int | None = None,
) -> str:
    if not placements:
        extra = f" ({entrants} inscritos)" if entrants else ""
        return f"**{title}**\nAinda ninguém completou o cartão{extra}."
    lines = [f"**{title}**"]
    for rank in (1, 2, 3):
        group = [p for p in placements if p.rank == rank]
        for placement in group:
            draw = " (empate)" if len(group) > 1 else ""
            lines.append(
                f"{medal_for_rank(rank)} {mention(placement.user_id)} — "
                f"{format_time_lisbon(placement.complete_at)}{draw}"
            )
    finishers = [p for p in placements if p.rank > 3]
    if finishers:
        lines.append(
            f"{FINISHER} Completaram: "
            + ", ".join(mention(p.user_id) for p in finishers)
        )
    return "\n".join(lines)


def format_progress(progress: Progress) -> str:
    icons = {
        "open": "\u2b1c",
        PENDING_GROUP: "\u23f3",
        REVIEW: "\U0001f50e",
        VERIFIED: "\u2705",
    }
    labels = {
        "open": "por preencher",
        PENDING_GROUP: "falta a captura da lista",
        REVIEW: "em revisão pela moderação",
        VERIFIED: "verificado",
    }
    done = sum(1 for r in progress.rows if r.status == VERIFIED)
    lines = [f"**{progress.theme.title}** — {done}/{len(progress.rows)} verificados"]
    default_icon = "\u2b1c"
    for row in progress.rows:
        icon = icons.get(row.status, default_icon)
        label = labels.get(row.status, row.status)
        lines.append(f"{icon} **#{row.index + 1}** {row.label} — {label}")
    return "\n".join(lines)


def next_steps(progress: Progress) -> str:
    def _nums(rows) -> str:
        return ", ".join(str(r.index + 1) for r in rows)

    open_rows = [r for r in progress.rows if r.status == "open"]
    waiting = [r for r in progress.rows if r.status == PENDING_GROUP]
    staff = [r for r in progress.rows if r.status == REVIEW]
    lines = []
    if waiting:
        lines.append(
            f"\u27a1\ufe0f Envia a captura da tua **lista de Pokémon** (todos juntos) "
            f"para confirmar o quadrado {_nums(waiting)}."
        )
    if open_rows:
        lines.append(
            f"\u27a1\ufe0f Ainda por fazer: quadrado {_nums(open_rows)}. "
            "Envia a página de cada Pokémon (abre *Avaliar* para mostrar a data de captura)."
        )
    if staff:
        lines.append(
            f"\U0001f50e Em revisão pela moderação: quadrado {_nums(staff)}. "
            "Avisamos assim que for decidido."
        )
    if not lines:
        lines.append("\U0001f389 Todos os quadrados estão verificados!")
    return "\n".join(lines)


def squares_from_card(card: Card, stats: StatsData) -> list[SquareSpec]:
    specs: list[SquareSpec] = []
    for index, cell in enumerate(card.cells):
        if cell.free or cell.placeholder or not cell.lines or not cell.key:
            continue
        match = re.match(r"CP:\s*(\d+)-(\d+)", cell.lines[0])
        if not match:
            continue
        known = stats.species.get(cell.key)
        species = normalise_key(known.species) if known else normalise_key(cell.key)
        specs.append(
            SquareSpec(
                index=index,
                key=cell.key,
                species=species,
                low=int(match.group(1)),
                high=int(match.group(2)),
                clue=cell.lines[1] if len(cell.lines) > 1 else None,
                genderless=bool(known and known.genderless),
            )
        )
    return specs


def _clue_state(square: SquareSpec, appraisal: Appraisal) -> str:
    clue = square.clue
    if clue is None:
        return "ok"
    if clue in (MALE_SYMBOL, FEMALE_SYMBOL):
        if appraisal.gender is None:
            return "mismatch" if square.genderless else "unknown"
        return "ok" if appraisal.gender == clue else "mismatch"
    if not appraisal.tag_checked:
        return "unknown"
    if appraisal.tag == clue:
        return "ok"
    if appraisal.tag is not None:
        return "mismatch"
    return "mismatch" if clue in ("XXL", "XXS") else "unknown"


def _hint_matches_square(hint: str, square: SquareSpec) -> bool:
    return hint in (square.species, square.key) or hint.endswith("_" + square.species)


def judge_pokemon(
    appraisal: Appraisal,
    open_squares: list[SquareSpec],
    event_days: list[dt.date] | None,
    date_order: str | None = None,
) -> Verdict:
    if not open_squares:
        return Verdict("reject", "Todos os quadrados do teu cartão já têm submissão.")

    hints = {k: v for k, v in appraisal.species_hints.items() if len(v) >= 4}
    reliable = {
        k: v for k, v in hints.items() if k in ("caught_line", "candy", "visual")
    }
    matching = [
        s
        for s in open_squares
        if any(_hint_matches_square(h, s) for h in hints.values())
    ]
    if not matching:
        if reliable:
            seen = ", ".join(sorted(set(reliable.values())))
            return Verdict(
                "reject",
                f"Esse Pokémon não parece pertencer a este evento (a captura mostra {seen}).",
            )
        if len({s.species for s in open_squares}) == 1:
            matching = list(open_squares)
            species_certain = False
        else:
            return Verdict(
                "review", "Não consegui identificar qual é o Pokémon na captura."
            )
    else:
        species_certain = bool(reliable) and any(
            _hint_matches_square(h, s) for s in matching for h in reliable.values()
        )

    date_ok = False
    candidates = list(dict.fromkeys(appraisal.caught_on))
    if event_days and candidates:
        order = appraisal.date_order or date_order
        if len(candidates) == 2 and order in ("dmy", "mdy"):
            candidates = [candidates[0] if order == "dmy" else candidates[1]]
        inside = [d in event_days for d in candidates]
        shown = appraisal.caught_raw or "uma data anterior"
        if not any(inside):
            return Verdict(
                "reject",
                f"Esse Pokémon foi apanhado em {shown}, que não é um dia do evento.",
            )
        if not all(inside):
            return Verdict(
                "review",
                f"A data de captura {shown} é ambígua (dia/mês vs mês/dia) e só uma leitura cai no evento.",
                matching[0].index,
            )
        date_ok = True

    cps = appraisal.cp.candidates
    in_range = [s for s in matching if any(s.low <= cp <= s.high for cp in cps)]
    if not in_range:
        if not cps:
            return Verdict(
                "review", "Não consegui ler o CP na captura.", matching[0].index
            )
        near = any(
            s.low - CP_MARGIN <= cp <= s.high + CP_MARGIN
            for s in matching
            for cp in cps
        )
        if appraisal.cp.confident and not near:
            return Verdict(
                "reject",
                f"CP {appraisal.cp.best} não entra no intervalo de nenhum quadrado em aberto.",
                cps=cps,
            )
        return Verdict(
            "review",
            f"A leitura do CP ({', '.join(map(str, cps))}) é incerta ou está no limite de um intervalo.",
            matching[0].index,
            cps,
        )

    states = [(s, _clue_state(s, appraisal)) for s in in_range]
    ok = [s for s, state in states if state == "ok"]
    if ok:
        best = sorted(ok, key=lambda s: (s.clue is None, s.index))[0]
        if not species_certain:
            return Verdict(
                "review",
                "O CP e o requisito coincidem, mas não consegui confirmar a espécie.",
                best.index,
                cps,
            )
        return Verdict(
            PENDING_GROUP,
            "Parece tudo certo.",
            best.index,
            cps,
            date_ok=date_ok,
            date_order=appraisal.date_order,
        )
    unknown = [s for s, state in states if state == "unknown"]
    if unknown:
        what = unknown[0].clue
        return Verdict(
            "review",
            f"Não consegui confirmar o requisito ({what}) na captura.",
            unknown[0].index,
            cps,
        )
    needs = sorted({s.clue for s in in_range if s.clue})
    return Verdict(
        "reject",
        f"Esse Pokémon não cumpre o requisito do quadrado ({', '.join(needs)}).",
        cps=cps,
    )


def judge_group(group: GroupScreen, pending: list[PendingSquare]) -> GroupResult:
    result = GroupResult()
    used: set[tuple[int, int]] = set()
    for square in pending:
        cells = [
            c
            for c in group.cells
            if c.cp is not None
            and (not square.cps or c.cp in square.cps)
            and square.low <= c.cp <= square.high
            and (c.row, c.col) not in used
        ]
        glowing = [c for c in cells if c.glow and not c.shiny]
        if cells and (square.date_ok or glowing):
            chosen = glowing[0] if glowing else cells[0]
            used.add((chosen.row, chosen.col))
            result.verified.append(square.index)
        elif cells:
            used.add((cells[0].row, cells[0].col))
            result.review.append(
                (
                    square.index,
                    "Esse CP aparece na lista, mas a data de captura não foi lida na página "
                    "do Pokémon e não se vê o halo azul do próprio dia.",
                )
            )
        else:
            result.unmatched.append(square.index)
    result.used = used
    return result


def name_matches_species(name: str | None, species: str) -> bool:
    seen, want = normalise_key(name or ""), normalise_key(species)
    if not seen or not want:
        return False
    if seen == want:
        return True
    return (
        min(len(seen), len(want)) >= 5
        and abs(len(seen) - len(want)) <= 1
        and SequenceMatcher(None, seen, want).ratio() >= 0.8
    )


def group_only_matches(
    group: GroupScreen,
    open_squares: list[SquareSpec],
    used: set[tuple[int, int]],
    today_is_event_day: bool,
) -> list[tuple[int, GroupCell]]:
    if not today_is_event_day:
        return []
    taken, found = set(used), []
    for square in open_squares:
        if square.clue is not None or "_" in square.key:
            continue
        for cell in group.cells:
            if (
                (cell.row, cell.col) in taken
                or cell.cp is None
                or not cell.cp_confident
                or cell.shiny
                or not cell.glow
            ):
                continue
            if square.low <= cell.cp <= square.high and name_matches_species(
                cell.name, square.species
            ):
                taken.add((cell.row, cell.col))
                found.append((square.index, cell))
                break
    return found

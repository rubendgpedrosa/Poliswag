"""Application service for Community Day Bingo (no Discord imports)."""

from __future__ import annotations

import asyncio
import calendar
import datetime as dt
import io
import logging
import re
import secrets
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, UnidentifiedImageError

from modules.bingo_cards import DEFAULT_RULES, CardError, CardGenerator
from modules.bingo_icons import (
    DEFAULT_COLOURS,
    UiconsProvider,
    dominant_colour,
    normalise_uicons_base,
    shade,
)
from modules.bingo_judge import (
    PENDING_GROUP,
    REVIEW,
    VERIFIED,
    format_progress,
    format_results,
    group_only_matches,
    judge_group,
    judge_pokemon,
    medal_for_rank,
    next_steps,
    squares_from_card,
)
from modules.bingo_models import (
    Card,
    Completion,
    DecisionOutcome,
    FeaturedAttack,
    JoinResult,
    Outcome,
    PendingSquare,
    PokemonRef,
    Progress,
    ProgressRow,
    RefreshResult,
    RenderedCard,
    ReviewRequest,
    ScrapedAttack,
    ScrapedEvent,
    SquareSpec,
    Theme,
    UiconsResult,
    type_icon_id,
)
from modules.bingo_renderer import (
    AttackAsset,
    BingoCardRenderer,
    LineupRow,
    RenderAssets,
)
from modules.bingo_scraper import BingoHttpClient, PogoNewsScraper
from modules.bingo_stats import (
    DEFAULT_MAX_COLUMNS,
    DEFAULT_REGIONAL,
    BingoStatsProvider,
    NameResolver,
    plan_extended,
)
from modules.bingo_store import BingoStore
from modules.bingo_vision import BingoVisionClient, VisionError
from modules.config import Config

LOGGER = logging.getLogger(__name__)

MAX_HEADER_SPRITES = 10
MAX_SCREENSHOT_BYTES = 12 * 1024 * 1024
RETENTION_DAYS = 7
LISBON_TZ = ZoneInfo("Europe/Lisbon")
SAMPLE_USER = 0

HOWTO_PT = (
    ":one: `!bingo` inscreve-te e gera o teu cartão.\n"
    ":two: Apanha os Pokémon do evento.\n"
    ":three: Envia `!bingo` (ou `!bingo submeter`) com as tuas capturas em anexo "
    "(página de cada Pokémon com *Avaliar* aberto para mostrar a data, e a captura da tua lista de Pokémon todos juntos).\n"
    ":four: Completa todos os quadrados para vencer; `!bingo resultados` mostra a classificação."
)


class ServiceError(Exception):
    """User-facing bingo error in European Portuguese."""


class NotJoinedError(ServiceError):
    """Raised when a member has not joined the active event."""


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _format_event_dates_pt(dates: list[str]) -> str:
    if not dates:
        return ""
    months = (
        "jan",
        "fev",
        "mar",
        "abr",
        "mai",
        "jun",
        "jul",
        "ago",
        "set",
        "out",
        "nov",
        "dez",
    )
    parsed = sorted(dt.date.fromisoformat(d) for d in dates)
    first, last = parsed[0], parsed[-1]
    if first == last:
        return f"{first.day:02d} {months[first.month - 1]} {first.year}"
    if first.month == last.month and first.year == last.year:
        return f"{first.day:02d}–{last.day:02d} {months[first.month - 1]} {first.year}"
    return (
        f"{first.day:02d} {months[first.month - 1]} – "
        f"{last.day:02d} {months[last.month - 1]} {last.year}"
    )


def _purge_date(ends_on: dt.date | None, today: dt.date) -> dt.date:
    return (ends_on or today) + dt.timedelta(days=RETENTION_DAYS)


class BingoService:
    """Wires stats, scraping, UICONS, card rendering, Mistral vision, judging and MariaDB."""

    LINEUP_LEVELS = (15, 20, 25, 35)
    LINEUP_ROWS = 6

    def __init__(
        self,
        poliswag=None,
        *,
        store: BingoStore | None = None,
        stats: BingoStatsProvider | None = None,
        scraper: PogoNewsScraper | None = None,
        icons: UiconsProvider | None = None,
        renderer: BingoCardRenderer | None = None,
        vision: BingoVisionClient | None = None,
        rules: dict | None = None,
        default_uicons_url: str | None = None,
        default_type_uicons_url: str | None = None,
        seed_salt: str | None = None,
        today=None,
    ) -> None:
        self.poliswag = poliswag
        data_dir = Path("data") / "bingo"
        http = BingoHttpClient(data_dir / "http_cache")
        self.store = store or BingoStore(poliswag.db)
        self.stats = stats or BingoStatsProvider(
            Config.BINGO_MASTERFILE_URL, data_dir / "stats_cache.json"
        )
        self.scraper = scraper or PogoNewsScraper(http)
        self.icons = icons or UiconsProvider(http)
        self.renderer = renderer or BingoCardRenderer()
        self.vision = vision or BingoVisionClient(
            Config.BINGO_VISION_API_URL,
            Config.BINGO_VISION_API_KEY,
            Config.BINGO_VISION_MODEL,
        )
        self.rules = rules or DEFAULT_RULES
        self.default_uicons_url = default_uicons_url or Config.BINGO_UICONS_URL
        self.default_type_uicons_url = (
            default_type_uicons_url
            if default_type_uicons_url is not None
            else (Config.BINGO_TYPE_UICONS_URL or None)
        )
        self.seed_salt = seed_salt or Config.BINGO_SEED_SALT
        self._today = today or (lambda: dt.datetime.now(LISBON_TZ).date())

    @staticmethod
    def load_screenshot(data: bytes) -> Image.Image:
        try:
            img = Image.open(io.BytesIO(data))
            img.load()
            return img.convert("RGB")
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            raise ServiceError(
                "Não consegui abrir essa imagem. Envia um PNG ou JPG válido."
            ) from exc

    def _generator(self) -> CardGenerator:
        return CardGenerator(self.stats.get(), self.rules)

    def _resolver(self) -> NameResolver:
        return NameResolver(self.stats.get())

    async def uicons_for(self, guild_id: int) -> str:
        url = await self.store.get_uicons_url(guild_id) or self.default_uicons_url
        if not url:
            raise ServiceError(
                "Não há nenhum repositório UICONS configurado. "
                "Um moderador pode definir um com `!bingoadmin uicons`."
            )
        return url

    async def type_uicons_for(self, guild_id: int) -> str | None:
        return (
            await self.store.get_type_uicons_url(guild_id)
            or self.default_type_uicons_url
        )

    async def theme_for(self, guild_id: int) -> Theme | None:
        manual = await self.store.get_manual_theme(guild_id)
        if manual is not None:
            return manual
        return await self.store.get_scraped_theme()

    # ---- theme selection & scraping ----

    @staticmethod
    def _event_span(event: ScrapedEvent) -> tuple[dt.date, dt.date] | None:
        if event.dates:
            return min(event.dates), max(event.dates)
        if event.year and event.month:
            last_day = calendar.monthrange(event.year, event.month)[1]
            return dt.date(event.year, event.month, 1), dt.date(
                event.year, event.month, last_day
            )
        return None

    def _pick_event(self, events: list[ScrapedEvent]) -> ScrapedEvent | None:
        if not events:
            return None
        today = self._today()
        spans = [(e, self._event_span(e)) for e in events]
        upcoming = [(e, sp) for e, sp in spans if sp and sp[1] >= today]
        if upcoming:
            return min(upcoming, key=lambda item: item[1])[0]
        past = [(e, sp) for e, sp in spans if sp]
        if past:
            return max(past, key=lambda item: item[1][1])[0]
        return events[0]

    def _unique_pokemon(self, scraped, resolver: NameResolver) -> list[PokemonRef]:
        refs: dict[object, PokemonRef] = {}
        for item in scraped:
            ref = resolver.resolve(item.name, item.bonus)
            ref_key = ref.key or f"?{ref.name.lower()}"
            if ref_key in refs:
                refs[ref_key].bonus = refs[ref_key].bonus and ref.bonus
                continue
            refs[ref_key] = ref
        return list(refs.values())

    def _resolve_attacks(
        self,
        scraped: list[ScrapedAttack],
        featured: list[PokemonRef],
        resolver: NameResolver,
    ) -> list[FeaturedAttack]:
        stats = self.stats.get()
        out: list[FeaturedAttack] = []
        for item in scraped:
            evolved = resolver.resolve(item.to_name)
            if not evolved.resolved or evolved.key is None:
                continue
            owners = [
                f
                for f in featured
                if f.resolved
                and f.key is not None
                and f.key != evolved.key
                and stats.evolves_into(f.key, evolved.key)
            ]
            if not owners and item.parent_name:
                parent = resolver.resolve(item.parent_name)
                owners = [f for f in featured if f.key == parent.key] or (
                    [parent] if parent.resolved else []
                )
            if not owners:
                via = resolver.resolve(item.from_name)
                owners = [
                    f
                    for f in featured
                    if f.resolved
                    and f.key is not None
                    and via.resolved
                    and via.key is not None
                    and (f.key == via.key or stats.evolves_into(f.key, via.key))
                ]
            if not owners:
                continue
            info = stats.move_named(
                item.move,
                fast=(item.category == "fast"),
                known_by=stats.species[evolved.key],
            )
            availability = (
                stats.species[evolved.key].knows_move(info.id) if info else None
            )
            attack = FeaturedAttack(
                pokemon=owners[0],
                evolution=evolved,
                move=item.move,
                category=item.category,
                move_id=info.id if info else None,
                move_type_id=info.type_id if info else None,
                availability=availability,
                via=item.from_name,
            )
            if not any(
                x.pokemon.key == attack.pokemon.key
                and x.evolution.key == attack.evolution.key
                and x.move == attack.move
                for x in out
            ):
                out.append(attack)
        return out

    def _theme_from_event(self, event: ScrapedEvent) -> Theme:
        resolver = self._resolver()
        pokemon = self._unique_pokemon(event.pokemon, resolver)
        days: list[str] = []
        day_of = {p.name.lower(): p.day for p in event.pokemon}
        for ref in pokemon:
            weekday = day_of.get(ref.name.lower())
            if weekday:
                if weekday not in days:
                    days.append(weekday)
                ref.day = f"Dia {days.index(weekday) + 1}"
        if event.kind == "year_end":
            key = f"year-end-{event.year or self._today().year}"
        else:
            first = next(
                (p for p in pokemon if not p.bonus), pokemon[0] if pokemon else None
            )
            stamp = (
                f"{event.year}-{event.month:02d}"
                if event.year and event.month
                else self._today().strftime("%Y-%m")
            )
            key = f"{stamp}-{_slug(first.name if first else 'event')}"
        return Theme(
            kind=event.kind,
            event_type=event.variant,
            title=event.title or key,
            event_key=key,
            pokemon=pokemon,
            source_url=event.url,
            updated_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            hero_url=event.hero_url,
            event_dates=[d.isoformat() for d in event.dates],
            attacks=self._resolve_attacks(event.attacks, pokemon, resolver),
        )

    async def refresh_theme(self) -> RefreshResult:
        events = await asyncio.to_thread(self.scraper.fetch)
        event = self._pick_event(events)
        if event is None:
            current = await self.store.get_scraped_theme()
            return RefreshResult(
                False,
                current,
                "Não encontrei nenhum Community Day nas páginas de notícias.",
            )
        theme = self._theme_from_event(event)
        previous = await self.store.get_scraped_theme()
        changed = (
            previous is None
            or previous.event_key != theme.event_key
            or [p.name for p in previous.pokemon] != [p.name for p in theme.pokemon]
        )
        await self.store.set_scraped_theme(theme)
        if previous and previous.event_key != theme.event_key:
            await self._archive_event_everywhere(previous)
        unresolved = [p.name for p in theme.pokemon if not p.resolved]
        msg = f"Tema atualizado: **{theme.title}** ({len(theme.pokemon)} Pokémon)."
        if unresolved:
            msg += f" Sem estatísticas para: {', '.join(unresolved)}."
        return RefreshResult(changed, theme, msg)

    async def _archive_event_everywhere(self, previous: Theme) -> None:
        guilds = await self.store.active_event_guilds(previous.event_key)
        month_key = (previous.ends_on or self._today()).strftime("%Y-%m")
        for gid in guilds:
            await self.store.archive_event(
                gid, previous.event_key, previous.title, month_key
            )

    async def set_manual_theme(
        self,
        guild_id: int,
        names: list[str],
        title: str | None = None,
        kind: str = "monthly",
        evolution: str | None = None,
        move: str | None = None,
        move_type: str | None = None,
        hero_url: str | None = None,
        event_dates: list[str] | None = None,
    ) -> Theme:
        resolver = self._resolver()
        refs = [resolver.resolve(n) for n in names if n.strip()]
        if not refs:
            raise ServiceError("Indica pelo menos um nome de Pokémon.")
        missing = [r.name for r in refs if not r.resolved]
        if missing:
            raise ServiceError(
                f"Não encontrei estatísticas para: {', '.join(missing)}. "
                "Confirma a ortografia ou corre `!bingoadmin atualizar-stats`."
            )
        attacks: list[FeaturedAttack] = []
        if move and not evolution:
            raise ServiceError(
                "Para mostrar um ataque em destaque, indica também a evolução (`evolucao`)."
            )
        if evolution:
            evo = resolver.resolve(evolution)
            if not evo.resolved or evo.key is None:
                raise ServiceError(f"Não reconheci a evolução '{evolution}'.")
            if move:
                stats = self.stats.get()
                info = stats.move_named(move, known_by=stats.species[evo.key])
                t_id = info.type_id if info else type_icon_id(move_type)
                if t_id is None:
                    raise ServiceError(
                        f"Não conheço o ataque '{move}'. Indica o tipo em `tipo_ataque`."
                    )
                avail = stats.species[evo.key].knows_move(info.id) if info else None
                attacks.append(
                    FeaturedAttack(
                        refs[0],
                        evo,
                        info.name if info else move,
                        "fast" if info and info.fast else "charged",
                        info.id if info else None,
                        t_id,
                        avail,
                        None,
                    )
                )
        if move_type and type_icon_id(move_type) is None:
            raise ServiceError(f"'{move_type}' não é um tipo Pokémon válido.")
        if hero_url and not hero_url.startswith("https://"):
            raise ServiceError("O URL da imagem de capa tem de começar por https://")
        parsed_dates: list[str] = []
        for raw_d in event_dates or []:
            raw_d = raw_d.strip()
            if not raw_d:
                continue
            try:
                parsed_dates.append(dt.date.fromisoformat(raw_d).isoformat())
            except ValueError as exc:
                raise ServiceError(
                    f"Data inválida '{raw_d}'. Usa o formato AAAA-MM-DD (ex.: 2027-01-16)."
                ) from exc

        stamp = self._today().strftime("%Y-%m")
        default_title = (
            f"Dia da Comunidade: {refs[0].name}"
            if kind == "monthly"
            else f"Dia da Comunidade de Dezembro {self._today().year}"
        )
        theme = Theme(
            kind=kind,
            title=title or default_title,
            event_key=f"manual-{stamp}-{_slug(refs[0].name)}",
            pokemon=refs,
            updated_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            manual=True,
            hero_url=hero_url,
            event_dates=parsed_dates,
            attacks=attacks,
        )
        await self.store.set_manual_theme(guild_id, theme)
        return theme

    async def clear_manual_theme(self, guild_id: int) -> None:
        await self.store.set_manual_theme(guild_id, None)

    # ---- settings ----

    async def set_uicons(self, guild_id: int, url: str) -> UiconsResult:
        try:
            base = normalise_uicons_base(url)
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc
        report = await asyncio.to_thread(self.icons.inspect, base)
        if not report.usable:
            raise ServiceError(
                f"Não encontrei index.json nem pokemon/25.png em {base}. "
                "Confirma que o link aponta para a raiz UICONS ou para o index.json."
            )
        await self.store.set_uicons_url(guild_id, base)
        return UiconsResult(base, report.summary())

    async def set_type_uicons(self, guild_id: int, url: str | None) -> UiconsResult:
        if not url or not url.strip():
            await self.store.set_type_uicons_url(guild_id, "")
            return UiconsResult(
                "os ícones incluídos no bot",
                "Os ícones de tipo voltaram ao conjunto incluído no bot.",
            )
        try:
            base = normalise_uicons_base(url)
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc
        report = await asyncio.to_thread(self.icons.inspect, base)
        if report.index_found and report.type_icons < 18:
            raise ServiceError(
                f"{base} tem apenas {report.type_icons}/18 ícones de tipo (`type/<n>.png`)."
            )
        if not report.usable:
            raise ServiceError(f"Não encontrei index.json em {base}.")
        await self.store.set_type_uicons_url(guild_id, base)
        return UiconsResult(base, report.summary())

    async def refresh_stats(self) -> bool:
        return await asyncio.to_thread(self.stats.refresh)

    # ---- staff management ----

    async def is_staff(
        self, guild_id: int, user_id: int, role_ids: list[int], is_admin: bool
    ) -> bool:
        if is_admin:
            return True
        if self.poliswag is not None:
            admin_ids = getattr(self.poliswag, "ADMIN_USERS_IDS", None) or []
            if user_id == Config.MY_ID or str(user_id) in admin_ids:
                return True
        staff_roles, staff_users = await self.store.get_staff(guild_id)
        return user_id in staff_users or any(r in staff_roles for r in role_ids)

    async def staff_add(self, guild_id: int, kind: str, target_id: int) -> bool:
        roles, users = await self.store.get_staff(guild_id)
        target = roles if kind == "roles" else users
        if target_id in target:
            return False
        target.append(target_id)
        await self.store.set_staff(guild_id, roles, users)
        return True

    async def staff_remove(self, guild_id: int, kind: str, target_id: int) -> bool:
        roles, users = await self.store.get_staff(guild_id)
        target = roles if kind == "roles" else users
        if target_id not in target:
            return False
        target.remove(target_id)
        await self.store.set_staff(guild_id, roles, users)
        return True

    async def staff_list(self, guild_id: int) -> tuple[list[int], list[int]]:
        return await self.store.get_staff(guild_id)

    async def staff_mentions(self, guild_id: int) -> str:
        roles, users = await self.store.get_staff(guild_id)
        parts = [f"<@&{r}>" for r in sorted(roles)] + [f"<@{u}>" for u in sorted(users)]
        return " ".join(parts)

    # ---- joining & cards ----

    async def join(self, guild_id: int, user_id: int) -> JoinResult:
        theme = await self.theme_for(guild_id)
        if theme is None:
            raise ServiceError(
                "Ainda não há nenhum tema de Bingo ativo. "
                "Um moderador pode definir um com `!bingoadmin tema definir`."
            )
        today = self._today()
        ends = theme.ends_on
        meta = {
            "title": theme.title,
            "kind": theme.kind,
            "ends_on": ends.isoformat() if ends else None,
            "month": (ends or today).strftime("%Y-%m"),
            "purge_after": _purge_date(ends, today).isoformat(),
        }
        newly = await self.store.join_entry(guild_id, theme.event_key, user_id, meta)
        return JoinResult(theme, newly)

    async def reroll(self, guild_id: int, user_id: int) -> None:
        theme = await self.theme_for(guild_id)
        if theme is None:
            raise ServiceError("Ainda não há nenhum tema de Bingo ativo.")
        entry = await self.store.get_entry(guild_id, theme.event_key, user_id)
        if entry is None:
            raise NotJoinedError("Esse membro ainda não entrou neste evento.")
        await self.store.increment_reroll(guild_id, theme.event_key, user_id)

    def _card_for(
        self,
        guild_id: int,
        user_id: int,
        theme: Theme,
        reroll: int,
        generator: CardGenerator,
    ) -> Card:
        try:
            return generator.generate(theme, guild_id, user_id, self.seed_salt, reroll)
        except CardError as exc:
            raise ServiceError(str(exc)) from exc

    def _icon(self, base: str, ref: PokemonRef | None, shiny: bool = False):
        return self.icons.get(base, ref, shiny) if ref else None

    def _attack_assets(
        self, base: str, type_base: str | None, theme: Theme, keys: list[str]
    ) -> list[AttackAsset]:
        out: list[AttackAsset] = []
        for attack in theme.attacks:
            if attack.pokemon.key in keys:
                out.append(
                    AttackAsset(
                        self._icon(base, attack.evolution),
                        attack.move,
                        (
                            self.icons.type_icon(type_base, attack.move_type_id)
                            if attack.move_type_id
                            else None
                        ),
                        owner=keys.index(attack.pokemon.key),
                        category=attack.category,
                    )
                )
        return out

    def _extended_assets(
        self,
        base: str,
        type_base: str | None,
        theme: Theme,
        card: Card,
        generator: CardGenerator,
        assets: RenderAssets,
    ) -> None:
        species = self.stats.get().species
        cfg = self.rules.get("extended") or {}
        markers = tuple(
            str(m).lower() for m in (cfg.get("regional_markers") or DEFAULT_REGIONAL)
        )
        columns = max(
            1,
            min(int(cfg.get("max_columns", DEFAULT_MAX_COLUMNS)), DEFAULT_MAX_COLUMNS),
        )
        plan = plan_extended(
            self.stats.get(),
            card.keys,
            str(cfg.get("differentiation", "auto")).lower(),
            columns,
            markers,
        )
        refs = {p.key: p for p in theme.pokemon if p.key}
        resolver = self._resolver()
        if plan.layout == "lineup":
            for profile in plan.profiles[: self.LINEUP_ROWS]:
                form = species[profile.key]
                name = form.species.replace("_", " ").title()
                label = (
                    name
                    if not form.form_name or form.form_name.lower() == "normal"
                    else f"{name} ({form.form_name})"
                )
                table = generator.cp_table(profile.key)
                ref = refs.get(profile.key) or resolver.resolve_key(profile.key)
                assets.lineup.append(
                    LineupRow(
                        self._icon(base, ref),
                        label,
                        {lvl: table[lvl] for lvl in self.LINEUP_LEVELS},
                    )
                )
            assets.lineup_more = max(0, len(plan.profiles) - self.LINEUP_ROWS)
            return

        assets.cp_tables = [generator.cp_table(p.key) for p in plan.profiles]
        assets.marker = plan.marker
        if plan.marker == "type":
            assets.type_icons = [
                [
                    icon
                    for icon in (self.icons.type_icon(type_base, t) for t in types)
                    if icon is not None
                ]
                for types in plan.types
            ]
        elif plan.marker == "pokemon":
            assets.type_icons = [
                (
                    [icon]
                    if (
                        icon := self._icon(
                            base, refs.get(p.key) or resolver.resolve_key(p.key)
                        )
                    )
                    is not None
                    else []
                )
                for p in plan.profiles
            ]
        elif plan.marker == "gender":
            assets.column_genders = list(plan.genders)

    def _year_end_header(self, base: str, theme: Theme, assets: RenderAssets) -> None:
        pool = [p for p in theme.pokemon if p.resolved]
        days = sorted({p.day for p in pool if p.day})
        if len(days) >= 2:
            groups = [
                [p for p in pool if p.day == days[0]],
                [p for p in pool if p.day and p.day != days[0]],
            ]
            assets.day_labels = (days[0], days[1])
        else:
            half = (len(pool) + 1) // 2
            groups = [pool[:half], pool[half:]]
        for group, side in zip(groups, ("left", "right")):
            sprites = []
            for pokemon in group[:MAX_HEADER_SPRITES]:
                icon = self._icon(base, pokemon)
                if icon is not None:
                    sprites.append(icon)
            setattr(assets, side, sprites)

    def _build_render_assets(
        self,
        base: str,
        type_base: str | None,
        theme: Theme,
        card: Card,
        generator: CardGenerator,
        extended: bool,
    ) -> RenderAssets:
        refs = {p.key: p for p in theme.pokemon if p.key}
        kicker = (
            "Especial de Dezembro"
            if theme.kind == "year_end"
            else (
                "Dia da Comunidade Clássico"
                if theme.event_type == "classic"
                else "Dia da Comunidade"
            )
        )
        assets = RenderAssets(
            title=theme.title,
            date_label=_format_event_dates_pt(theme.event_dates),
            event_kicker=kicker,
        )
        if card.layout == "year_end":
            cache: dict[str, Image.Image | None] = {}
            for idx, cell in enumerate(card.cells):
                if cell.key and cell.key not in cache:
                    cache[cell.key] = self._icon(base, refs.get(cell.key))
                if cell.key and cache.get(cell.key) is not None:
                    assets.cell_sprites[idx] = cache[cell.key]
            self._year_end_header(base, theme, assets)
            if theme.hero_url:
                assets.hero = self.icons.fetch_image(theme.hero_url)
            return assets

        featured = [refs[k] for k in card.keys if k in refs]
        normals = [self._icon(base, ref) for ref in featured]
        if len(featured) == 1:
            shiny = self._icon(base, featured[0], shiny=True) or normals[0]
            if normals[0] is not None:
                assets.left, assets.right, assets.centre = (
                    [normals[0]],
                    [shiny],
                    [normals[0]],
                )
            if normals[0] is not None and shiny is not None:
                normal_col = dominant_colour(normals[0])
                if shiny.info.get("uicons_exact", True):
                    assets.colours = [dominant_colour(shiny), normal_col]
                else:
                    assets.colours = [normal_col, shade(normal_col, 0.6)]
            if theme.hero_url:
                assets.hero = self.icons.fetch_image(theme.hero_url)
        else:
            sprites = [n for n in normals if n is not None]
            half = (len(sprites) + 1) // 2
            assets.left, assets.right, assets.centre = (
                sprites[:half],
                sprites[half:],
                sprites,
            )
            assets.colours = [
                dominant_colour(n) if n is not None else c
                for n, c in zip(normals, DEFAULT_COLOURS)
            ]
        assets.attacks = self._attack_assets(base, type_base, theme, card.keys)
        if extended:
            self._extended_assets(base, type_base, theme, card, generator, assets)
        return assets

    async def render_card(
        self, guild_id: int, user_id: int, extended: bool = False
    ) -> RenderedCard:
        theme = await self.theme_for(guild_id)
        if theme is None:
            raise ServiceError(
                "Ainda não há nenhum tema de Bingo ativo. "
                "Um moderador pode definir um com `!bingoadmin tema definir`."
            )
        entry = await self.store.get_entry(guild_id, theme.event_key, user_id)
        if entry is None:
            raise NotJoinedError(
                f"Ainda não entraste neste evento ({theme.title}). Usa `!bingo`."
            )
        base = await self.uicons_for(guild_id)
        type_base = await self.type_uicons_for(guild_id)

        def _render():
            gen = self._generator()
            card = self._card_for(guild_id, user_id, theme, entry["reroll_count"], gen)
            assets = self._build_render_assets(
                base, type_base, theme, card, gen, extended
            )
            notice = None
            if extended and assets.lineup:
                total_profiles = len(assets.lineup) + assets.lineup_more
                notice = (
                    f"Este evento tem {total_profiles} perfis de atributos diferentes — "
                    "em vez de tabela, a secção estendida mostra o resumo de cada forma."
                )
            png = self.renderer.generate(card, assets, extended=extended)
            return RenderedCard(png, card, theme, notice)

        return await asyncio.to_thread(_render)

    async def render_sample(self, guild_id: int, theme: Theme | None = None) -> bytes:
        active = theme or await self.theme_for(guild_id)
        if active is None:
            raise ServiceError("Ainda não há nenhum tema de Bingo ativo.")
        base = await self.uicons_for(guild_id)
        type_base = await self.type_uicons_for(guild_id)

        def _render():
            gen = self._generator()
            card = self._card_for(guild_id, SAMPLE_USER, active, 0, gen)
            assets = self._build_render_assets(
                base, type_base, active, card, gen, False
            )
            return self.renderer.generate(card, assets, extended=False)

        return await asyncio.to_thread(_render)

    # ---- progress, info, verification & reviews ----

    async def _player_context(self, guild_id: int, user_id: int):
        theme = await self.theme_for(guild_id)
        if theme is None:
            raise ServiceError("Ainda não há nenhum tema de Bingo ativo.")
        entry = await self.store.get_entry(guild_id, theme.event_key, user_id)
        if entry is None:
            raise NotJoinedError(
                f"Ainda não entraste neste evento ({theme.title}). Usa `!bingo`."
            )
        gen = self._generator()
        card = self._card_for(guild_id, user_id, theme, entry["reroll_count"], gen)
        specs = squares_from_card(card, self.stats.get())
        return theme, entry, card, specs

    async def progress(self, guild_id: int, user_id: int) -> Progress:
        theme, entry, _, specs = await self._player_context(guild_id, user_id)
        saved = entry["squares"]
        rows = [
            ProgressRow(
                spec.index,
                spec.label,
                saved.get(spec.index, {}).get("status", "open"),
                saved.get(spec.index, {}).get("reason", ""),
            )
            for spec in specs
        ]
        return Progress(theme, rows, entry["complete_at_ms"])

    async def status_text(self, guild_id: int, user_id: int) -> str:
        prog = await self.progress(guild_id, user_id)
        return format_progress(prog) + "\n\n" + next_steps(prog)

    async def info(self, guild_id: int, user_id: int) -> str:
        theme = await self.theme_for(guild_id)
        if theme is None:
            raise ServiceError("Ainda não há nenhum tema de Bingo ativo.")
        names = ", ".join(p.name for p in theme.pokemon)
        lines = [f"**{theme.title}**" + (f": {names}" if names else "")]
        if theme.event_dates and theme.ends_on:
            days = ", ".join(
                dt.date.fromisoformat(d).strftime("%d/%m/%Y") for d in theme.event_dates
            )
            label = "Dias do evento" if len(theme.event_dates) > 1 else "Dia do evento"
            lines.append(
                f"{label}: {days}. Submissões abertas até ao fim de "
                f"{theme.ends_on.strftime('%d/%m/%Y')} (hora de Lisboa)."
            )
        lines.append(HOWTO_PT)
        try:
            status = await self.status_text(guild_id, user_id)
            lines.append("**O teu progresso:**\n" + status)
        except NotJoinedError:
            lines.append(
                "**O teu progresso:** ainda não entraste. Usa `!bingo` para receber o teu cartão."
            )
        return "\n\n".join(lines)

    def _late_reason(self, theme: Theme, submitted_ms: int) -> str | None:
        ends = theme.ends_on
        if not ends:
            return None
        when = dt.datetime.fromtimestamp(submitted_ms / 1000, LISBON_TZ)
        if when.date() <= ends:
            return None
        return (
            f"Submetido após o encerramento do evento "
            f"(último dia: {ends.strftime('%d/%m/%Y')}; enviado a {when:%d/%m/%Y %H:%M})."
        )

    def _review_image_path(self, review_id: str) -> Path:
        clean = "".join(ch for ch in str(review_id) if ch.isalnum())
        return Path("data/bingo/reviews") / f"{clean}.png"

    def save_review_image(self, review_id: str, data: bytes) -> None:
        if not review_id or not data:
            return
        try:
            path = self._review_image_path(review_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except OSError as exc:
            LOGGER.warning("Could not save review image %s: %s", review_id, exc)

    def read_review_image(self, review_id: str) -> bytes | None:
        path = self._review_image_path(review_id)
        if not path.is_file():
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None

    def delete_review_image(self, review_id: str) -> None:
        try:
            self._review_image_path(review_id).unlink(missing_ok=True)
        except OSError:
            pass

    async def _sync_badge(
        self,
        guild_id: int,
        theme: Theme,
        user_id: int,
        completed: Completion | None = None,
    ) -> None:
        if not hasattr(self.store, "upsert_badge"):
            return
        entry = await self.store.get_entry(guild_id, theme.event_key, user_id)
        if entry is None:
            return
        squares = entry.get("squares") or {}
        verified = [s for s in squares.values() if s.get("status") == VERIFIED]
        vcount = len(verified)
        if vcount <= 0 and completed is None:
            return
        times = [
            int(s["evidence_at"]) for s in verified if s.get("evidence_at") is not None
        ]
        first_ms = min(times) if times else None
        lead = theme.pokemon[0] if theme.pokemon else None
        month_key = (
            theme.event_dates[0][:7] if theme.event_dates else theme.event_key[:7]
        )
        tier = "participant"
        rank_pos = None
        completed_at = entry.get("complete_at_ms")
        if completed is not None:
            rank_pos = completed.rank
            completed_at = completed.complete_at
            tier = "podium" if completed.rank <= 3 else "finisher"
        elif completed_at is not None:
            tier = "finisher"
        await self.store.upsert_badge(
            guild_id,
            theme.event_key,
            user_id,
            title=theme.title,
            month_key=month_key,
            featured_dex=lead.dex if lead else None,
            featured_form=lead.form_id if lead else 0,
            tier=tier,
            rank_pos=rank_pos,
            verified_squares=vcount,
            first_verified_at_ms=first_ms,
            completed_at_ms=completed_at,
        )

    async def create_meetup_checkin(
        self,
        guild_id: int,
        actor_id: int,
        role_ids: list[int],
        is_admin: bool,
        *,
        title: str | None = None,
        hours: int = 6,
    ) -> dict:
        if not await self.is_staff(guild_id, actor_id, role_ids, is_admin):
            raise ServiceError("Apenas a moderação pode criar códigos de presença.")
        theme = await self.theme_for(guild_id)
        hours = max(1, min(72, int(hours or 6)))
        now = dt.datetime.now(dt.timezone.utc)
        expires = now + dt.timedelta(hours=hours)
        prefix = theme.pokemon[0].key[:8] if theme and theme.pokemon else "LEIRIA"
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        suffix = "".join(secrets.choice(alphabet) for _ in range(4))
        code = f"{prefix}-{suffix}"
        event_key = theme.event_key if theme else f"meetup-{now.strftime('%Y-%m-%d')}"
        event_title = (title or "").strip() or (
            theme.title
            if theme
            else f"Encontro PoGoLeiria ({now.strftime('%d/%m/%Y')})"
        )
        month_key = (
            theme.event_dates[0][:7]
            if theme and theme.event_dates
            else now.strftime("%Y-%m")
        )
        lead = theme.pokemon[0] if theme and theme.pokemon else None
        return await self.store.create_checkin_code(
            code=code,
            guild_id=guild_id,
            event_key=event_key,
            title=event_title,
            month_key=month_key,
            featured_dex=lead.dex if lead else None,
            featured_form=lead.form_id if lead else 0,
            created_by=actor_id,
            expires_at=expires,
        )

    async def redeem_meetup_checkin(
        self, guild_id: int, user_id: int, raw_code: str
    ) -> dict:
        clean = (raw_code or "").strip().upper()
        if not clean:
            raise ServiceError("Indica o código de presença do encontro.")
        row = await self.store.get_checkin_code(guild_id, clean)
        if row is None or not row["active"]:
            raise ServiceError("Código de presença inválido.")
        exp = row["expires_at"]
        if isinstance(exp, dt.datetime):
            exp_utc = (
                exp.replace(tzinfo=dt.timezone.utc)
                if exp.tzinfo is None
                else exp.astimezone(dt.timezone.utc)
            )
            if exp_utc < dt.datetime.now(dt.timezone.utc):
                raise ServiceError("Esse código de presença já expirou.")
        await self.store.upsert_badge(
            guild_id,
            row["event_key"],
            user_id,
            title=row["title"],
            month_key=row["month_key"],
            featured_dex=row["featured_dex"],
            featured_form=row["featured_form"],
            tier="meetup",
            attended_meetup=True,
        )
        return {
            "event_key": row["event_key"],
            "title": row["title"],
            "month_key": row["month_key"],
            "featured_dex": row["featured_dex"],
        }

    async def _check_completion(
        self, guild_id: int, theme: Theme, user_id: int, total: int
    ) -> Completion | None:
        at = await self.store.finish_if_done(guild_id, theme.event_key, user_id, total)
        if at is None:
            await self._sync_badge(guild_id, theme, user_id, None)
            return None
        placements = await self.store.rankings(guild_id, theme.event_key)
        mine = next(p for p in placements if p.user_id == user_id)
        draw = sum(1 for p in placements if p.rank == mine.rank) > 1
        comp = Completion(user_id, mine.rank, medal_for_rank(mine.rank), at, draw)
        await self._sync_badge(guild_id, theme, user_id, comp)
        return comp

    async def _open_review(
        self,
        guild_id: int,
        theme: Theme,
        user_id: int,
        stage: str,
        spec: SquareSpec,
        reason: str,
        submitted_ms: int,
    ) -> ReviewRequest:
        review_id = secrets.token_hex(4)
        await self.store.create_review(
            review_id,
            guild_id,
            theme.event_key,
            user_id,
            stage,
            spec.index,
            reason,
            submitted_ms,
        )
        return ReviewRequest(review_id, user_id, stage, spec.label, reason)

    async def submit_screenshot(
        self, guild_id: int, user_id: int, image: Image.Image, submitted_ms: int
    ) -> Outcome:
        theme, entry, _, specs = await self._player_context(guild_id, user_id)
        try:
            parsed = await self.vision.analyze(image)
        except VisionError as exc:
            raise ServiceError(str(exc)) from exc

        if parsed.kind == "pokemon" and parsed.appraisal is not None:
            return await self._handle_pokemon(
                guild_id, user_id, theme, entry, specs, parsed.appraisal, submitted_ms
            )
        if parsed.kind == "group" and parsed.group is not None:
            return await self._handle_group(
                guild_id, user_id, theme, entry, specs, parsed.group, submitted_ms
            )
        return Outcome(
            "unclear",
            "\u2753 Não consegui reconhecer essa captura como página de Pokémon nem como lista de Pokémon. "
            "Envia uma captura mais nítida ou pede revisão à moderação.",
        )

    async def _handle_pokemon(
        self, guild_id, user_id, theme, entry, specs, appraisal, submitted_ms
    ) -> Outcome:
        saved = dict(entry["squares"])
        open_specs = [s for s in specs if s.index not in saved]
        known_order = next(
            (e.get("date_order") for e in saved.values() if e.get("date_order")), None
        )
        event_days = [dt.date.fromisoformat(d) for d in theme.event_dates] or None
        verdict = judge_pokemon(appraisal, open_specs, event_days, known_order)
        late = self._late_reason(theme, submitted_ms)
        if late and verdict.outcome == PENDING_GROUP:
            verdict.outcome, verdict.reason = REVIEW, late
        spec = next((s for s in specs if s.index == verdict.square), None)
        if verdict.outcome == "reject":
            return Outcome("rejected", f"\u274c {verdict.reason}")
        if verdict.outcome == REVIEW and spec is None:
            return Outcome(
                "unclear",
                f"\u2753 {verdict.reason} Envia uma captura mais nítida da página do Pokémon.",
            )
        if verdict.outcome == REVIEW and spec is not None:
            review = await self._open_review(
                guild_id, theme, user_id, "pokemon", spec, verdict.reason, submitted_ms
            )
            saved[spec.index] = {
                "status": REVIEW,
                "stage": "pokemon",
                "cps": verdict.cps,
                "submitted_at": submitted_ms,
                "reason": verdict.reason,
                "review_id": review.review_id,
                "date_ok": verdict.date_ok,
                "date_order": verdict.date_order,
            }
            await self.store.save_squares(guild_id, theme.event_key, user_id, saved)
            return Outcome(
                "review",
                f"\U0001f50e Tenho dúvidas nesta captura ({verdict.reason}). Enviei para a moderação rever.",
                review=review,
            )
        assert spec is not None
        saved[spec.index] = {
            "status": PENDING_GROUP,
            "cps": verdict.cps,
            "submitted_at": submitted_ms,
            "date_ok": verdict.date_ok,
            "date_order": verdict.date_order,
        }
        await self.store.save_squares(guild_id, theme.event_key, user_id, saved)
        return Outcome(
            "pending",
            f"\u2705 Quadrado **#{spec.index + 1}** ({spec.label}) registado. "
            "Envia agora a captura da lista de Pokémon para confirmar.",
        )

    async def _handle_group(
        self, guild_id, user_id, theme, entry, specs, group, submitted_ms
    ) -> Outcome:
        if not group.cells:
            return Outcome(
                "unclear",
                "\u2753 Não consegui ler nenhum Pokémon nessa lista. "
                "Envia a captura da lista onde os CPs estejam legíveis.",
            )
        by_index = {s.index: s for s in specs}
        saved = dict(entry["squares"])
        pending = [
            PendingSquare(
                idx,
                item.get("cps", []),
                by_index[idx].low,
                by_index[idx].high,
                bool(item.get("date_ok")),
            )
            for idx, item in sorted(saved.items())
            if item.get("status") == PENDING_GROUP and idx in by_index
        ]
        result = judge_group(group, pending) if pending else None
        verified_ids = list(result.verified) if result else []
        review_pairs = list(result.review) if result else []
        used = set(result.used) if result else set()

        today = dt.datetime.fromtimestamp(submitted_ms / 1000, LISBON_TZ).date()
        event_days = [dt.date.fromisoformat(d) for d in theme.event_dates] or None
        open_specs = [s for s in specs if s.index not in saved]
        alone = group_only_matches(
            group, open_specs, used, bool(event_days) and today in event_days
        )

        late = self._late_reason(theme, submitted_ms)
        if late:
            review_pairs.extend((idx, late) for idx in verified_ids)
            verified_ids = []

        for idx in verified_ids:
            saved[idx] = {**saved[idx], "status": VERIFIED, "evidence_at": submitted_ms}

        verified_alone: list[int] = []
        for idx, cell in alone:
            if late:
                review_pairs.append((idx, late))
                saved[idx] = {
                    "status": PENDING_GROUP,
                    "cps": [cell.cp],
                    "submitted_at": submitted_ms,
                }
                continue
            saved[idx] = {
                "status": VERIFIED,
                "cps": [cell.cp],
                "submitted_at": submitted_ms,
                "evidence_at": submitted_ms,
                "date_ok": True,
            }
            verified_alone.append(idx)

        reviews: list[ReviewRequest] = []
        for idx, reason in review_pairs:
            rev = await self._open_review(
                guild_id, theme, user_id, "group", by_index[idx], reason, submitted_ms
            )
            saved[idx] = {
                **saved.get(idx, {}),
                "status": REVIEW,
                "stage": "group",
                "reason": reason,
                "review_id": rev.review_id,
                "evidence_at": submitted_ms,
            }
            reviews.append(rev)

        await self.store.save_squares(guild_id, theme.event_key, user_id, saved)
        completed = await self._check_completion(guild_id, theme, user_id, len(specs))

        parts: list[str] = []
        all_verified = sorted(verified_ids + verified_alone)
        if all_verified:
            nums = ", ".join(f"#{i + 1}" for i in all_verified)
            parts.append(f"\u2705 Confirmados pela lista: quadrado {nums}.")
        if reviews:
            nums = ", ".join(str(r.square_label) for r in reviews)
            parts.append(f"\U0001f50e Enviado para revisão da moderação ({nums}).")
        if not parts:
            parts.append(
                "\u2139\ufe0f A lista não confirmou nenhum quadrado novo "
                "(envia primeiro a página de cada Pokémon com pistas ou fora do dia)."
            )
        kind = "verified" if all_verified else ("review" if reviews else "waiting")
        return Outcome(
            kind,
            " ".join(parts),
            reviews=reviews or None,
            completed=completed,
        )

    async def attach_review_message(
        self, guild_id: int, review_id: str, channel_id: int, message_id: int
    ) -> None:
        await self.store.attach_review_message(review_id, channel_id, message_id)
        theme = await self.theme_for(guild_id)
        ekey = theme.event_key if theme else "unknown"
        purge = _purge_date(theme.ends_on if theme else None, self._today())
        await self.store.track_message(guild_id, ekey, channel_id, message_id, purge)

    async def track_staff_message(
        self, guild_id: int, channel_id: int, message_id: int
    ) -> None:
        theme = await self.theme_for(guild_id)
        ekey = theme.event_key if theme else "unknown"
        purge = _purge_date(theme.ends_on if theme else None, self._today())
        await self.store.track_message(guild_id, ekey, channel_id, message_id, purge)

    async def decide_review(
        self,
        guild_id: int,
        review_id: str,
        approve: bool,
        actor_id: int,
        role_ids: list[int],
        is_admin: bool,
    ) -> DecisionOutcome:
        if not await self.is_staff(guild_id, actor_id, role_ids, is_admin):
            raise ServiceError("Apenas a moderação pode aprovar ou rejeitar revisões.")
        review = await self.store.get_review(review_id)
        if review is None or review["status"] != "open":
            raise ServiceError("Esta revisão já foi decidida ou expirou.")

        user_id = int(review["user_id"])
        event_key = review["event_key"]
        square_idx = int(review["square_idx"])
        stage = review["stage"]
        submitted_ms = int(review["submitted_at_ms"])

        entry = await self.store.get_entry(guild_id, event_key, user_id)
        if entry is None:
            await self.store.close_review(review_id, "expired", actor_id)
            raise ServiceError("A inscrição desse jogador já não existe.")

        saved = dict(entry["squares"])
        completed: Completion | None = None
        if approve:
            current = dict(saved.get(square_idx, {}))
            if stage == "pokemon":
                current["status"] = PENDING_GROUP
                current["date_ok"] = True
                current.pop("reason", None)
                saved[square_idx] = current
                await self.store.save_squares(guild_id, event_key, user_id, saved)
                msg = f"quadrado #{square_idx + 1} aprovado (aguarda captura da lista de Pokémon)."
            else:
                current["status"] = VERIFIED
                current["evidence_at"] = current.get("evidence_at") or submitted_ms
                current.pop("reason", None)
                saved[square_idx] = current
                await self.store.save_squares(guild_id, event_key, user_id, saved)
                theme = await self.theme_for(guild_id)
                if theme and theme.event_key == event_key:
                    gen = self._generator()
                    card = self._card_for(
                        guild_id, user_id, theme, entry["reroll_count"], gen
                    )
                    specs = squares_from_card(card, self.stats.get())
                    completed = await self._check_completion(
                        guild_id, theme, user_id, len(specs)
                    )
                msg = f"quadrado #{square_idx + 1} verificado."
            await self.store.close_review(review_id, "approved", actor_id)
            self.delete_review_image(review_id)
        else:
            saved.pop(square_idx, None)
            await self.store.save_squares(guild_id, event_key, user_id, saved)
            await self.store.close_review(review_id, "rejected", actor_id)
            self.delete_review_image(review_id)
            msg = (
                f"quadrado #{square_idx + 1} rejeitado (reaberto para nova submissão)."
            )

        return DecisionOutcome(user_id, approve, msg, completed)

    async def override_square(
        self,
        guild_id: int,
        actor_id: int,
        role_ids: list[int],
        is_admin: bool,
        target_user_id: int,
        number: int,
        action: str,
    ) -> DecisionOutcome:
        if not await self.is_staff(guild_id, actor_id, role_ids, is_admin):
            raise ServiceError("Apenas a moderação pode alterar quadrados.")
        theme, entry, _, specs = await self._player_context(guild_id, target_user_id)
        index = number - 1
        spec = next((s for s in specs if s.index == index), None)
        if spec is None:
            valid = ", ".join(str(s.index + 1) for s in specs)
            raise ServiceError(
                f"O quadrado #{number} não é verificável neste cartão. Quadrados válidos: {valid}."
            )
        saved = dict(entry["squares"])
        now_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
        completed: Completion | None = None
        if action == "verify":
            current = dict(saved.get(index, {}))
            current["status"] = VERIFIED
            current["evidence_at"] = current.get("evidence_at") or now_ms
            current["submitted_at"] = current.get("submitted_at") or now_ms
            saved[index] = current
            await self.store.save_squares(
                guild_id, theme.event_key, target_user_id, saved
            )
            completed = await self._check_completion(
                guild_id, theme, target_user_id, len(specs)
            )
            return DecisionOutcome(
                target_user_id,
                True,
                f"\u2705 Quadrado **#{number}** ({spec.label}) de <@{target_user_id}> marcado como verificado.",
                completed,
            )
        saved.pop(index, None)
        await self.store.save_squares(
            guild_id, theme.event_key, target_user_id, saved, complete_at_ms=None
        )
        return DecisionOutcome(
            target_user_id,
            False,
            f"\U0001f504 Quadrado **#{number}** ({spec.label}) de <@{target_user_id}> reaberto.",
        )

    # ---- standings & shoutouts ----

    async def results(self, guild_id: int) -> str:
        theme = await self.theme_for(guild_id)
        if theme is None:
            raise ServiceError("Não há nenhum evento de Bingo ativo.")
        entries = await self.store.list_event_entries(guild_id, theme.event_key)
        placements = await self.store.rankings(guild_id, theme.event_key)
        return format_results(
            theme.title, placements, lambda u: f"<@{u}>", entrants=len(entries)
        )

    async def winners(self, guild_id: int, month: str | None = None) -> str:
        archived = await self.store.get_archived_winners(guild_id, month)
        if not archived:
            if month:
                return f"Não há resultados arquivados para `{month}`."
            return "Ainda não há resultados arquivados de eventos anteriores."
        blocks = [
            format_results(
                item["title"],
                item["placements"],
                lambda u: f"<@{u}>",
                entrants=item["entrants"],
            )
            for item in archived
        ]
        return "\n\n".join(blocks)

    async def congratulation(
        self, guild_id: int, completion: Completion, mention: str
    ) -> str:
        theme = await self.theme_for(guild_id)
        title = theme.title if theme else "Community Day Bingo"
        draw = " (empate)" if completion.draw else ""
        return (
            f"{completion.medal} **BINGO! {title}**\n"
            f"Parabéns {mention}! Completaste o cartão em **{completion.rank}.º lugar**{draw}!"
        )

    async def purge_expired(self, delete_message) -> int:
        """Delete expired review/staff messages and archive/purge old event entries."""
        today = self._today()
        removed = 0
        for row in await self.store.expired_messages(today):
            if await delete_message(row["channel_id"], row["message_id"]):
                await self.store.delete_tracked_message_row(row["id"])
                removed += 1
        await self.store.purge_expired_entries(today)
        return removed

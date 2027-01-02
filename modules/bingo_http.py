"""Localhost-only HTTP bridge exposing Community Day Bingo to pogoleiria.pt."""

from __future__ import annotations

import datetime as dt
import hmac
import logging
import time
from typing import Any

from aiohttp import web

from modules.bingo_cards import CardError
from modules.bingo_judge import (
    PENDING_GROUP,
    REVIEW,
    VERIFIED,
    rank_placements,
    squares_from_card,
)
from modules.bingo_models import Theme
from modules.bingo_service import MAX_SCREENSHOT_BYTES, NotJoinedError, ServiceError
from modules.config import Config

LOGGER = logging.getLogger(__name__)

MAX_WEB_FILES = 5
# Multipart body headroom for up to 5 screenshots of 12 MB each.
MAX_REQUEST_BYTES = MAX_SCREENSHOT_BYTES * MAX_WEB_FILES + 2 * 1024 * 1024


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=dt.timezone.utc).isoformat()
        return value.isoformat()
    return str(value)


def _serialize_theme(theme: Theme | None) -> dict[str, Any] | None:
    if theme is None:
        return None
    return {
        "event_key": theme.event_key,
        "title": theme.title,
        "kind": theme.kind,
        "event_type": theme.event_type,
        "event_dates": list(theme.event_dates),
        "ends_on": theme.ends_on.isoformat() if theme.ends_on else None,
        "source_url": theme.source_url,
        "hero_url": theme.hero_url,
        "manual": bool(theme.manual),
        "pokemon": [
            {
                "name": p.name,
                "key": p.key,
                "dex": p.dex,
                "form_id": p.form_id,
                "bonus": p.bonus,
                "day": p.day,
            }
            for p in theme.pokemon
        ],
        "attacks": [
            {
                "pokemon": {
                    "name": a.pokemon.name,
                    "key": a.pokemon.key,
                    "dex": a.pokemon.dex,
                    "form_id": a.pokemon.form_id,
                },
                "evolution": {
                    "name": a.evolution.name,
                    "key": a.evolution.key,
                    "dex": a.evolution.dex,
                    "form_id": a.evolution.form_id,
                },
                "move": a.move,
                "category": a.category,
                "move_id": a.move_id,
                "move_type_id": a.move_type_id,
                "availability": a.availability,
                "via": a.via,
            }
            for a in theme.attacks
        ],
    }


def _parse_user_id(raw: str | None) -> int | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text.isdigit():
        return None
    value = int(text)
    return value if value > 0 else None


class BingoHttpServer:
    """Thin authenticated aiohttp.web server sharing Poliswag's BingoService."""

    def __init__(
        self,
        poliswag,
        cog,
        *,
        host: str = "0.0.0.0",
        port: int | None = None,
        secret: str | None = None,
    ) -> None:
        self.poliswag = poliswag
        self.cog = cog
        self.host = host
        self.port = Config.BINGO_WEB_API_PORT if port is None else port
        self.secret = (
            Config.BINGO_WEB_API_SECRET if secret is None else secret
        ).strip()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.port and self.port > 0 and self.secret)

    def _guild_id(self) -> int | None:
        if Config.BINGO_GUILD_ID:
            return Config.BINGO_GUILD_ID
        guilds = getattr(self.poliswag, "guilds", None) or []
        if guilds:
            return int(guilds[0].id)
        for attr in ("CONVIVIO_CHANNEL", "MOD_CHANNEL"):
            ch = getattr(self.poliswag, attr, None)
            guild = getattr(ch, "guild", None)
            if guild is not None:
                return int(guild.id)
        return None

    def _authorized(self, request: web.Request) -> bool:
        if not self.secret:
            return False
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        token = header[7:].strip()
        return hmac.compare_digest(token, self.secret)

    def build_app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_REQUEST_BYTES)
        app.router.add_get("/bingo/health", self.handle_health)
        app.router.add_get("/bingo/state", self.handle_state)
        app.router.add_post("/bingo/join", self.handle_join)
        app.router.add_post("/bingo/submit", self.handle_submit)
        app.router.add_post("/bingo/ask-staff", self.handle_ask_staff)
        app.router.add_get("/bingo/card.png", self.handle_card_png)
        app.router.add_post("/bingo/checkin", self.handle_checkin)
        app.router.add_get("/bingo/mod/reviews", self.handle_mod_reviews)
        app.router.add_get(
            "/bingo/mod/review-image/{review_id}", self.handle_mod_review_image
        )
        app.router.add_post("/bingo/mod/decide", self.handle_mod_decide)
        app.router.add_post("/bingo/mod/checkin-create", self.handle_mod_checkin_create)
        return app

    async def start(self) -> None:
        if not self.enabled:
            LOGGER.info("Bingo HTTP bridge disabled (BINGO_WEB_API_PORT/SECRET unset).")
            return
        app = self.build_app()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        LOGGER.info("Bingo HTTP bridge listening on %s:%s", self.host, self.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def _actor_staff_context(
        self, guild_id: int, user_id: int
    ) -> tuple[list[int], bool]:
        if user_id == Config.MY_ID:
            return [], True
        admin_ids = getattr(self.poliswag, "ADMIN_USERS_IDS", None) or []
        if str(user_id) in admin_ids:
            return [], True
        role_ids: list[int] = []
        is_admin = False
        guild = None
        get_guild = getattr(self.poliswag, "get_guild", None)
        if callable(get_guild):
            guild = get_guild(guild_id)
        if guild is not None:
            member = guild.get_member(user_id)
            if member is not None:
                role_ids = [int(r.id) for r in getattr(member, "roles", [])]
                perms = getattr(member, "guild_permissions", None)
                is_admin = bool(perms and getattr(perms, "manage_guild", False))
        return role_ids, is_admin

    async def _is_web_staff(self, guild_id: int, user_id: int | None) -> bool:
        if user_id is None:
            return False
        role_ids, is_admin = await self._actor_staff_context(guild_id, user_id)
        if is_admin:
            return True
        is_staff_fn = getattr(self.poliswag.bingo_service, "is_staff", None)
        if not callable(is_staff_fn):
            return False
        return await is_staff_fn(guild_id, user_id, role_ids, is_admin)

    def _require_auth(self, request: web.Request) -> web.Response | None:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return None

    async def _build_state_payload(
        self,
        guild_id: int,
        user_id: int | None,
        month: str | None = None,
    ) -> dict[str, Any]:
        service = self.poliswag.bingo_service
        store = service.store
        theme = await service.theme_for(guild_id)
        entry_payload: dict[str, Any] | None = None
        leaderboard: list[dict[str, Any]] = []

        if theme is not None:
            raw_entries = await store.list_event_leaderboard(guild_id, theme.event_key)
            finished_times = {
                e["user_id"]: e["complete_at_ms"]
                for e in raw_entries
                if e["complete_at_ms"] is not None
            }
            placements = {p.user_id: p.rank for p in rank_placements(finished_times)}
            total_required = 11 if theme.kind == "year_end" else 8

            if user_id is not None:
                raw_entry = await store.get_entry(guild_id, theme.event_key, user_id)
                if raw_entry is not None:
                    gen = service._generator()
                    card = service._card_for(
                        guild_id, user_id, theme, raw_entry["reroll_count"], gen
                    )
                    stats = service.stats.get()
                    specs_by_idx = {
                        spec.index: spec for spec in squares_from_card(card, stats)
                    }
                    total_required = len(specs_by_idx) or total_required
                    saved = raw_entry["squares"]
                    pokemon_by_key = {p.key: p for p in theme.pokemon}
                    cells = []
                    verified_count = 0
                    pending_count = 0
                    review_count = 0
                    for idx, cell in enumerate(card.cells):
                        spec = specs_by_idx.get(idx)
                        if cell.free:
                            cells.append(
                                {
                                    "index": idx,
                                    "number": idx + 1,
                                    "free": True,
                                    "placeholder": False,
                                    "key": None,
                                    "species": None,
                                    "pokemon_name": None,
                                    "dex": None,
                                    "form_id": 0,
                                    "low": None,
                                    "high": None,
                                    "clue": None,
                                    "label": "LIVRE",
                                    "status": "free",
                                    "note": "",
                                }
                            )
                            continue
                        state = saved.get(idx, {})
                        status = state.get("status", "open")
                        if status == VERIFIED:
                            verified_count += 1
                        elif status == PENDING_GROUP:
                            pending_count += 1
                        elif status == REVIEW:
                            review_count += 1
                        ref = pokemon_by_key.get(cell.key or "")
                        species_stat = stats.species.get(cell.key or "")
                        dex = (
                            ref.dex
                            if ref is not None
                            else (species_stat.dex if species_stat else None)
                        )
                        form_id = ref.form_id if ref is not None else 0
                        poke_name = (
                            ref.name
                            if ref is not None
                            else (
                                species_stat.species
                                if species_stat
                                else (cell.key or "")
                            )
                        )
                        cells.append(
                            {
                                "index": idx,
                                "number": idx + 1,
                                "free": False,
                                "placeholder": bool(cell.placeholder),
                                "key": cell.key,
                                "species": spec.species if spec else cell.key,
                                "pokemon_name": poke_name,
                                "dex": dex,
                                "form_id": form_id,
                                "low": spec.low if spec else None,
                                "high": spec.high if spec else None,
                                "clue": spec.clue if spec else None,
                                "label": (
                                    spec.label if spec else " ".join(cell.lines).strip()
                                ),
                                "status": status,
                                "note": str(state.get("reason") or ""),
                            }
                        )
                    entry_payload = {
                        "user_id": str(user_id),
                        "joined_at": _iso(raw_entry.get("joined_at")),
                        "complete_at_ms": raw_entry.get("complete_at_ms"),
                        "reroll_count": int(raw_entry.get("reroll_count", 0)),
                        "layout": card.layout,
                        "columns": card.columns,
                        "verified_count": verified_count,
                        "pending_count": pending_count,
                        "review_count": review_count,
                        "total_required": total_required,
                        "rank": placements.get(user_id),
                        "cells": cells,
                    }

            for row in raw_entries:
                uid = row["user_id"]
                squares = row["squares"]
                vcount = sum(1 for s in squares.values() if s.get("status") == VERIFIED)
                leaderboard.append(
                    {
                        "user_id": str(uid),
                        "verified_count": vcount,
                        "total_required": total_required,
                        "complete_at_ms": row["complete_at_ms"],
                        "joined_at": _iso(row["joined_at"]),
                        "rank": placements.get(uid),
                    }
                )
            leaderboard.sort(
                key=lambda item: (
                    0 if item["complete_at_ms"] is not None else 1,
                    item["complete_at_ms"] if item["complete_at_ms"] is not None else 0,
                    -item["verified_count"],
                    item["joined_at"] or "",
                )
            )

        archive_months = await store.list_archive_months(guild_id)
        if month:
            raw_archives = await store.get_archived_winners(guild_id, month)
        else:
            raw_archives = await store.list_recent_archives(guild_id, limit=6)
        archives = [
            {
                "event_key": item["event_key"],
                "title": item["title"],
                "month": item["month"],
                "entrants": item["entrants"],
                "placements": [
                    {
                        "user_id": str(p.user_id),
                        "complete_at": p.complete_at,
                        "rank": p.rank,
                    }
                    for p in item["placements"]
                ],
            }
            for item in raw_archives
        ]

        raw_all_time = (
            await store.all_time_leaderboard(guild_id)
            if hasattr(store, "all_time_leaderboard")
            else []
        )
        all_time = [
            {
                "user_id": str(item["user_id"]),
                "events_attended": item["events_attended"],
                "bingos_completed": item["bingos_completed"],
                "meetups_attended": item["meetups_attended"],
                "podiums": item["podiums"],
                "best_rank": item["best_rank"],
                "total_verified": item["total_verified"],
                "streak": item["streak"],
            }
            for item in raw_all_time
        ]
        is_staff = await self._is_web_staff(guild_id, user_id)
        open_reviews_count = 0
        if is_staff and hasattr(store, "list_open_reviews"):
            open_reviews_count = len(await store.list_open_reviews(guild_id))
        active_checkins = (
            await store.list_active_checkins(guild_id)
            if hasattr(store, "list_active_checkins")
            else []
        )
        active_checkin = None
        if active_checkins:
            top = active_checkins[0]
            active_checkin = {
                "title": top["title"],
                "expires_at": top["expires_at"],
                **({"code": top["code"]} if is_staff else {}),
            }

        return {
            "guild_id": str(guild_id),
            "channel_id": (
                str(Config.BINGO_CHANNEL_ID) if Config.BINGO_CHANNEL_ID else None
            ),
            "theme": _serialize_theme(theme),
            "entry": entry_payload,
            "leaderboard": leaderboard,
            "all_time": all_time,
            "archives": archives,
            "archive_months": archive_months,
            "is_staff": is_staff,
            "open_reviews_count": open_reviews_count,
            "active_checkin": active_checkin,
        }

    async def handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def handle_state(self, request: web.Request) -> web.Response:
        denied = self._require_auth(request)
        if denied is not None:
            return denied
        guild_id = self._guild_id()
        if guild_id is None:
            return web.json_response({"error": "guild_unavailable"}, status=503)
        raw_user = request.query.get("user_id")
        user_id = _parse_user_id(raw_user) if raw_user else None
        if raw_user and user_id is None:
            return web.json_response({"error": "invalid_user_id"}, status=400)
        month = request.query.get("month") or None
        try:
            payload = await self._build_state_payload(guild_id, user_id, month=month)
        except (ServiceError, CardError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(payload)

    async def handle_join(self, request: web.Request) -> web.Response:
        denied = self._require_auth(request)
        if denied is not None:
            return denied
        guild_id = self._guild_id()
        if guild_id is None:
            return web.json_response({"error": "guild_unavailable"}, status=503)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        user_id = _parse_user_id(
            body.get("user_id") if isinstance(body, dict) else None
        )
        if user_id is None:
            return web.json_response({"error": "invalid_user_id"}, status=400)
        try:
            joined = await self.poliswag.bingo_service.join(guild_id, user_id)
            state = await self._build_state_payload(guild_id, user_id)
        except (ServiceError, CardError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"newly_joined": joined.newly_joined, "state": state})

    async def handle_submit(self, request: web.Request) -> web.Response:
        denied = self._require_auth(request)
        if denied is not None:
            return denied
        guild_id = self._guild_id()
        if guild_id is None:
            return web.json_response({"error": "guild_unavailable"}, status=503)

        user_id: int | None = None
        files: list[bytes] = []
        try:
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "user_id":
                    user_id = _parse_user_id(await part.text())
                elif part.name in ("file", "files"):
                    if len(files) >= MAX_WEB_FILES:
                        continue
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        chunk = await part.read_chunk(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_SCREENSHOT_BYTES:
                            return web.json_response(
                                {
                                    "error": "Esse ficheiro é demasiado grande. Envia capturas até 12 MB."
                                },
                                status=413,
                            )
                        chunks.append(chunk)
                    if chunks:
                        files.append(b"".join(chunks))
        except Exception as exc:
            LOGGER.warning("Bingo web submit multipart read failed: %s", exc)
            return web.json_response({"error": "Pedido inválido."}, status=400)

        if user_id is None:
            return web.json_response({"error": "invalid_user_id"}, status=400)
        if not files:
            return web.json_response(
                {"error": "Envia pelo menos uma captura de ecrã."}, status=400
            )

        service = self.poliswag.bingo_service
        submitted_ms = int(time.time() * 1000)
        notes: list[dict[str, str]] = []
        completed = None
        has_review = False
        has_rejected = False

        for idx, data in enumerate(files, 1):
            try:
                picture = service.load_screenshot(data)
                outcome = await service.submit_screenshot(
                    guild_id, user_id, picture, submitted_ms
                )
            except NotJoinedError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except (ServiceError, CardError) as exc:
                notes.append({"index": str(idx), "kind": "error", "message": str(exc)})
                has_rejected = True
                continue
            if outcome.review or outcome.reviews:
                has_review = True
                for rev in outcome.reviews or (
                    [outcome.review] if outcome.review else []
                ):
                    if hasattr(service, "save_review_image"):
                        service.save_review_image(rev.review_id, data)
                await self.cog.post_reviews_for_guild(guild_id, outcome, data)
            if outcome.kind in ("rejected", "unclear"):
                has_rejected = True
            notes.append(
                {
                    "index": str(idx),
                    "kind": outcome.kind,
                    "message": outcome.message,
                }
            )
            completed = outcome.completed or completed

        completed_payload = None
        if completed is not None:
            await self.cog.post_completion_for_guild(guild_id, completed, user_id)
            completed_payload = {
                "rank": completed.rank,
                "complete_at": completed.complete_at,
                "draw": completed.draw,
            }

        status_text = await service.status_text(guild_id, user_id)
        state = await self._build_state_payload(guild_id, user_id)
        return web.json_response(
            {
                "notes": notes,
                "status_text": status_text,
                "completed": completed_payload,
                "has_review": has_review,
                "can_ask_staff": has_rejected or has_review,
                "state": state,
            }
        )

    async def handle_ask_staff(self, request: web.Request) -> web.Response:
        denied = self._require_auth(request)
        if denied is not None:
            return denied
        guild_id = self._guild_id()
        if guild_id is None:
            return web.json_response({"error": "guild_unavailable"}, status=503)

        user_id: int | None = None
        note = ""
        files: list[bytes] = []
        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "user_id":
                    user_id = _parse_user_id(await part.text())
                elif part.name == "note":
                    note = (await part.text()).strip()[:400]
                elif part.name in ("file", "files") and len(files) < MAX_WEB_FILES:
                    data = await part.read()
                    if 0 < len(data) <= MAX_SCREENSHOT_BYTES:
                        files.append(data)
        else:
            try:
                body = await request.json()
            except Exception:
                return web.json_response({"error": "invalid_json"}, status=400)
            if isinstance(body, dict):
                user_id = _parse_user_id(body.get("user_id"))
                note = str(body.get("note") or "").strip()[:400]

        if user_id is None:
            return web.json_response({"error": "invalid_user_id"}, status=400)
        ok = await self.cog.post_ask_staff_for_guild(
            guild_id, user_id, files=files, note=note
        )
        if not ok:
            return web.json_response(
                {"error": "Canal de moderação indisponível."}, status=503
            )
        return web.json_response({"ok": True})

    async def handle_card_png(self, request: web.Request) -> web.Response:
        denied = self._require_auth(request)
        if denied is not None:
            return denied
        guild_id = self._guild_id()
        if guild_id is None:
            return web.json_response({"error": "guild_unavailable"}, status=503)
        service = self.poliswag.bingo_service
        if request.query.get("sample") == "1":
            try:
                png = await service.render_sample(guild_id)
            except (ServiceError, CardError) as exc:
                return web.json_response({"error": str(exc)}, status=400)
            return web.Response(
                body=png,
                content_type="image/png",
                headers={"Cache-Control": "no-store"},
            )
        user_id = _parse_user_id(request.query.get("user_id"))
        if user_id is None:
            return web.json_response({"error": "invalid_user_id"}, status=400)
        try:
            rendered = await service.render_card(guild_id, user_id, extended=False)
        except NotJoinedError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except (ServiceError, CardError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.Response(
            body=rendered.png,
            content_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    async def handle_checkin(self, request: web.Request) -> web.Response:
        denied = self._require_auth(request)
        if denied is not None:
            return denied
        guild_id = self._guild_id()
        if guild_id is None:
            return web.json_response({"error": "guild_unavailable"}, status=503)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        user_id = _parse_user_id(
            body.get("user_id") if isinstance(body, dict) else None
        )
        code = str(body.get("code") or "") if isinstance(body, dict) else ""
        if user_id is None:
            return web.json_response({"error": "invalid_user_id"}, status=400)
        try:
            badge = await self.poliswag.bingo_service.redeem_meetup_checkin(
                guild_id, user_id, code
            )
            state = await self._build_state_payload(guild_id, user_id)
        except (ServiceError, CardError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True, "badge": badge, "state": state})

    async def handle_mod_reviews(self, request: web.Request) -> web.Response:
        denied = self._require_auth(request)
        if denied is not None:
            return denied
        guild_id = self._guild_id()
        if guild_id is None:
            return web.json_response({"error": "guild_unavailable"}, status=503)
        actor_id = _parse_user_id(request.query.get("user_id"))
        if not await self._is_web_staff(guild_id, actor_id):
            return web.json_response({"error": "forbidden"}, status=403)
        service = self.poliswag.bingo_service
        store = service.store
        raw_reviews = await store.list_open_reviews(guild_id)
        theme = await service.theme_for(guild_id)
        gen = service._generator() if theme is not None else None
        stats = service.stats.get()
        items = []
        for rev in raw_reviews:
            square_label = f"Quadrado #{rev['square_idx'] + 1}"
            if theme is not None and gen is not None:
                try:
                    entry = await store.get_entry(
                        guild_id, rev["event_key"], rev["user_id"]
                    )
                    if entry is not None:
                        card = service._card_for(
                            guild_id,
                            rev["user_id"],
                            theme,
                            entry["reroll_count"],
                            gen,
                        )
                        for spec in squares_from_card(card, stats):
                            if spec.index == rev["square_idx"]:
                                square_label = spec.label
                                break
                except Exception:
                    pass
            has_local = service.read_review_image(rev["review_id"]) is not None
            has_discord_msg = bool(rev.get("channel_id") and rev.get("message_id"))
            items.append(
                {
                    "review_id": rev["review_id"],
                    "user_id": str(rev["user_id"]),
                    "stage": rev["stage"],
                    "square_number": rev["square_idx"] + 1,
                    "square_label": square_label,
                    "reason": rev["reason"],
                    "submitted_at_ms": rev["submitted_at_ms"],
                    "has_image": has_local or has_discord_msg,
                }
            )
        checkins = await store.list_active_checkins(guild_id)
        return web.json_response({"reviews": items, "checkins": checkins})

    async def handle_mod_review_image(self, request: web.Request) -> web.Response:
        denied = self._require_auth(request)
        if denied is not None:
            return denied
        guild_id = self._guild_id()
        if guild_id is None:
            return web.json_response({"error": "guild_unavailable"}, status=503)
        actor_id = _parse_user_id(request.query.get("user_id"))
        if not await self._is_web_staff(guild_id, actor_id):
            return web.json_response({"error": "forbidden"}, status=403)
        review_id = request.match_info.get("review_id", "")
        service = self.poliswag.bingo_service
        data = service.read_review_image(review_id)
        if data is None:
            rev = await service.store.get_review(review_id)
            if rev and rev.get("channel_id") and rev.get("message_id"):
                data = await self.cog.fetch_review_attachment_for_guild(
                    int(rev["channel_id"]), int(rev["message_id"])
                )
                if data:
                    service.save_review_image(review_id, data)
        if data is None:
            return web.json_response({"error": "not_found"}, status=404)
        return web.Response(
            body=data,
            content_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    async def handle_mod_decide(self, request: web.Request) -> web.Response:
        denied = self._require_auth(request)
        if denied is not None:
            return denied
        guild_id = self._guild_id()
        if guild_id is None:
            return web.json_response({"error": "guild_unavailable"}, status=503)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid_json"}, status=400)
        actor_id = _parse_user_id(body.get("user_id"))
        review_id = str(body.get("review_id") or "").strip()
        approve = bool(body.get("approve"))
        if actor_id is None or not review_id:
            return web.json_response({"error": "invalid_params"}, status=400)
        role_ids, is_admin = await self._actor_staff_context(guild_id, actor_id)
        service = self.poliswag.bingo_service
        review_row = await service.store.get_review(review_id)
        try:
            decision = await service.decide_review(
                guild_id, review_id, approve, actor_id, role_ids, is_admin
            )
        except (ServiceError, CardError) as exc:
            return web.json_response({"error": str(exc)}, status=400)

        verdict_label = "Aprovado" if approve else "Rejeitado"
        if review_row and review_row.get("channel_id") and review_row.get("message_id"):
            await self.cog.close_review_message_for_guild(
                int(review_row["channel_id"]),
                int(review_row["message_id"]),
                f"{verdict_label} via site por <@{actor_id}> — {decision.message}",
            )
        if decision.completed is not None:
            await self.cog.post_completion_for_guild(
                guild_id, decision.completed, decision.user_id
            )
        state = await self._build_state_payload(guild_id, actor_id)
        return web.json_response(
            {
                "ok": True,
                "message": decision.message,
                "completed": decision.completed is not None,
                "state": state,
            }
        )

    async def handle_mod_checkin_create(self, request: web.Request) -> web.Response:
        denied = self._require_auth(request)
        if denied is not None:
            return denied
        guild_id = self._guild_id()
        if guild_id is None:
            return web.json_response({"error": "guild_unavailable"}, status=503)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid_json"}, status=400)
        actor_id = _parse_user_id(body.get("user_id"))
        if actor_id is None:
            return web.json_response({"error": "invalid_user_id"}, status=400)
        role_ids, is_admin = await self._actor_staff_context(guild_id, actor_id)
        title = str(body.get("title") or "").strip() or None
        hours = int(body.get("hours") or 6)
        try:
            created = await self.poliswag.bingo_service.create_meetup_checkin(
                guild_id, actor_id, role_ids, is_admin, title=title, hours=hours
            )
        except (ServiceError, CardError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True, "checkin": created})

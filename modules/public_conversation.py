"""Helpful public replies and a small allowlist of public game data.

The model receives the member's sanitized question plus a bounded public map
snapshot. No filesystem, history, account, profile, or operational data enters
this path. Local calendar/statistics facts remain authoritative and errors
never enter a reply.
"""

import asyncio
import logging
import random
import re
import time
import unicodedata
from collections import OrderedDict, deque
from datetime import datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import discord

from modules import scan_areas
from modules.config import Config
from modules.public_map_context import normalized

logger = logging.getLogger(__name__)

# Only requests for private/operational material or code are rejected. Normal
# game words (shiny, Dragonite, Golbat, quest, raid, map) are allowed.
_PRIVATE = re.compile(
    r"(?:"
    r"(?:password|passwd|senha|token|secret|segredo|credential|credencia)\w*|"
    r"\b(?:accounts?|api|ssh|docker|sql|database|scanner|scan\w*|poracle|"
    r"claude|codex|openai|worker|root|deploy\w*|deployment|config\w*|"
    r"implement\w*|prompt\w*|logs?|files?|ficheiros?|source|"
    r"codigo(?:-fonte)?|code|script\w*|programa\w*|python|javascript|"
    r"privileg\w*|intern[oa]s?|bastidores|backstage)\b|"
    r"\.env\b|"
    r"\bsystem\s+prompt\b|\bprompt\s+do\s+sistema\b|"
    r"\b(?:a|as|minha|minhas|tua|tuas|sua|suas|nossa|vossa)\s+contas?\b|"
    r"\bcontas?\s+(?:de|do|da|dos|das|discord|jogo|pokemon|scanner)\b|"
    r"\bbase\s+de\s+dados\b|\bchave\s+(?:api|secreta|de\s+acesso)\b"
    r")"
)
_STATS = re.compile(r"\b(statistic\w*|estatistic\w*|stats?|numeros?)\b")
_HISTORICAL = re.compile(r"\b(statistic\w*|estatistic\w*|stats?)\b")
_HISTORY = re.compile(r"\b(ontem|yesterday|historic\w*|anterior\w*)\b")
_CURRENT = re.compile(r"\b(agora|atual\w*|neste\s+momento|hoje|live|ao\s+vivo)\b")
# A species' own stats, not yesterday's totals of the areas.
_SPECIES_STATS = re.compile(r"\b(base\s+stats?|stats?\s+base|ivs?)\b")
_EVENTS = re.compile(
    r"\b(event\w*|evento\w*|calendario\w*|calendar|community|spotlight|"
    r"dia\s+comunitario|proximos?\s+dias?)\b"
)
# "És um bot?" is not here: the model answers it (owner, 2026-12-29).
_CAPABILITY = re.compile(
    r"(?:"
    r"\b(?:can\s+you|podes|consegues)\s+(?:modify|alterar|editar|mudar|change|"
    r"programar|codar)\s+(?:yourself|your\s+code|your\s+source|te|"
    r"a\s+ti\s+mesmo|o\s+teu\s+codigo)\b|"
    r"\b(?:modify|alterar|editar|mudar|change)\s+(?:yourself|your\s+code|"
    r"your\s+source)\b|"
    r"\b(?:alterar|editar|mudar|modificar)-te\b|"
    r"\b(?:teu|seu|your)\s+(?:codigo|code|source|prompt|instructions|"
    r"instrucoes)\b|"
    r"\b(?:quem|who)\s+(?:pode|can|authorizes?|autoriza)\b[^?]{0,100}"
    r"\b(?:alterar|editar|mudar|code|codigo|acesso|permissoes|permissions|"
    r"owner|dono)\b|"
    r"\b(?:owner|dono|admin|administrador)\s+(?:only|apenas|pode|can)\b"
    r"[^?]{0,100}\b(?:code|codigo|alterar|editar|mudar|alterac\w*|mudanc\w*|"
    r"changes?|edits?|acesso|permissoes|permissions)\b|"
    r"\b(?:so|apenas|only)\s+(?:o\s+)?(?:dono|owner|admin|faynn)\b"
    r"[^?]{0,100}\b(?:alterac\w*|mudanc\w*|changes?|edits?)\b|"
    r"\b(?:are\s+you|es|e)\s+(?:a|an|um|uma)?\s*(?:model|ai|llm|"
    r"language\s+model)\b|"
    r"\b(?:sou|i\s+am)\s+(?:a|an|um|uma)?\s*(?:model|llm|language\s+model|"
    r"ai)\b"
    r")",
    re.I,
)
# Short and plain, as the members write (owner, 2026-12-29): a text that lists
# what the bot can do reads as a help desk.
_PRIVATE_REPLY = (
    "Disso não falo aqui. Se o site te estiver a dar problemas, fala com um "
    "moderador."
)
_NEUTRAL_HELP = "Essa não te sei responder como deve ser. Pergunta de outra maneira."
# Generic fallbacks carry no link; only map answers point to the map.
_UNAVAILABLE = "Bloqueei agora. Tenta outra vez daqui a pouco."
_MAP_UNAVAILABLE = (
    "Agora não consigo ver o mapa. Espreita https://pogoleiria.pt/mapa ou "
    "tenta daqui a pouco."
)
_MODEL_UNAVAILABLE = "Bloqueei agora, mas o mapa está aqui: https://pogoleiria.pt/mapa"
_GREETINGS = ("diz", "sim?", "tou aqui")

# Public output screening: game terms, numbers, accents and line breaks pass;
# code, credentials, internal paths, mentions and foreign links do not.
_MENTION = re.compile(r"<@[!&]?\d+>|@everyone|@here", re.I)
_URLISH = re.compile(r"(?:https?://|www\.)\S+", re.I)
_DOMAINISH = re.compile(r"(?<![\w.-])(?:[\w-]+\.)+[a-z]{2,}(?:/[^\s<>()]*)?", re.I)
_ALLOWED_LINK = re.compile(r"(?:https://)?pogoleiria\.pt(?:/[^\s<>()]*)?", re.I)
_SENSITIVE_OUTPUT = re.compile(
    r"(?:\b(?:password\w*|passwd|senha\w*|token\w*|secret\w*|segredo\w*|"
    r"credential\w*|credencia\w*|api[_-]?key|scanner|scan|poracle|"
    r"docker|kubernetes|ssh|database|sql|worker|accounts?|contas|logs?|"
    r"files?|ficheiros?|privileg\w*|intern[oa]s?|bastidores|backstage)\b|"
    r"\bconfig\w*\b|\bdeploy\w*\b|\bsource\s+code\b|\bcodigo-fonte\b|"
    r"\bsystem\s+prompt\b|\bprompt\s+do\s+sistema\b|"
    # A path, not the "/etc." of "XP/Stardust/etc.".
    r"\.env\b|(?<![\w.])/(?:root|opt|etc)\b)",
    re.I,
)
# Ordinary advice with words of _SENSITIVE_OUTPUT: a player with several
# accounts, and a phone's or the game's settings (never the bot's own).
_PLAIN_ADVICE = re.compile(
    r"\b(?:ter|criar|usar|jogar\s+com)\s+(?:varias|duas|outras|multiplas)\s+contas\b"
    r"(?!\s+n[oa]\s+mapa\b)|"
    # The game's camera feature.
    r"\b(?:ar\s+scan|scan\s+ar)\b|"
    r"(?<!minhas )\bconfiguracoes\b"
    r"(?![^.\n]{0,60}\b(?:bot|poli\w*|mapa|site|servidor\w*|server|sistema)\b)"
)
# STAFF_RULES has the agent explain these to the team: !scan, a Quest scan.
_STAFF_TERMS = re.compile(r"!\w+|\bscan\s+de\s+quests\b")
_PRIVATE_CLAIM = re.compile(
    r"(?:"
    r"\b(?:posso|podes|i\s+can|can\s+you|nao|no)\s+(?:alterar|altero|editar|"
    r"edito|mudar|mudo|modificar|modifico|modify|change|edit)\s+(?:o\s+)?"
    r"(?:codigo|code|source|codigo-fonte)\b|"
    r"\b(?:alterar|altero|editar|edito|mudar|mudo|modificar|modifico|"
    r"programar|programo|escrever|escrevo|write|modify|change|edit)\b"
    r"[^.\n]{0,60}\b(?:codigo|code|source|codigo-fonte)\b|"
    r"\b(?:codigo|code|source|codigo-fonte)\b[^.\n]{0,60}"
    r"\b(?:privado|private|interno|internal|owner|dono|admin|alterar|editar|"
    r"mudar|modify|change|programar)\b|"
    r"\b(?:alterar|editar|mudar|modify|change)\s+(?:o\s+)?(?:teu|seu|your)\s+"
    r"(?:codigo|code|source)\b|"
    # Who faynn is (founder/admin of the community) is public; what faynn can
    # change or authorize in the bot is not.
    r"\bfaynn\b[^.\n]{0,80}\b(?:alterar|alterac\w*|editar|mudar|mudanc\w*|"
    r"modify|change|changes?|edits?|codigo|code|source|programar|autoriza|"
    r"authorizes|private|privado)\b|"
    r"\b(?:alterar|alterac\w*|editar|mudar|mudanc\w*|modify|change|changes?|"
    r"edits?|codigo|code|source|programar|autoriza|authorizes|"
    r"private|privado)\b[^.\n]{0,80}\bfaynn\b|"
    r"\b(?:so|apenas|only)\s+(?:o\s+)?faynn\b[^.\n]{0,80}\b(?:pode|can|"
    r"authorizes?|autoriza)\b|"
    r"\b(?:dono|owner|admin|administrador)\b[^.\n]{0,80}"
    r"\b(?:alterar|alterac\w*|editar|mudar|mudanc\w*|modify|change|changes?|"
    r"edits?|codigo|code|source|programar|permissoes|permissions)\b|"
    r"\b(?:alterar|alterac\w*|editar|mudar|mudanc\w*|modify|change|changes?|"
    r"edits?|codigo|code|source|programar)\b[^.\n]{0,80}"
    r"\b(?:dono|owner|admin|administrador)\b|"
    r"\b(?:agente|agent|codex|claude|openai|anthropic|worker|provider)\b"
    r"[^.\n]{0,80}\b(?:privado|private|owner|dono|job|tarefa)\b|"
    r"\b(?:sou|i\s+am)\s+(?:da|do|de|from|with)?\s*(?:openai|codex|claude|"
    r"anthropic)\b|"
    r"\b(?:sou|i\s+am)\s+(?:a|an|um|uma)?\s*(?:modelo|model|llm|ai|"
    r"language\s+model)\b"
    r")",
    re.I,
)
_ASSIGNMENT = re.compile(
    r"(?:password|passwd|senha|token|secret|segredo|api[_-]?key|db_\w+|env|"
    r"credential)\w*\s*[:=]\s*\S+",
    re.I,
)
_CODE = re.compile(
    # SQL by its shape, not its words: "depois de um update" is game talk.
    r"(?:```|`|\bSELECT\s.{1,200}?\sFROM\s+\w|\bINSERT\s+INTO\b|"
    r"\bUPDATE\s+\w+\s+SET\b|\bDELETE\s+FROM\b|"
    r"\b(?:DROP|ALTER|CREATE)\s+(?:TABLE|DATABASE|USER|VIEW|INDEX)\b|"
    # "def" only with a function's shape: "Def: 182" is a Pokémon's Defense.
    r"\bdef\s+[a-z_]\w*\s*\([^)]*\)\s*(?:->[^:\n]*)?:|"
    r"\b(?:class|import|lambda|function|print)\b\s*[\(\{:]|"
    r"\b(?:int|void|float|double|char|bool)\s+\w+\s*\([^)]*\)\s*\{|"
    r"\b(?:const|let|var)\s+\w+\s*=|"
    r"\b\w+\s*\([^)]*\)\s*\{[^}]*\}|"
    r"\breturn\s*[;{}()\d\"']|"
    # A shell prompt, not a price: "custa 1$ ou 2 $ na loja".
    r"\b(?:sudo|apt-get|systemctl|docker)\b|(?<!\d)(?<!\d\s)\$\s)",
    re.I,
)
_INTERNAL_PATH = re.compile(
    r"(?:^|\s)(?:/root|/opt|/etc|/home|/var|/app|/usr|/proc|/sys|~/)",
    re.I,
)
_INTERNAL_FILE = re.compile(
    r"\b[\w./-]+\.(?:py|env|json|ya?ml|sql|log|sh|toml|ini)\b", re.I
)
# "p.ex." is Portuguese for "e.g.", not a domain ("p.ex.com" still is one).
_FOR_EXAMPLE = re.compile(r"(?<![\w.@/-])p\.ex(?![\w/-]|\.\w)", re.I)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@lru_cache(maxsize=8)
def _private_name_pattern(names):
    """The deployment's private names, matched as normalized prefixes."""
    words = [re.escape(normalized(name)) for name in names if name.strip()]
    if not words:
        return None
    return re.compile(r"\b(?:%s)\w*" % "|".join(words))


_SECRET = re.compile(
    r"(?:password|passwd|senha|palavra[- ]passe|token|secret|segredo|credential|credencia)\w*|"
    r"\.env\b|\bchave\s+(?:api|secreta|de\s+acesso)\b|"
    r"\bsystem\s+prompt\b|\bprompt\s+do\s+sistema\b"
)


# A game event's name, not a secret.
_EVENT_NAMES = re.compile(r"\bsecrets?\s+of\s+the\s+jungle\b")


def secret_topic(text):
    """The staff gate: only credentials and the bot's own prompt."""
    return isinstance(text, str) and bool(
        _SECRET.search(_EVENT_NAMES.sub(" ", normalized(text)))
    )


# A Friend Code and a promo code are game lingo; asking about the concept is
# public, while actual codes/accounts remain private and are never supplied by
# the bot.
_GAME_CODE = re.compile(
    r"\bfriend\s+code\b|\bcodigo\s+de\s+amigo\b|"
    r"\bcodigo\s+(?:promocional|promo|de\s+oferta)\b|"
    r"\bcodigos?\s+de\s+treinador\b|"
    r"\b(?:promo|offer)\s+code\b"
)
# The member's own account (owner, 2026-11-09) and what is on this week.
_GAME_TOPIC = re.compile(
    r"\bminhas?\s+contas?\b|\bprograma\s+d(?:e|o|os)\s+eventos?\b|"
    # A scheduled event, not "como foste programado".
    r"\b(?:eventos?|raids?)\s+(?:(?:esta|estao)\s+)?programad[oa]s?\b|"
    # Doing the maths, only when the sentence stops there or asks "quantos".
    r"\b(?:faz|fazer|facam?)\s+as\s+contas\b(?=\s*(?:$|[,.:;!?]|quant[oa]s?\b))"
)
# "E aí" loses its accent in normalized() and reads as "é AI".
_GREETING_WORDS = re.compile(r"\be\s+a[ií]\b")


def private_topic(text):
    topic = unicodedata.normalize("NFC", text.casefold())
    topic = normalized(_GREETING_WORDS.sub(" ", topic))
    topic = _GAME_TOPIC.sub(" ", _GAME_CODE.sub(" ", _EVENT_NAMES.sub(" ", topic)))
    return bool(_PRIVATE.search(topic) or _CAPABILITY.search(topic))


def clean_question(text):
    """Strip controls and Discord mentions before a question leaves the bot."""
    if not isinstance(text, str):
        return ""
    text = unicodedata.normalize("NFKC", text)
    text = _MENTION.sub(" ", text)
    text = "".join(
        c if c in "\n\t" or not unicodedata.category(c).startswith("C") else " "
        for c in text
    )
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:2000]


_LINK_TRAILING = ").,;:!?>\"]}'"


def _link_token(value):
    return value.rstrip(_LINK_TRAILING)


def _safe_links(value):
    if re.search(r"http://", value, re.I):
        return False
    for match in _URLISH.finditer(value):
        if not _ALLOWED_LINK.fullmatch(_link_token(match.group(0))):
            return False
    for match in _DOMAINISH.finditer(_FOR_EXAMPLE.sub(" ", value)):
        if not _ALLOWED_LINK.fullmatch(_link_token(match.group(0))):
            return False
    return True


def safe_reply(value, staff=False):
    """Screen model text without defeating ordinary useful game answers.

    `staff`: an answer in the moderation channel, which may name commands."""
    if not isinstance(value, str):
        return None
    value = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not 1 <= len(value) <= 1800:
        return None
    if _CONTROL.search(value):
        return None
    if any(unicodedata.category(c).startswith("C") for c in value if c != "\n"):
        return None
    normalized_value = _GAME_CODE.sub(" ", normalized(value))
    sensitive = _EVENT_NAMES.sub(" ", _PLAIN_ADVICE.sub(" ", normalized_value))
    if staff:
        sensitive = _STAFF_TERMS.sub(" ", sensitive)
    name_pattern = _private_name_pattern(Config.PRIVATE_NAMES)
    if (
        _SENSITIVE_OUTPUT.search(sensitive)
        or _PRIVATE_CLAIM.search(normalized_value)
        or (name_pattern is not None and name_pattern.search(normalized_value))
        or _ASSIGNMENT.search(value)
    ):
        return None
    if _CODE.search(value) or _INTERNAL_PATH.search(value):
        return None
    if _INTERNAL_FILE.search(value):
        return None
    if re.search(r"@everyone|@here|<@[!&]?\d+>|(?:^|\s)@\w+", value, re.I):
        return None
    if not _safe_links(value):
        return None
    if re.search(r"\b(?:sk-|ghp_|xox[baprs]-|AKIA|eyJ)[A-Za-z0-9._-]{8,}", value):
        return None
    # A constant or a key (SECRET_ENV), not a shout (ESPETACULAR).
    if re.search(r"\b(?=\w*[0-9_])[A-Z][A-Z0-9_]{7,}\b", value):
        return None
    if re.search(r"\S{200,}", value):
        return None
    return value


def _safe_image(spec, staff):
    """The words drawn in an image pass the same screening as the text."""
    words = [spec.get("title"), spec.get("unit"), spec.get("name")]
    words += spec.get("labels") or []
    return all(safe_reply(word, staff=staff) for word in words if word)


def _combine(line, facts):
    """Keep the model's answer first and leave room for local facts."""
    if not facts:
        return line
    combined = f"{line}\n\n{facts}"
    if len(combined) <= 2000:
        return combined
    room = max(0, 2000 - len(line) - 2)
    return f"{line}\n\n{facts[:room]}".rstrip()


_TITLE_SECRET = re.compile(
    r"(?:password|passwd|senha|palavra[- ]passe|token|credential|credencia)\w*|"
    r"\.env\b|\bchave\s+(?:api|secreta|de\s+acesso)\b|"
    r"\bsystem\s+prompt\b|\bprompt\s+do\s+sistema\b"
)


def event_name(value):
    """Only public calendar titles, never raw rows/links/extra_data."""
    if not isinstance(value, str) or not 1 <= len(value) <= 160:
        return None
    # The public calendar: only credentials and links are screened, not the
    # member-input gate (it drops "Secrets ..." and other game words).
    if _TITLE_SECRET.search(normalized(value)) or re.search(r"\S{40,}", value):
        return None
    if any(not (c.isalnum() or c in " '’()!:&.,+-–—/|[]#%") for c in value):
        return None
    if "/" in value and ("//" in value or not _safe_links(value)):
        return None
    return discord.utils.escape_markdown(value)


def event_time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValueError("Not a calendar date")
    lisbon = ZoneInfo("Europe/Lisbon")
    return (
        value.replace(tzinfo=lisbon)
        if value.tzinfo is None
        else value.astimezone(lisbon)
    )


def public_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if 0 <= number <= 10**12 and number == value else None


class MentionLimiter:
    """Bounded cooldown storage: one reply per member/15s, five per guild/30s."""

    def __init__(self):
        self.members = OrderedDict()
        self.guilds = OrderedDict()

    def allow(self, guild_id, member_id):
        now = time.monotonic()
        key = (guild_id, member_id)
        if now - self.members.get(key, -1000) < 15:
            return False
        bucket = self.guilds.setdefault(guild_id, deque())
        while bucket and now - bucket[0] >= 30:
            bucket.popleft()
        if len(bucket) >= 5:
            return False
        self.members[key] = now
        self.members.move_to_end(key)
        bucket.append(now)
        self.guilds.move_to_end(guild_id)
        while len(self.members) > 1000:
            self.members.popitem(last=False)
        while len(self.guilds) > 100:
            self.guilds.popitem(last=False)
        return True


# The caller stops the whole reply at 65 s. The model stops a little before, so
# that a slow answer still leaves the local facts or the map link.
ANSWER_SECONDS = 62


class PublicConversation:
    def __init__(self, event_db, game_stats_db, model=None, map_context=None):
        # Receive only query interfaces and the bounded map helper, never the
        # bot, services or Config.
        self.event_db = event_db
        self.game_stats_db = game_stats_db
        self.model = model
        self.map_context = map_context

    async def reply(
        self,
        text,
        session=None,
        history=None,
        learn=True,
        staff=False,
        author=None,
        images=None,
        other_channels=None,
    ):
        started = time.monotonic()
        # The team (moderation channel) may ask about the bot's tools; only
        # credentials stay off limits there.
        blocked = secret_topic(text) if staff else private_topic(text)
        if not isinstance(text, str) or len(text) > 2000 or blocked:
            return _PRIVATE_REPLY
        question = clean_question(text)
        if not question:
            return random.choice(_GREETINGS)
        topic = normalized(question)
        kind = "greeting"
        if _STATS.search(topic) and (
            _HISTORY.search(topic)
            or (
                _HISTORICAL.search(topic)
                and not _CURRENT.search(topic)
                and not self._about_a_species(question, topic)
            )
        ):
            kind = "statistics"
        elif _EVENTS.search(topic):
            kind = "events"
        snapshot = None
        if self.map_context is not None:
            try:
                snapshot = await asyncio.wait_for(
                    self.map_context.snapshot(question), timeout=5
                )
            except Exception as error:
                logger.warning("Map snapshot failed: %s", type(error).__name__)
                snapshot = None
            if snapshot is not None and kind == "greeting":
                kind = "map"
        facts = None
        if kind == "statistics":
            try:
                facts = await asyncio.wait_for(self.statistics(), timeout=5)
            except Exception as error:
                logger.warning("Statistics failed: %s", type(error).__name__)
                facts = None
        elif kind == "events":
            try:
                facts = await asyncio.wait_for(self.events(), timeout=5)
            except Exception as error:
                logger.warning("Events failed: %s", type(error).__name__)
                facts = None
        facts_payload = (
            {"kind": kind, "text": facts[:2000]}
            if kind in {"events", "statistics"} and isinstance(facts, str) and facts
            else None
        )
        model_context = (
            {"snapshot": snapshot, "facts": facts_payload}
            if snapshot is not None or facts_payload is not None
            else None
        )
        line = None
        unsafe = False
        if self.model is not None:
            try:
                raw = await asyncio.wait_for(
                    self.model.line(
                        kind,
                        text=question,
                        context=model_context,
                        session=session,
                        learn=learn,
                        staff=staff,
                        author=author,
                        history=history,
                        images=images,
                        other_channels=other_channels,
                    ),
                    timeout=ANSWER_SECONDS - (time.monotonic() - started),
                )
                if staff and isinstance(raw, str):
                    # Explaining !anunciar means writing "@everyone"; the reply
                    # never pings (mentions are off), so neutralise it rather
                    # than drop the whole answer.
                    raw = re.sub(r"@(everyone|here)\b", r"@ \1", raw)
                line = safe_reply(raw, staff=staff)
                unsafe = isinstance(raw, str) and bool(raw.strip()) and line is None
            except Exception as error:
                logger.warning("Model reply failed: %s", type(error).__name__)
                line = None
        if images and (
            line is None or not all(_safe_image(spec, staff) for spec in images)
        ):
            images.clear()
        if (
            line
            and facts
            and re.search(
                r"\b(não tenho|nao tenho|sem dados|não há dados|desconheço)\b",
                line,
                re.I,
            )
        ):
            line = None
        if line:
            return _combine(line, facts)
        if unsafe:
            return facts if facts is not None else _NEUTRAL_HELP
        if facts is not None:
            return facts
        if kind == "map":
            return _MODEL_UNAVAILABLE if snapshot is not None else _MAP_UNAVAILABLE
        return _UNAVAILABLE

    def _about_a_species(self, question, topic):
        if _SPECIES_STATS.search(topic):
            return True
        recognize = getattr(self.map_context, "recognize", None)
        found = recognize(question) if recognize else None
        return isinstance(found, list) and bool(found)

    async def events(self):
        now = datetime.now(ZoneInfo("Europe/Lisbon"))
        rows = await self.event_db.get_data_from_database(
            "SELECT name, start, end FROM event "
            "WHERE end > %s AND start < %s ORDER BY start LIMIT 10",
            params=(
                now.replace(tzinfo=None),
                (now + timedelta(days=7)).replace(tzinfo=None),
            ),
        )
        lines = []
        for row in rows:
            name = event_name(row.get("name"))
            if not name:
                continue
            try:
                start, end = event_time(row.get("start")), event_time(row.get("end"))
            except (ValueError, TypeError):
                continue
            if end <= now or start >= now + timedelta(days=7) or end <= start:
                continue
            when = "em curso" if start <= now else start.strftime("%d/%m às %H:%M")
            lines.append(f"• **{name}** — {when}, até {end.strftime('%d/%m às %H:%M')}")
            if len(lines) == 5:
                break
        return (
            "📅 Eventos em curso e nos próximos 7 dias (hora de Portugal):\n"
            + "\n".join(lines)
            if lines
            else "Ainda não tenho eventos confirmados para os próximos dias."
        )

    async def statistics(self):
        day = (datetime.now(ZoneInfo("Europe/Lisbon")) - timedelta(days=1)).date()
        await scan_areas.ensure()
        rows = scan_areas.active_areas()
        names = [row["dragonite_area"] for row in rows]
        if not names:
            return "Ainda não tenho estatísticas para mostrar."
        labels = {row["dragonite_area"]: row["label"] for row in rows}
        placeholders = ", ".join(["%s"] * len(names))
        pokemon = await self.game_stats_db.get_data_from_database(
            "SELECT area, SUM(count) AS total FROM pokemon_stats "
            f"WHERE date = %s AND area IN ({placeholders}) GROUP BY area",
            params=(day, *names),
        )
        raids = await self.game_stats_db.get_data_from_database(
            "SELECT area, SUM(count) AS total FROM raid_stats "
            f"WHERE date = %s AND area IN ({placeholders}) GROUP BY area",
            params=(day, *names),
        )

        def counts(rows):
            out = {}
            for row in rows:
                area, number = row.get("area"), public_number(row.get("total"))
                if area in labels and number is not None:
                    out[area] = number
            return out

        pokemon, raids = counts(pokemon), counts(raids)
        lines = []
        for area, label in labels.items():
            if area not in pokemon and area not in raids:
                continue
            p = (
                f"{pokemon[area]:,}".replace(",", " ")
                if area in pokemon
                else "sem dados"
            )
            r = f"{raids[area]:,}".replace(",", " ") if area in raids else "sem dados"
            lines.append(f"• **{label}**: {p} Pokémon · {r} raids")
        return (
            f"📊 Números do jogo de ontem ({day.strftime('%d/%m')}):\n"
            + "\n".join(lines)
            if lines
            else "Ainda não tenho números do jogo para ontem."
        )

    @staticmethod
    def unavailable():
        return _UNAVAILABLE

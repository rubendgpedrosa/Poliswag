"""Poliswag keeps a conversation going without being tagged again.

After Poliswag answers in a channel, the channel stays "active" for
ACTIVE_WINDOW. A one-minute loop looks at what members wrote after its last
message there; once they went quiet for QUIET, Hermiswag reads the recent
channel and decides whether any of it is still a conversation with Poliswag
(a follow-up question, an answer to something it asked). It answers only
then, as a plain reply. Limits keep it from barging in: at most one
follow-up per MIN_GAP per channel and MAX_CHAIN in a row without a tag or a
reply to it; a tag resets the chain. It follows one person at a time:
whoever it last answered; what others write meanwhile is only context.
"""

import json
import time
from datetime import datetime, timezone

from modules.hermiswag_proactive import is_ignored

ACTIVE_WINDOW = 15 * 60
# Moderação: after Poliswag speaks, the whole team's messages go to its gate
# for this long (owner, 2026-11-15: "10mins for now").
STAFF_WINDOW = 10 * 60
QUIET = 45
MIN_GAP = 3 * 60
MAX_CHAIN = 3
# Moderação without a tag (owner, 2026-12-19: "too jittery"): at most one
# unprompted reply per STAFF_MIN_GAP and STAFF_MAX_CHAIN in a row; a tag
# resets the chain and is always answered.
STAFF_MIN_GAP = 60
STAFF_MAX_CHAIN = 3

FOLLOWUP_RULES = (
    "Ninguém te mencionou agora. Há pouco falaste neste canal, e o campo "
    "text tem as mensagens que os membros escreveram depois da tua última "
    "resposta; recent_channel_messages tem a conversa antes disso, incluindo "
    "o que tu disseste. Responde só se essas mensagens forem claramente a "
    "continuação da conversa contigo: uma pergunta de seguimento ao que "
    "disseste, uma resposta a algo que perguntaste, ou um pedido que ficou "
    "para ti. Se for conversa entre membros, um simples obrigado, uma "
    "reação, outro assunto, ou se alguém já respondeu, não respondes. Na "
    "dúvida, não respondes. Nesta tarefa o JSON tem duas chaves: "
    '{"reply": "...", "for_me": true ou false}. Só é publicado com for_me '
    "true e reply preenchido."
)
STAFF_UNPROMPTED_RULES = (
    "Estás no canal de moderação e ninguém te marcou: disseram o teu nome, "
    "responderam a uma mensagem tua ou alguém fez uma pergunta no canal. "
    "Respondes só em dois casos: uma pergunta "
    "ou dúvida que é mesmo para ti e a que deves responder (as ferramentas e "
    "comandos do Poliswag, o próprio bot, o jogo ou o mapa), ou alguém está "
    "mesmo a falar contigo, a dirigir-se a ti ou a continuar uma conversa "
    "contigo (vê recent_channel_messages). Uma provocação ou um insulto "
    "dirigido a ti (o Rekrad adora) também conta: respondes à letra, com "
    "humor rápido e sem te ofenderes, uma boca por provocação e não mais. "
    "Se o Rekrad ou outro membro da equipa está a falar com outra pessoa, "
    "a comentar o que disseste ou só a rir, não te metes. Se a equipa estiver a falar de ti "
    "entre si, se a pergunta for para outra pessoa da equipa, for um "
    "comentário solto, outro assunto, ou se alguém já "
    "respondeu, não respondes. Na dúvida, não respondes. Nesta tarefa o JSON "
    'tem duas chaves: {"reply": "...", "for_me": true ou false}. Só é '
    "publicado com for_me true e reply preenchido."
)
FOLLOWUP_FORMAT = (
    'Responde só com o JSON de duas chaves: {"reply": "...", "for_me": true/false}.'
)


class ActiveChannels:
    """In-memory: where Poliswag spoke lately and how much it followed up."""

    def __init__(self):
        self._state = {}

    def spoke(self, channel_id, *, invited, partner=None, now=None):
        """Poliswag answered `partner` here; `invited` (tag/reply) resets the
        chain. Follow-ups only ever continue with that one person."""
        now = time.time() if now is None else now
        entry = self._state.setdefault(
            channel_id, {"at": now, "chain": 0, "followed_at": float("-inf")}
        )
        entry["at"] = now
        entry["partner"] = partner
        if invited:
            entry["chain"] = 0
            entry["staff_chain"] = 0

    def partner(self, channel_id):
        return self._state.get(channel_id, {}).get("partner")

    def staff_allowed(self, channel_id, now=None):
        """An untagged reply in moderação is allowed: not within
        STAFF_MIN_GAP of the last one, fewer than STAFF_MAX_CHAIN in a row."""
        now = time.time() if now is None else now
        entry = self._state.get(channel_id) or {}
        return (
            entry.get("staff_chain", 0) < STAFF_MAX_CHAIN
            and now - entry.get("staff_at", float("-inf")) >= STAFF_MIN_GAP
        )

    def staff_replied(self, channel_id, partner=None, now=None):
        """Poliswag answered in moderação without a tag."""
        now = time.time() if now is None else now
        self.spoke(channel_id, invited=False, partner=partner, now=now)
        entry = self._state[channel_id]
        entry["staff_at"] = now
        entry["staff_chain"] = entry.get("staff_chain", 0) + 1

    def in_conversation(self, channel_id, window, now=None):
        """Poliswag spoke here within `window` seconds."""
        now = time.time() if now is None else now
        entry = self._state.get(channel_id)
        return bool(entry and now - entry["at"] <= window)

    def followed_up(self, channel_id, now=None):
        now = time.time() if now is None else now
        entry = self._state.setdefault(
            channel_id, {"at": now, "chain": 0, "followed_at": float("-inf")}
        )
        entry["at"] = now
        entry["followed_at"] = now
        entry["chain"] += 1

    def due(self, now=None):
        """Channels worth a look now: recently active, not over the limits."""
        now = time.time() if now is None else now
        out = []
        for channel_id, entry in list(self._state.items()):
            if now - entry["at"] > ACTIVE_WINDOW:
                del self._state[channel_id]
                continue
            if entry["chain"] >= MAX_CHAIN or now - entry["followed_at"] < MIN_GAP:
                continue
            out.append(channel_id)
        return out


def new_since_poliswag(messages, own_id, handled, now, partner=None):
    """The partner's messages after Poliswag's last message (messages oldest
    first; everyone's when there is no partner), or [] when there are none,
    they were looked at already, they tag Poliswag (on_message answers
    those), or the newest is too fresh."""
    last = None
    for index, message in enumerate(messages):
        if message.author.id == own_id:
            last = index
    if last is None:
        return []
    after = [
        m
        for m in messages[last + 1 :]
        if not m.author.bot
        and getattr(m, "webhook_id", None) is None
        and not is_ignored(m.content)
        and (partner is None or m.author.id == partner)
    ]
    if not after or any(m.id in handled for m in after):
        return []
    for m in after:
        if any(u.id == own_id for u in getattr(m, "mentions", ())):
            return []
    newest = after[-1].created_at
    if (now - newest).total_seconds() < QUIET:
        return []
    return after


def followup_reply(raw):
    """The reply only when Hermiswag says the messages are for it."""
    if not isinstance(raw, str) or len(raw) > 4096:
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("for_me") is not True:
        return None
    reply = data.get("reply")
    return reply.strip() if isinstance(reply, str) and reply.strip() else None


def utcnow():
    return datetime.now(timezone.utc)

"""Hermiswag's unprompted answers: what it picks, when and for whom."""

from unittest.mock import MagicMock


def test_open_questions_wait_one_minute_and_skip_answered_ones():
    from datetime import timedelta
    from types import SimpleNamespace as N

    from modules.hermiswag_proactive import candidates, looks_like_question, utcnow

    now = utcnow()

    def msg(mid, text, minutes, bot=False, reference=None, mentions=()):
        return N(
            id=mid,
            content=text,
            created_at=now - timedelta(minutes=minutes),
            author=N(id=mid + 1000, bot=bot),
            webhook_id=None,
            reference=None if reference is None else N(message_id=reference),
            mentions=list(mentions),
        )

    messages = [
        msg(1, "Alguém sabe como se evolui o Kubfu?", 45),
        msg(2, "Onde é que fica o Gym da Sé?", 50),
        msg(3, "isso é verdade", 40, reference=2),
        msg(4, "Como faço reset ao Go Plus?", 0.5),
        msg(
            10, "Como se liga o Go Plus ao telemóvel?", 2
        ),  # still under 3 min  # too recent for a 3 min floor
        msg(9, "Qual é o melhor counter para o Garchomp?", 15),
        msg(5, "Quando volta o Dialga?", 300),  # too old
        msg(6, "Há Raids hoje?", 40, bot=True),
        msg(7, "Como se chama o evento?", 40, mentions=[N(id=99)]),
        msg(8, "ok obrigado", 35),
    ]
    found = candidates(messages, now, handled={1}, own_id=99)
    assert [m.id for m, _ in found] == [9]
    found = candidates(messages, now, handled=set(), own_id=99)
    assert [m.id for m, _ in found] == [1, 9]
    assert [m.id for m in found[0][1]][:2] == [2, 3]
    assert looks_like_question("O Go Plus não liga, alguém sabe?")
    assert not looks_like_question("ok?")


def test_unprompted_answers_need_confidence_and_a_checked_source():
    import json as j

    from modules.hermiswag_proactive import confirmed_reply

    ok = {"reply": "Reinicia a app.", "confident": True, "verified_with": "web"}
    assert confirmed_reply(j.dumps(ok)) == "Reinicia a app."
    assert confirmed_reply(j.dumps({**ok, "confident": False})) is None
    assert confirmed_reply(j.dumps({**ok, "verified_with": ""})) is None
    assert confirmed_reply(j.dumps({**ok, "reply": ""})) is None
    tip = {**ok, "reply": "Costuma resolver reiniciar a app. Qual é o telemóvel?"}
    assert confirmed_reply(j.dumps(tip)).endswith("Qual é o telemóvel?")
    assert confirmed_reply("Reinicia a app.") is None


def test_person_budget_caps_proactive_answers():
    from datetime import timedelta
    from types import SimpleNamespace as N

    from modules.hermiswag_proactive import (
        PERSON_LIMIT,
        candidates,
        record_answer,
        utcnow,
    )

    now = utcnow()
    message = N(
        id=1,
        content="Alguém sabe como se evolui o Kubfu agora?",
        created_at=now - timedelta(minutes=5),
        author=N(id=42, bot=False),
        webhook_id=None,
        reference=None,
        mentions=[],
    )
    people = {}
    assert [m.id for m, _ in candidates([message], now, set(), 99, people)] == [1]
    for _ in range(PERSON_LIMIT):
        record_answer(people, 42, now)
    assert candidates([message], now, set(), 99, people) == []


def test_proactive_state_reads_the_old_flat_file_and_keeps_people(tmp_path):
    from modules.hermiswag_proactive import ProactiveState

    path = tmp_path / "proactive.json"
    path.write_text('{"555": [1, 2]}')
    state = ProactiveState(path)
    messages, people = state.load()
    assert messages == {"555": [1, 2]}
    assert people == {}
    state.save(messages, {"42": ["2026-11-13T10:00:00+00:00"]})
    messages, people = state.load()
    assert messages == {"555": [1, 2]}
    assert people == {"42": ["2026-11-13T10:00:00+00:00"]}


def test_confirmed_reply_reads_what_the_model_really_writes():
    from modules.hermiswag_proactive import confirmed_reply

    keys = '"confident": true, "verified_with": "web"}'
    assert confirmed_reply('{"reply": "um\ndois", ' + keys) == "um\ndois"
    assert confirmed_reply('Aqui vai: {"reply": "um", ' + keys) == "um"


def test_one_pass_respects_the_per_person_limit():
    from datetime import datetime, timedelta, timezone

    from modules.hermiswag_proactive import candidates

    now = datetime.now(timezone.utc)
    messages = []
    for index in range(3):
        message = MagicMock(id=index, webhook_id=None, mentions=[], reference=None)
        message.content = "como faço isto agora?"
        message.created_at = now - timedelta(minutes=10)
        message.author.bot = False
        message.author.id = 7
        messages.append(message)
    people = {"7": [now.isoformat()] * 2}
    assert len(candidates(messages, now, set(), 1, people)) == 1

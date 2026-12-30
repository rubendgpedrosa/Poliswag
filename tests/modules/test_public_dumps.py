"""The public CSV dumps: the row cap and what the caption says about it."""

import time
from types import SimpleNamespace

import pytest

from modules import public_dumps, scan_areas
from modules.public_dumps import PublicDumps


@pytest.fixture
def _one_area():
    scan_areas.install(
        [{"area_key": "leiria", "label": "Leiria", "sort_order": 1, "active": 1}],
        {"leiria": {"path": [[39.7, -8.9], [39.7, -8.7], [39.8, -8.7], [39.8, -8.9]]}},
    )
    yield
    scan_areas.reset()


def _dumps(normal, ar):
    queries = []

    async def get(sql, params=None):
        queries.append(sql)
        count = ar if "alternative_quest_expiry" in sql else normal
        return [
            {
                "name": f"s{i:05d}",
                "lat": 39.75,
                "lon": -8.8,
                "reward_type": 3,
                "pokemon_id": 0,
                "amount": 500,
                "expiry": time.time() + 999,
            }
            for i in range(count)
        ]

    db = SimpleNamespace(get_data_from_database=get)
    return PublicDumps(db, SimpleNamespace(_display=lambda _: None)), queries


@pytest.mark.usefixtures("_one_area")
@pytest.mark.parametrize(
    "normal, ar, kept_normal, kept_ar",
    [(8, 8, 5, 5), (20, 2, 8, 2), (2, 20, 2, 8), (20, 0, 10, 0)],
)
async def test_cut_quests_keep_both_kinds_and_say_so(
    monkeypatch, normal, ar, kept_normal, kept_ar
):
    monkeypatch.setattr(public_dumps, "MAX_ROWS", 10)
    dumps, _ = _dumps(normal, ar)

    _, data, count, caption = await dumps.build("quests")

    text = data.decode("utf-8-sig")
    assert (text.count(",não,"), text.count(",sim,")) == (kept_normal, kept_ar)
    assert count == 10
    assert f"no máximo 10 das {normal + ar} linhas" in caption
    assert "Pede uma área" in caption


@pytest.mark.usefixtures("_one_area")
async def test_a_full_list_has_no_warning(monkeypatch):
    monkeypatch.setattr(public_dumps, "MAX_ROWS", 10)
    dumps, _ = _dumps(5, 5)
    _, _, count, caption = await dumps.build("quests")
    assert count == 10
    assert "incompleta" not in caption


@pytest.mark.usefixtures("_one_area")
@pytest.mark.parametrize("kind", ["pokestops", "gyms"])
async def test_the_fence_filter_sees_every_row_of_the_box(monkeypatch, kind):
    monkeypatch.setattr(public_dumps, "MAX_ROWS", 10)
    dumps, queries = _dumps(30, 0)
    _, _, count, caption = await dumps.build(kind, "leiria")
    assert count == 10
    assert "das 30 linhas" in caption
    assert "Pede uma área" not in caption
    assert all("LIMIT" not in sql for sql in queries)


def test_dump_requests_pick_a_kind_and_an_area():
    from modules.public_dumps import dump_request

    assert dump_request("Dá-me a lista de Pokéstops de Leiria") == (
        "pokestops",
        "leiria",
    )
    assert dump_request("exporta as quests todas") == ("quests", None)
    assert dump_request("lista de max battles na Marinha Grande") == (
        "maxbattles",
        "marinha",
    )
    assert dump_request("onde fica o gym da sé?") is None
    assert dump_request("lista de compras") is None

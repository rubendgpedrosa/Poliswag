"""Tests for modules.raid_views and modules.raid_banner."""

import io
import json

import discord
from PIL import Image

from modules import raid_views
from modules.raid_banner import draw_banner
from modules.raid_board import Group
from tests.raid_data import NOW, egg, raid


def _group(thread=1, found=None, people=None, **changes):
    return Group(
        thread=thread,
        raid=found or raid(),
        start=changes.pop("start", NOW + 720),
        people={"10": "go"} if people is None else people,
        **changes,
    )


def _text(view):
    return "\n".join(
        item.content
        for item in view.walk_children()
        if isinstance(item, discord.ui.TextDisplay)
    )


def _buttons(view):
    found = {}
    for item in view.walk_children():
        if isinstance(item, discord.ui.Button):
            found[item.label] = item.custom_id or item.url
        accessory = getattr(item, "accessory", None)
        if isinstance(accessory, discord.ui.Button):
            found[accessory.label] = accessory.custom_id
    return found


def _selects(view):
    return [i for i in view.walk_children() if isinstance(i, discord.ui.Select)]


def _board(groups=(), raids=(), **options):
    return raid_views.board_view(
        "leiria", "Leiria", list(groups), list(raids), NOW, {}, **options
    )


class TestBoard:
    def test_bosses_eggs_and_a_group(self):
        view = _board([_group(7)], [raid(), raid("b"), egg()])
        assert _buttons(view) == {
            "Entrar": "raid:join:7",
            "Thundurus (Therian)  2": "raid:boss:leiria:5-642-143-0-0",
            "Ovos 5★  1": "raid:boss:leiria:5-0",
        }
        assert "**Thundurus (Therian)** · Skatepark" in _text(view)
        assert f"começa às <t:{NOW + 720}:t> · 1 vai" in _text(view)
        assert "Abrir outro grupo" in _text(view)

    def test_without_groups(self):
        text = _text(_board(raids=[raid()]))
        assert "Grupos abertos" not in text
        assert "Abrir um grupo" in text

    def test_people_who_only_wrote_in_the_chat(self):
        both = _group(1, chat=["10", "11", "12"])
        only = _group(2, people={}, chat=["11"])
        text = _text(_board([both, only]))
        assert "· 1 vai · mais 2 no chat" in text
        assert f"<t:{NOW + 720}:t> · 1 no chat" in text

    def test_a_started_group(self):
        assert "começou às" in _text(_board([_group(start=NOW - 60)]))

    def test_nothing_on(self):
        view = _board(banner=False)
        assert "Agora não há raids" in _text(view)
        assert "## Raids · Leiria" in _text(view)
        assert _buttons(view) == {}

    def test_the_fullest_board_fits_in_one_message(self):
        groups = [
            _group(n, people={str(p): "go" for p in range(n)}) for n in range(1, 9)
        ]
        raids = [raid(f"g{n}", pokemon_id=n, name=f"Boss {n}") for n in range(1, 30)]
        view = _board(groups, raids)
        assert view.total_children_count <= 40
        assert view.content_length() <= 4000
        assert "E mais 3" in _text(view)

    def test_names_cannot_write_markdown(self):
        text = _text(_board([_group(found=raid(gym="*Fonte* _nova_"))]))
        assert r"\*Fonte\* \_nova\_" in text


class TestPicker:
    def test_a_gym_with_a_group_says_how_many_go(self):
        (view,) = raid_views.picker_views(
            "leiria", [raid(), raid("b", gym="Sé")], [_group()]
        )
        (select,) = _selects(view)
        assert select.custom_id == "raid:gym:leiria:0"
        assert [(o.label, o.value) for o in select.options] == [
            ("Skatepark", f"gym1.16:{NOW - 600}"),
            ("Sé", f"b:{NOW - 600}"),
        ]
        assert select.options[0].description == "até às 14:48 · 1 vai"
        assert select.options[1].description == "até às 14:48"
        assert "2 Gyms agora" in _text(view)

    def test_an_egg_says_when_it_opens(self):
        (view,) = raid_views.picker_views("leiria", [egg()], [])
        assert _selects(view)[0].options[0].description == "abre às 14:43"

    def test_a_raid_hour_uses_several_lists_in_order_of_name(self):
        raids = [raid(f"g{n:03}", gym=f"Gym {n:03}") for n in reversed(range(130))]
        views = raid_views.picker_views("leiria", raids, [])
        assert [[len(s.options) for s in _selects(v)] for v in views] == [
            [25, 25, 25],
            [25, 25, 5],
        ]
        lists = [s for v in views for s in _selects(v)]
        assert len({s.custom_id for s in lists}) == 6
        assert lists[0].placeholder == "Gym 000 a Gym 024"
        names = [o.label for s in lists for o in s.options]
        assert names == [f"Gym {n:03}" for n in range(130)]

    def test_a_raid_hour_stays_under_discords_message_size(self):
        # 7,950 characters passed and 8,900 did not (2026-12-29).
        raids = [
            egg(f"{n:032x}.16", gym=f"{n:03} " + "Ç" * 124, name="Ovo 5★")
            for n in range(75)
        ]
        groups = [
            _group(n, found, people={str(p): "go" for p in range(20)})
            for n, found in enumerate(raids)
        ]
        (view,) = raid_views.picker_views("leiria", raids, groups)
        size = sum(
            len(o.label) + len(o.value) + len(o.description)
            for s in _selects(view)
            for o in s.options
        )
        assert size <= 7950

    def test_long_names_fit_discords_limits(self):
        (view,) = raid_views.picker_views("leiria", [raid(gym="Ç" * 128)], [])
        assert len(_selects(view)[0].options[0].label) == 100


class TestNext:
    def test_the_nearest_first_with_the_distance(self):
        far = raid("far", gym="Longe", lat=39.77)
        near = raid("near", gym="Perto", lat=39.745)
        view = raid_views.next_view(_group(5), [far, near])
        (select,) = _selects(view)
        assert select.custom_id == "raid:move:5:0"
        assert [o.label for o in select.options] == ["Perto", "Longe"]
        assert select.options[0].description.endswith("até às 14:48 · 110 m")
        assert select.options[1].description.endswith("2,9 km")

    def test_a_raid_hour_shows_the_nearest_25(self):
        raids = [raid(f"g{n}", lat=39.744 + n / 1000) for n in range(1, 60)]
        (select,) = _selects(raid_views.next_view(_group(), raids))
        assert len(select.options) == 25
        assert select.options[0].value.startswith("g1:")


class TestCard:
    def test_an_open_raid(self):
        people = {"1": "go", "2": "go", "3": "remote"}
        view = raid_views.group_view(_group(5, people=people), NOW, NOW + 3900)
        assert "**3 vão**: 2 no local, 1 remoto." in _text(view)
        assert "Começamos às" in _text(view)
        assert _buttons(view) == {
            "Vou": "raid:go:5",
            "Remoto": "raid:remote:5",
            "Sair": "raid:leave:5",
            "Mudar hora": "raid:time:5",
            "Próxima raid": "raid:next:5",
            "Mapa": "https://pogoleiria.pt/mapa/gym/gym1.16?o=grupo-raid",
        }

    def test_an_egg_says_when_it_opens(self):
        text = _text(raid_views.group_view(_group(found=egg()), NOW, NOW))
        assert "O ovo abre às" in text

    def test_after_the_raid_only_the_next_one_is_left(self):
        found = raid(end=NOW)
        view = raid_views.group_view(_group(5, found), NOW, NOW + 1800)
        assert "já acabou" in _text(view)
        assert list(_buttons(view)) == ["Próxima raid", "Mapa"]

    def test_only_remote_people_and_nobody(self):
        only = raid_views.group_view(_group(people={"1": "remote"}), NOW, NOW)
        assert "**1 vai**: 1 remoto." in _text(only)
        nobody = raid_views.group_view(_group(people={}), NOW, NOW)
        assert "Ainda ninguém confirmou." in _text(nobody)

    def test_the_tier_is_not_said_twice(self):
        shadow = raid(level=15, name="Shadow Dialga")
        text = _text(raid_views.group_view(_group(found=shadow), NOW, NOW))
        assert "Shadow Dialga" in text and "Shadow 5★" not in text


def test_the_answer_to_where_are_you():
    later = _group(2, raid(gym="Sé"), start=NOW + 900, people={"1": "go", "2": "go"})
    assert raid_views.groups_text([later, _group(1)]) == (
        "Grupos de raids abertos agora:\n"
        f"- **Thundurus (Therian)** em Skatepark, Leiria · às <t:{NOW + 720}:t> · "
        "1 vai · <#1>\n"
        f"- **Thundurus (Therian)** em Sé, Leiria · às <t:{NOW + 900}:t> · "
        "2 vão · <#2>"
    )


def test_every_view_can_be_sent_as_json():
    for view in (_board([_group()], [raid()]), raid_views.note("olá")):
        json.dumps(view.to_components())


def _sprite(size, colour="red"):
    out = io.BytesIO()
    Image.new("RGBA", size, colour).save(out, "PNG")
    return out.getvalue()


def test_the_banner_takes_any_number_of_bosses():
    for count in (0, 1, 5, 9):
        png = draw_banner("Raids · Leiria", "Mega", [_sprite((512, 300))] * count)
        with Image.open(io.BytesIO(png)) as image:
            assert image.size == (1100, 560 if count else 230)


def test_the_banner_survives_an_empty_drawing():
    assert draw_banner("Raids", "Mega", [_sprite((128, 128), (0, 0, 0, 0))])

"""What the raid board shows: the zone's message, the Gym list and the card of
a group. Data in, a discord LayoutView out.

The buttons carry everything in their custom_id (`raid:<action>:…`) and
cogs/raids.py answers them, so they still work after a restart.
"""

import discord
from discord import ui

from modules import raid_feed, scan_areas

BANNER = "raids.png"
MAP_URL = "https://pogoleiria.pt/mapa/gym/{}?o=grupo-raid"

# A message holds 40 components. The board needs, at most: container, banner,
# title, 5 groups x 3, separator, text, 3 rows and 15 buttons.
MAX_GROUPS = 5
MAX_BOSSES = 15
_ROW = 5
_OPTIONS = 25  # Discord's limit for one list
# Discord also refuses a message whose lists hold about 8,000 characters
# (413, measured on 2026-12-29). Three lists with names of 36 stay under it.
_LISTS = 3
_LISTED_NAME = 36

_escape = discord.utils.escape_markdown


def _cut(text, limit):
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _at(timestamp):
    return f"<t:{int(timestamp)}:t>"


def going(people) -> str:
    """'6 vão', '1 vai'."""
    return "1 vai" if len(people) == 1 else f"{len(people)} vão"


def inside(group) -> str:
    """'2 vão', '2 vão · mais 1 no chat', or '1 no chat' if nobody confirmed."""
    others = len(group.unconfirmed)
    if not others:
        return going(group.people)
    if not group.people:
        return f"{others} no chat"
    return f"{going(group.people)} · mais {others} no chat"


def _people(people) -> str:
    if not people:
        return "Ainda ninguém confirmou."
    remote = sum(1 for how in people.values() if how == "remote")
    local = len(people) - remote
    parts = [f"{local} no local"] if local else []
    parts += [f"{remote} remoto" if remote == 1 else f"{remote} remotos"] * (remote > 0)
    return f"**{going(people)}**: {', '.join(parts)}."


def _starts(group, now) -> str:
    verb = "começa" if group.start > now else "começou"
    return f"{verb} às {_at(group.start)}"


def groups_text(groups) -> str:
    """The answer to "onde andam?": the open groups, without names of people."""
    lines = [
        f"- **{_escape(group.raid.name)}** em {_escape(group.raid.gym)}, "
        f"{scan_areas.label(group.raid.area)} · às {_at(group.start)} · "
        f"{inside(group)} · <#{group.thread}>"
        for group in sorted(groups, key=lambda g: g.start)[:MAX_GROUPS]
    ]
    return "\n".join(["Grupos de raids abertos agora:", *lines])


def _view(*items) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    for item in items:
        view.add_item(item)
    return view


def note(text) -> ui.LayoutView:
    """One line of text, in place of a view already shown."""
    return _view(ui.TextDisplay(text))


def _button(label, action, style=discord.ButtonStyle.secondary, emoji=None):
    return ui.Button(
        label=_cut(label, 80), custom_id=f"raid:{action}", style=style, emoji=emoji
    )


def board_view(area, label, groups, raids, now, emojis, banner=True):
    """The message of one zone. `groups` (the open ones) and `raids` are the
    zone's own."""
    box = ui.Container()
    if banner:
        box.add_item(
            ui.MediaGallery(
                discord.MediaGalleryItem(
                    f"attachment://{BANNER}", description=f"Raids: {label}"
                )
            )
        )
    else:
        box.add_item(ui.TextDisplay(f"## Raids · {label}"))
    groups = sorted(groups, key=lambda g: g.start)
    bosses = raid_feed.by_boss(raids)
    if groups:
        more = len(groups) - MAX_GROUPS
        title = "### Grupos abertos"
        if more > 0:
            title += f"\nE mais {more}: escolhe o boss para os veres."
        box.add_item(ui.TextDisplay(title))
        for group in groups[:MAX_GROUPS]:
            box.add_item(
                ui.Section(
                    f"**{_escape(group.raid.name)}** · {_escape(group.raid.gym)}\n"
                    f"{_starts(group, now)} · {inside(group)}",
                    accessory=_button(
                        "Entrar", f"join:{group.thread}", discord.ButtonStyle.success
                    ),
                )
            )
        if bosses:
            box.add_item(ui.Separator())
    if bosses:
        box.add_item(
            ui.TextDisplay(
                f"### Abrir {'outro' if groups else 'um'} grupo\n"
                "Escolhe o boss. O número é o de Gyms."
            )
        )
        shown = bosses[:MAX_BOSSES]
        for start in range(0, len(shown), _ROW):
            row = ui.ActionRow()
            for raid, count in shown[start : start + _ROW]:
                name = raid.name.replace("Ovo", "Ovos", 1) if raid.egg else raid.name
                row.add_item(
                    _button(
                        f"{_cut(name, 74)}  {count}",
                        f"boss:{area}:{raid.boss}",
                        emoji=emojis.get(raid.boss),
                    )
                )
            box.add_item(row)
    elif not groups:
        box.add_item(
            ui.TextDisplay(
                "Agora não há raids 5★, Mega ou Shadow 5★. "
                "Esta mensagem atualiza-se sozinha."
            )
        )
    return _view(box)


def _when(raid) -> str:
    if raid.egg:
        return f"abre às {raid_feed.clock(raid.battle)}"
    return f"até às {raid_feed.clock(raid.end)}"


def _lists(raids, action, describe):
    """One list for each 25 Gyms. More than one list goes by name, so a Gym is
    easy to find on a Raid Hour."""
    split = len(raids) > _OPTIONS
    if split:
        raids = sorted(raids, key=lambda raid: raid.gym.casefold())
    rows = []
    for index, start in enumerate(range(0, len(raids), _OPTIONS)):
        part = raids[start : start + _OPTIONS]
        hint = "Escolhe o Gym"
        if split:
            hint = f"{_cut(part[0].gym, 40)} a {_cut(part[-1].gym, 40)}"
        select = ui.Select(custom_id=f"raid:{action}:{index}", placeholder=hint)
        for raid in part:
            select.add_option(
                label=_cut(raid.gym, _LISTED_NAME if split else 100),
                value=raid.key,
                description=_cut(describe(raid), 100),
            )
        rows.append(ui.ActionRow(select))
    return rows


def picker_views(area, raids, groups):
    """The Gyms of one boss, for the person who pressed it. One message, and
    more only when a Raid Hour gives a boss more than 75 Gyms."""
    taken = {group.raid.key: group for group in groups}
    first = raids[0]

    def describe(raid):
        text = _when(raid)
        if raid.key in taken:
            text += f" · {inside(taken[raid.key])}"
        return text

    gyms = "1 Gym" if len(raids) == 1 else f"{len(raids)} Gyms"
    rows = _lists(raids, f"gym:{area}", describe)
    views = [
        _view(
            ui.Container(
                ui.Section(
                    f"## {_escape(first.name)}\n{gyms} agora\n\n"
                    "Em que Gym? Se já houver um grupo, entras nele. "
                    "Se não, abres um.",
                    accessory=ui.Thumbnail(raid_feed.art_url(first)),
                ),
                *rows[:_LISTS],
            )
        )
    ]
    for start in range(_LISTS, len(rows), _LISTS):
        views.append(_view(ui.Container(*rows[start : start + _LISTS])))
    return views


def next_view(group, raids):
    """The nearest other raids, for a group that moves on."""

    def describe(raid):
        metres = raid_feed.distance(group.raid, raid)
        far = (
            f"{metres / 1000:.1f} km".replace(".", ",")
            if metres >= 1000
            else f"{round(metres, -1):.0f} m"
        )
        return f"{raid.name} · {_when(raid)} · {far}"

    nearest = sorted(raids, key=lambda raid: raid_feed.distance(group.raid, raid))
    return _view(
        ui.Container(
            ui.TextDisplay(
                "## Próxima raid\nO grupo e o chat passam para o Gym que "
                "escolheres. Os mais perto estão primeiro."
            ),
            *_lists(nearest[:_OPTIONS], f"move:{group.thread}", describe),
        )
    )


def group_view(group, now, closes):
    """The card on top of a group's chat."""
    raid = group.raid
    over = raid.end <= now
    if over:
        text = (
            "**Esta raid já acabou.** Carrega em **Próxima raid** para continuar "
            f"com o mesmo grupo. Este chat fecha às {_at(closes)}."
        )
    else:
        verb = "Começamos" if group.start > now else "Começámos"
        opens = f" O ovo abre às {_at(raid.battle)}." if raid.egg else ""
        text = (
            f"**{verb} às {_at(group.start)}.**{opens} "
            f"A raid acaba às {_at(raid.end)}.\n{_people(group.people)}"
        )
    boss = _escape(raid.name)
    # "Mega Glalie" and "Shadow Dialga" already say their tier.
    if raid.tier.split()[0] not in raid.name:
        boss += f" · {raid.tier}"
    thread = group.thread
    rows = []
    if not over:
        rows.append(
            ui.ActionRow(
                _button("Vou", f"go:{thread}", discord.ButtonStyle.success),
                _button("Remoto", f"remote:{thread}"),
                _button("Sair", f"leave:{thread}"),
            )
        )
    last = ui.ActionRow()
    if not over:
        last.add_item(_button("Mudar hora", f"time:{thread}"))
    last.add_item(_button("Próxima raid", f"next:{thread}"))
    last.add_item(ui.Button(label="Mapa", url=MAP_URL.format(raid.gym_id)))
    return _view(
        ui.Container(
            ui.Section(
                f"## {_escape(raid.gym)}\n{boss}",
                accessory=ui.Thumbnail(raid_feed.art_url(raid)),
            ),
            ui.TextDisplay(text),
            *rows,
            last,
        )
    )

# Raid board and raid groups

Read this before you change `modules/raid_*.py` or `cogs/raids.py`.

## What it is

Each zone in `RAID_BOARD_CHANNELS` has its own channel, in the category of that zone. The channel holds one message. The bot edits the message and does not send new ones, so the channel makes no noise.

1. A member presses a boss (or the eggs of a tier) on the board.
2. The bot shows that member the list of Gyms. Nobody else sees the list.
3. The member selects a Gym. The bot opens a thread for that raid, or adds the member to the thread that exists.

A thread exists only after a member opens it. The board shows the open groups with a button **Entrar**.

## Files

| File | Job |
|---|---|
| `modules/raid_feed.py` | Reads the raids from Golbat. Names, tiers, art, suggested start time. |
| `modules/raid_views.py` | The messages: the board, the Gym lists, the card of a group. |
| `modules/raid_banner.py` | The picture on top of the board. |
| `modules/raid_board.py` | The scheduler step, the groups and their threads, the state file. |
| `cogs/raids.py` | The buttons, the answer to "onde andam?", the removal of system lines. |

## Rules

- **Tiers.** The board shows only the tiers that need a group: 5★, Mega, Primal, Ultra Beast, Elite, Super Mega and Shadow 5★. The site uses the same list (`open` in its `lib/game-labels.ts`).
- **Time left.** A raid leaves the board five minutes before it ends.
- **One raid, one group.** The key of a raid is the Gym and the opening time. It does not change when the egg opens. A lock prevents two threads for the same raid.
- **Who is in a group.** `2 vão` counts the members who pressed a button. `mais 1 no chat` counts the members who only wrote in the thread. The bot reads the members of each thread one time in each scheduler pass. The board does not show a group that has nobody in it.
- **The group moves.** **Próxima raid** keeps the people and the thread and changes the Gym. It shows the 25 nearest raids of the same zone that have no group. A member of one zone cannot always see the chats of another zone.
- **Names of threads.** Discord takes two renames in ten minutes. A later scheduler pass does the third one. The card is always correct.
- **End.** The bot archives and locks the thread 30 minutes after the raid ends.
- **No mentions.** The bot sends every message with `AllowedMentions.none()`.
- **Buttons.** Each `custom_id` is `raid:<action>:…`, and `cogs/raids.py` answers it from the text alone. Old messages work after a restart. If you rename an action, the buttons that are already in Discord stop.

## Limits of Discord

- A message holds 40 components. The board shows 5 groups and 15 bosses at most.
- A list holds 25 options. A boss with more Gyms gets more lists, in order of name (a Raid Hour).
- Discord refuses a message when its lists hold about 8,000 characters (error 413, measured on 2026-12-29). For this reason a message has three lists at most, and long names are cut. The bot sends a second private message for more than 75 Gyms.

## "Onde andam?"

A member asks "onde andam?" or "alguém a fazer raids?" in convívio. The bot answers with the open groups of all zones and a link to each chat, without names of people. It answers one time in 30 minutes, and only if a group is open.

## State

`state/raid-board.json` holds the ids of the board's messages and the groups. If a moderator deletes a board message, the next pass sends it again. If a moderator deletes a thread, its group ends.

The boss icons on the buttons are emojis of the Discord application (`raid_<art name>`). The bot makes one for each new boss. If the art does not load, the bot tries again after 30 minutes. The picture on top of the board follows the same rule.

## Turn it on

1. Make the channel `<zone>-raids` in the category of the zone. Do not let the members see it yet.
2. Add `<area key>:<channel id>` to `RAID_BOARD_CHANNELS` in `.env`. Put a comma between two zones.
3. Start the bot again with `make deploy`.
4. When the board is there, let the role of the zone see the channel and write in threads. Do not let the role write in the channel or make threads.

To turn off one zone, remove it from `RAID_BOARD_CHANNELS`, deploy, and delete its channel.

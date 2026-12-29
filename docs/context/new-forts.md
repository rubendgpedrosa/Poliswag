# New Pokéstops and Gyms (`modules/fort_watcher.py`)

The bot posts a message when the scanner finds a new Pokéstop or a new Gym. It also posts when a
Pokéstop becomes a Gym. The channel is `NEW_FORTS_CHANNEL_ID`. The value `0` (default) turns the
feature off. The scheduler runs `FortWatcher.tick()` every five minutes (step `new_forts`, loop
**chores**).

## What is a new place

The watcher reads `pokestop` and `gym` in the Golbat database. A place is new when its
`first_seen_timestamp` is after the watermark.

- The place must be enabled, not deleted, and in an active zone or at most 500 m from one
  (`scan_areas.area_near`). The scanner also finds places outside a fence. The message gives such a
  place the closest zone. The watcher ignores places that are farther away.
- A Gym with an old `pokestop` row of the same id is a Pokéstop that became a Gym.
- A Pokéstop with a `gym` row of the same id is not a new place. The watcher ignores it.

## When the bot posts

1. The watcher collects all the new places. It waits until the newest one is 15 minutes old,
   because a game sync shows its places over several minutes.
2. It posts one to five places as one public message. Each place has its own image and a map button.
   The image has the photo, the name and the zone. It is the panel of the event posts
   (`ImageGenerator.generate_stat_board`). The message mentions nobody.
3. It asks the moderators first when there are more than five places. A larger scan zone also gives
   new places: 113 places in one zone on 2026-11-21.

If the bot cannot draw one of the images, it posts the same places as a card without drawn images.

A place without a name waits. The watcher posts it when the name arrives. After 24 hours without a
name, the watcher drops the place and writes a log line. Places without a name count for the limit
of five.

## The question to the moderators

The message in `MOD_CHANNEL` shows the number of places in each zone. It has two buttons. Only
moderators can use them.

- **Publicar** reads the places again and posts them. It leaves out the places that are gone or
  have no name. Up to six places are shown one by one. More than six places become one summary with
  the numbers for each zone, because a Discord message holds at most 40 components.
- **Ignorar** posts nothing.

Each question keeps its own places. Places that arrive later are a new batch with the same rules.
A second press, or a press on an old message, changes nothing. The buttons work after a restart
(`FortReviewView`, registered in `main.py`).

## State

The state is in `state/new-forts.json`:

| Key | Content |
|---|---|
| `watermark` | The watcher does not read places that were first seen before this time. It stays 24 hours behind, and it never passes a place that waits. |
| `handled` | The places after the watermark that are done: id and first-seen time. |
| `reviews` | The open questions: moderator message id and its places. |

The first run sets the watermark to the current time and posts nothing. A failure in Discord or in
the database leaves the places for the next run. The state is written after Discord accepts the
message, so a crash between the two can repeat one message.

If the feature was off for a long time, delete the file before you turn the feature on. If you do
not, the bot treats all the places since then as new.

"""Who Poliswag still answers once the channel is gone.

Every command here was written for the server. The public ones lean on
the channel they live in to decide their audience; the admin ones check
an author id, which a DM satisfies exactly as well as the mod channel
does. Neither is a gate on DMs, so without this a stranger who opens one
gets `!questleiria` and `!accounts` for free.

Commands that !help lists for everyone (modules.help_command.audience) run in
a DM for server members. Mod and owner commands stay with mods and the owner.

The Pokédex cog (cogs/pokedex.py) is the exception, and a deliberate one:
`!pokedex` (alias `!trades`, `!trocas`) and `!resumo` are advertised as DM
commands and carry their own membership check.

The Shiny cog (cogs/shiny.py) is exempt the same way: `!shiny` takes a friend
code in a DM and checks membership itself.

The Support cog (cogs/support.py) is exempt because `!mbway` is only ever
meant to hand the owner's payment details to one person, and a DM is the only
place that asks for it: in a channel it deletes the command and DMs anyway.
"""

from modules.config import Config
from modules.help_command import audience
from modules.membership import is_member

# Cog qualified names. The cog was "Trades" until 2026-09-24; a rename that
# forgets this set silently drops members' DM logins (a test pins it).
DM_EXEMPT_COGS = frozenset({"Pokedex", "Shiny", "Support"})


def may_run_in_dm(ctx) -> bool:
    """Should this command run? Logs the ones it turns away.

    Answers True for anything in a guild — the policy only has an
    opinion about DMs, and each command keeps whatever gate it already
    carries either way.
    """
    if ctx.guild is not None:
        return True

    cog_name = ctx.cog.qualified_name if ctx.cog else None
    if cog_name in DM_EXEMPT_COGS:
        return True

    # A command !help lists for everyone (no owner or mod gate) is open to
    # members in a DM too, so !help and !quest<área> answer there.
    command = getattr(ctx, "command", None)
    if (
        command is not None
        and audience(ctx.cog, command) == "all"
        and is_member(ctx.bot, ctx.author.id)
    ):
        return True

    admin_ids = getattr(ctx.bot, "ADMIN_USERS_IDS", None) or []
    if ctx.author.id == Config.MY_ID or str(ctx.author.id) in admin_ids:
        return True

    ctx.bot.utility.log_to_file(
        f"[DM] @{ctx.author} ({ctx.author.id}): blocked !{ctx.invoked_with}"
    )
    return False

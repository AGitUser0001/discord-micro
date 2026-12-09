Runtime commands
================

:class:`Commands` are fixed when the code is written. :class:`RuntimeCommands` are for
commands that **people create while the bot runs**: a bot's custom commands, per-server
commands, commands that appear and disappear with a setting. You add and remove them from
running code, and one handler runs all of them.

.. code-block:: python

   from micro.discord import Context, Interaction
   from micro.discord.interactions import RuntimeCommands, option

   dynamic = RuntimeCommands(service)

   @dynamic.handler
   async def run(ctx: Context, interaction: Interaction) -> None:
     body = await lookup(interaction.guild_id, interaction.command_name)   # your own storage
     await interaction.respond(body)

   await dynamic.add("hello", "Say hello", guild_id=1234,
                     options=[option("who", "Who to greet")])
   await dynamic.remove("hello", guild_id=1234)

Adding and removing
-------------------

``add(name, description, *, guild_id, options, kind, ...)`` creates a command or changes
its definition. The other settings are a declared command's: ``default_member_permissions``,
``contexts``, ``integration_types``, ``nsfw``, ``name_localizations`` and
``description_localizations``.

* Without ``guild_id`` the command is **global**. With one it is **that guild's own**:
  another guild can have a command of the same name with its own description and options,
  and changing or removing one leaves the others alone. One handler runs them all, so use
  ``interaction.guild_id`` inside it to tell the guilds apart.
* ``options`` is a list of :func:`option` values. An option takes what a declared
  command's ``Option`` takes, under the same rules: ``option("who", "Who", kind="user",
  required=True)``, ``option("size", kind="integer", min_value=1, max_value=10)``,
  ``option("color", choices=[Choice("Red", "red"), "blue"])``,
  ``option("tag", autocomplete=True)``. The command's ``kind`` is ``CommandType.CHAT``
  (slash, the default), ``USER`` or ``MESSAGE`` (a context menu).
* ``remove(name, *, guild_id=None, kind=CommandType.CHAT)`` removes that guild's command (or
  the global one) and returns whether it existed; other guilds' commands of the name stay.
* ``await dynamic.commands()`` lists what exists: ``type:name`` for a global command and
  ``type:name#<guild id>`` for a guild's own, each with its definition and ``guild_ids``.

The handler
-----------

``@dynamic.handler`` is one ``async def f(ctx: Context, interaction)`` for every runtime command. ``interaction.command_name``
is the invoked name and ``interaction.submitted.options`` the submitted options (``{"who": "bo"}``).
``@dynamic.autocomplete`` takes ``async def f(ctx: Context, interaction, value)`` and returns choices for options
made with ``option(..., autocomplete=True)``.

How it works
------------

* Definitions are stored in the shared state table, one entry per guild (or ``global``):
  ``rtcmd.<type>.<name>.<scope>``. They **survive restarts** and are visible to every replica
  and every service with a ``RuntimeCommands``. Commands stored by an earlier version (one
  definition with a list of guilds) are still served and are split into one entry per guild
  when a service starts or the command is next added or removed.
* :class:`CommandSync` watches that table and registers a change with Discord within moments,
  re-reading and re-registering **only the guild that changed**. Unlike declared commands,
  runtime commands are applied **immediately**, not held back until every replica of a
  rollout agrees.
* Every runtime command arrives on **one** route: the router sends a command that no code
  declares there, and a ``RuntimeCommands`` replica looks up that guild's command (then the
  global one) and runs the handler, or answers that it no longer exists. Replicas do not
  watch or hold the commands, so their cost does not grow with how many exist.
* A guild's runtime command may share its name with a command declared in code globally:
  in that guild Discord shows the guild's own, and it reaches the runtime handler. Only a
  clash **in the same scope** (a global runtime command named like a declared global one,
  or a guild one named like a command declared for that guild) is skipped, with a warning;
  the declared one wins.
* ``add`` returns once the command is stored; ``CommandSync`` registers it right after.
  Discord's verdict arrives as an event: ``COMMANDS_SYNCED`` or ``COMMANDS_REFUSED`` for
  that scope (see :doc:`command-sync`). A refused scope is not sent again until it
  changes, so remove or fix the blamed command. The state is readable any time:
  ``await commands.refusal(guild_id=...)`` (what Discord refused and why) and
  ``await commands.held_until(guild_id=...)`` (when Discord's daily limit of command
  creates lets that guild's commands through again).
* This manages the *commands*. What a custom command *says* belongs in your own storage; the
  ``custom`` package (``micro pkg add builtin/custom``) is a complete example built on the
  :doc:`store`.

Reference
---------

.. api::
   micro.discord.interactions.RuntimeCommands
   micro.discord.interactions.option

Command sync
============

:class:`CommandSync` keeps Discord's application commands equal to what your services
declare. Run it once per deployment, with any number of replicas.

.. code-block:: toml

   [processes.interactions]
   components = ["micro.discord.interactions:CommandSync"]

How a command reaches Discord
-----------------------------

Every service that uses ``Commands`` **declares** its command definitions (the content-hashed
documents of :doc:`coordination`). ``CommandSync`` registers a definition only when **every
live replica that declares it agrees on the same version**:

* a rolling update never registers a half-deployed version, and a rollback never leaves a
  command that no running code handles;
* **stopping a service never unregisters its commands** (it may be restarting); retire one
  explicitly with ``micro commands forget TYPE:NAME``;
* :doc:`runtime-commands` are merged in and applied immediately.

Scopes
------

Commands are registered per **scope**: global, and each guild a command names. Each scope is
replaced with one bulk overwrite, which Discord applies atomically, and only when its hash
changes, under a cluster lock so replicas never fight. Scopes are independent, global first:
a scope Discord refuses (a guild the bot left, for example) is retried with backoff and
reported once, without holding up the others. A command counts as applied only when every
scope it belongs to succeeded.

Drift
-----

A pass trusts its own record of what it last sent, so it does not poll Discord. The
**first pass after CommandSync starts**, and ``micro commands sync``, also compare the
**global** commands with what Discord actually has and repair ones deleted or edited
elsewhere (the developer portal, another tool).

Guilds are never compared on their own: Discord lists commands one guild at a time, so
checking every guild would mean one request per guild, and a bot with runtime commands has
them in most of its guilds. Name the guilds to check when you need it::

   micro commands sync --guild 1234 --guild 5678

Tools
-----

.. code-block:: console

   micro commands list                 # converged state of every command
   micro commands sync                 # one pass now, verifying global commands
   micro commands sync --guild 1234    # ...and this guild's
   micro commands forget 1:ticket      # retire a command (TYPE:NAME, as list shows it)
   micro commands forget "3:Bot info"  # quote names with spaces

:func:`sync_commands` is the function behind a pass, if you need one inside your own code
(hold the :data:`SYNC_LOCK` lock around it). ``CommandSync.synced`` is an event set after
each successful pass, handy in tests.

Failures
--------

Scopes fail independently; the others still sync.

* **Discord refuses the commands** (a 4xx other than 429, such as ``Invalid Form Body``):
  Discord's field errors are logged named by command (``/greet options.0.name: ...``), and
  that scope is **not sent again** until its commands change: resending would be refused
  again, and Discord bans bots that keep making invalid requests. The refusal is stored
  state (``RefusedCommands``: what was blamed, and why) until the scope syncs;
  ``RuntimeCommands.refusal(guild_id=...)`` reads it. It is logged as an error
  when Discord blames a command declared in code (a bug to fix), and as info when it blames
  only runtime commands, which are made while running and so can be invalid; the
  ``COMMANDS_REFUSED`` event below is how the app learns of it. ``micro commands sync``
  prints the same report and does send it again.
* **The daily limit of command creates** (Discord's code 30034, 200 a day per scope): that
  scope is held for **24 hours**, then a timer publishes ``COMMANDS_RETRY`` and it is sent
  again. The hold is stored state (``CommandsHeld``, gone by itself when it ends);
  ``RuntimeCommands.held_until(guild_id=...)`` reads it. It is a warning when the scope has
  commands declared in code (a deploy is held back) and info when only runtime commands. The timer needs a ``Scheduler`` running in some process group
  (:doc:`scheduler`), and keeps across restarts.
* **Anything else** (Discord 5xx, still rate limited, NATS, the network): retried with
  backoff until it works.

Every pass also emits an event per scope: ``COMMANDS_SYNCED`` (with the ids Discord gave)
when a scope is registered, ``COMMANDS_REFUSED`` (Discord's status, code and message, the
commands its field errors blame, and the readable detail) when one is refused. Listen for
them to tell whoever added a runtime command what happened, or to remove a refused one:

.. code-block:: python

   from micro.discord.interactions import COMMANDS_REFUSED, CommandsRefused

   @service.listen(COMMANDS_REFUSED)
   async def refused(ctx: Context, event: CommandsRefused) -> None:
     for blamed in event.blamed:                  # "1:greet"
       kind, _, name = blamed.partition(":")
       await runtime_commands.remove(name, guild_id=None if event.scope == "global" else event.scope)

Reference
---------

.. api::
   micro.discord.interactions.CommandSync
   micro.discord.interactions.SyncFailed
   micro.discord.interactions.COMMANDS_SYNCED
   micro.discord.interactions.CommandsSynced
   micro.discord.interactions.COMMANDS_REFUSED
   micro.discord.interactions.CommandsRefused
   micro.discord.interactions.COMMANDS_RETRY
   micro.discord.interactions.CommandsRetry
   micro.discord.interactions.RefusedCommands
   micro.discord.interactions.CommandsHeld
   micro.discord.interactions.sync_commands
   micro.discord.interactions.SYNC_LOCK

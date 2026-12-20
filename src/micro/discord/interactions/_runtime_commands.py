"""Commands created while the bot runs (custom commands, per-guild commands)."""

import asyncio
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from micro import log, subjects
from micro.coordination import Table
from micro.discord.enums import CommandType, InteractionType
from micro.discord.ui import Draft

from ._commands import (
  Choice,
  ChoiceValue,
  Handler,
  Option,
  OptionSpec,
  command_settings,
  validate_command_name,
  validate_menu_name,
)
from ._context import Interaction
from ._inject import call
from ._templates import (
  Call,
  InteractionTemplate,
)

if TYPE_CHECKING:
  from micro.service import Service

PREFIX = "rtcmd."
"""Table keys of runtime commands: `rtcmd.<type>.<name>.<scope>`, the scope `global` or a
guild id, each with its own definition. (`rtcmd.<type>.<name>`, one definition with a list
of guilds, is the format before guild-local commands; it is still read and converted.)"""

GLOBAL = "global"

RUNTIME_ROUTE = "rtcmd"
"""The route of every runtime command: a command no service declares in code is routed
here, and a `RuntimeCommands` replica checks that it exists in that guild."""


HELD_PREFIX = "held.commands."
"""State keys of scopes held by Discord's daily limit of command creates:
`held.commands.<scope>`, gone by itself when the hold ends."""


class CommandsHeld(BaseModel):
  """A scope Discord's daily limit of command creates holds back: its commands are not
  sent until `until`."""

  model_config = ConfigDict(extra="ignore")

  until: datetime


REFUSED_PREFIX = "refused.commands."
"""State keys of scopes whose commands Discord refused as invalid: `refused.commands.<scope>`,
removed once that scope syncs."""


class RefusedCommands(BaseModel):
  """A scope whose commands Discord refused; they are not sent again until they change."""

  model_config = ConfigDict(extra="ignore")

  digest: str
  """The refused commands' digest: a pass skips the scope while it is unchanged."""
  blamed: list[str]
  """`<type>:<name>` of the commands Discord's field errors point at (may be empty)."""
  detail: str
  """Discord's error with each field error named by its command."""


async def refused_table(runtime: Any) -> Table[RefusedCommands]:
  return await runtime.table(subjects.STATE_BUCKET, RefusedCommands)


async def held_table(runtime: Any) -> Table[CommandsHeld]:
  return await runtime.table(subjects.STATE_BUCKET, CommandsHeld)


class _Stored(BaseModel):
  model_config = ConfigDict(extra="ignore")

  definition: dict[str, JsonValue]
  guilds: list[str] = Field(default_factory=list)
  """Only in the old format: the guilds that one definition was in."""
  everywhere: bool = False
  """Only in the old format: whether it was global too."""


_KINDS = {
  "string": 3,
  "integer": 4,
  "boolean": 5,
  "user": 6,
  "channel": 7,
  "role": 8,
  "mentionable": 9,
  "number": 10,
  "attachment": 11,
}


def option(
  name: str,
  description: str = "-",
  *,
  kind: str = "string",
  required: bool = False,
  choices: Sequence[Choice | ChoiceValue] | None = None,
  autocomplete: bool = False,
  min_value: float | None = None,
  max_value: float | None = None,
  min_length: int | None = None,
  max_length: int | None = None,
  channel_types: Sequence[int] | None = None,
  name_localizations: Mapping[str, str] | None = None,
  description_localizations: Mapping[str, str] | None = None,
) -> dict[str, JsonValue]:
  """A command option for `RuntimeCommands.add`: `option("word", kind="string")`.

  `kind` is one of string, integer, boolean, user, channel, role, mentionable,
  number, attachment. The rest is what a declared command's `Option` takes, under the
  same rules: `autocomplete=True` (answered by `@dynamic.autocomplete`) for a string,
  integer or number with no `choices`; `min_value`/`max_value` for numbers;
  `min_length`/`max_length` for strings; `channel_types` for channels.
  """
  if kind not in _KINDS:
    raise ValueError(f"Unknown option kind {kind!r}.")
  if autocomplete and kind not in ("string", "integer", "number"):
    raise ValueError("Only string, integer, and number options support autocomplete.")
  if autocomplete and choices:
    raise ValueError("An option has choices or autocomplete, not both.")
  if (min_value is not None or max_value is not None) and kind not in (
    "integer",
    "number",
  ):
    raise ValueError("min_value and max_value are for integer and number options.")
  if (min_length is not None or max_length is not None) and kind != "string":
    raise ValueError("min_length and max_length are for string options.")
  if channel_types and kind != "channel":
    raise ValueError("channel_types is for channel options.")
  return OptionSpec(
    validate_command_name(name),
    name,
    None,
    _KINDS[kind],
    required,
    Option(
      description,
      choices=choices,
      min_value=min_value,
      max_value=max_value,
      min_length=min_length,
      max_length=max_length,
      channel_types=channel_types,
      name_localizations=name_localizations,
      description_localizations=description_localizations,
    ),
    autocomplete=autocomplete,
  ).to_dict()


def table_key(kind: int, name: str, scope: str) -> str:
  return f"{PREFIX}{kind}.{name}.{scope}"


def scope_of(guild_id: int | str | None) -> str:
  return GLOBAL if guild_id is None else str(guild_id)


def parse_key(key: str) -> tuple[int, str, str | None]:
  """(type, name, scope) of a table key; the scope is None for the old format."""
  kind, name, *scope = key.removeprefix(PREFIX).split(".")
  return int(kind), name, scope[0] if scope else None


def _scopes(scope: str | None, stored: _Stored) -> list[str]:
  """The scopes one table entry defines: its own, or (old format) its guild list."""
  if scope is not None:
    return [scope]
  return [GLOBAL] * stored.everywhere + list(stored.guilds)


async def runtime_table(runtime: Any) -> Table[_Stored]:
  return await runtime.table(subjects.STATE_BUCKET, _Stored)


async def runtime_definitions(
  runtime: Any, scope: str | None = None
) -> dict[str, dict[str, JsonValue]]:
  """Runtime commands as sync definitions: `type:name` for a global one and
  `type:name#<guild id>` for a guild's own, each with its `guild_ids`. With `scope`
  (`global` or a guild id), only that scope's, read without reading the others."""
  table = await runtime_table(runtime)
  if scope is None:
    entries = await table.items(PREFIX + ">")
  else:  # the scope's own entries, and any still in the old format
    entries = {
      **await table.items(f"{PREFIX}*.*.{scope}"),
      **await table.items(f"{PREFIX}*.*"),
    }
  definitions: dict[str, dict[str, JsonValue]] = {}
  for key, entry in entries.items():
    kind, name, stored_scope = parse_key(key)
    for each in _scopes(stored_scope, entry.value):
      if scope is not None and each != scope:
        continue
      guilds: list[JsonValue] = [] if each == GLOBAL else [each]
      label = f"{kind}:{name}" if each == GLOBAL else f"{kind}:{name}#{each}"
      definitions.setdefault(label, {**entry.value.definition, "guild_ids": guilds})
  return definitions


async def convert_old(table: Table[_Stored], kind: int, name: str) -> None:
  """Split a command stored in the old format (one definition, a list of guilds) into one
  entry per scope; nothing to do if it is not there."""
  old = f"{PREFIX}{kind}.{name}"
  current = await table.get(old)
  if current is None:
    return
  for scope in _scopes(None, current.value):
    await table.create(  # an entry already written in the new format wins
      table_key(kind, name, scope), _Stored(definition=current.value.definition)
    )
  await table.delete(old, revision=current.revision)


class RuntimeCommands(InteractionTemplate):
  """Commands that are created, changed, and removed while the bot runs.

      dynamic = RuntimeCommands(service)

      @dynamic.handler
      async def run(ctx: Context, interaction: Interaction) -> None:
        await interaction.respond(
          await lookup(interaction.guild_id, interaction.command_name)
        )

      await dynamic.add("hello", "Say hello", guild_id=1234)
      await dynamic.remove("hello", guild_id=1234)

  Commands are stored (they survive restarts and are shared by every replica
  and service using the same names), registered with Discord by `CommandSync`
  within moments, and every one runs the single `handler`. A command added to a
  guild is that guild's own: another guild can have the same name with another
  description and options, and changing or removing one leaves the others alone.
  Tell them apart in the handler with `interaction.guild_id`. Names must differ
  from commands declared in code (the declared one wins).
  """

  def __init__(self, service: Service) -> None:
    super().__init__(service)
    self._handler: Handler | None = None
    self._autocomplete: Handler | None = None
    self._table: Table[_Stored] | None = None

  def handler[**P](self, function: Handler[P]) -> Handler[P]:
    """The function that runs any runtime command: `async def f(ctx, interaction)`."""
    if not asyncio.iscoroutinefunction(function):
      raise TypeError("Interaction handlers must be async functions.")
    self._handler = function
    return function

  def autocomplete[**P](self, function: Handler[P]) -> Handler[P]:
    """Suggestions for options made with `autocomplete=True`: `async def f(ctx, interaction, value)`."""
    self._autocomplete = function
    return function

  # Managing commands (any service may call these) ------------------------------

  async def add(
    self,
    name: str,
    description: str = "-",
    *,
    guild_id: int | str | None = None,
    options: Sequence[Mapping[str, JsonValue]] = (),
    kind: CommandType = CommandType.CHAT,
    default_member_permissions: int | None = None,
    contexts: Sequence[int] | None = None,
    integration_types: Sequence[int] | None = None,
    nsfw: bool = False,
    name_localizations: Mapping[str, str] | None = None,
    description_localizations: Mapping[str, str] | None = None,
  ) -> None:
    """Create a command, or change its definition, in one guild (or globally); other
    guilds' commands of the same name are not touched.

    Registered with Discord by `CommandSync`; use `option()` to describe options. The
    settings are those of a declared command (`Commands.slash`).
    """
    definition: dict[str, JsonValue] = {
      "type": kind,
      "name": (
        validate_command_name(name)
        if kind == CommandType.CHAT
        else validate_menu_name(name)
      ),
      "nsfw": nsfw,
    }
    if kind == CommandType.CHAT:
      definition["description"] = description
      definition["options"] = [dict(item) for item in options]
    command_settings(
      definition,
      default_member_permissions=default_member_permissions,
      contexts=contexts,
      integration_types=integration_types,
      name_localizations=name_localizations,
      description_localizations=description_localizations,
    )
    table = await self._storage()
    await convert_old(table, kind, name)
    await table.put(
      table_key(kind, name, scope_of(guild_id)), _Stored(definition=definition)
    )

  async def remove(
    self,
    name: str,
    *,
    guild_id: int | str | None = None,
    kind: CommandType = CommandType.CHAT,
  ) -> bool:
    """Remove a guild's command (or the global one) of this name; True if it existed.
    Other guilds' commands of the same name stay."""
    table = await self._storage()
    await convert_old(table, kind, name)
    key = table_key(kind, name, scope_of(guild_id))
    current = await table.get(key)
    return current is not None and await table.delete(key, revision=current.revision)

  async def held_until(self, *, guild_id: int | str | None = None) -> datetime | None:
    """When a guild's (or the global) commands may be sent again, if Discord's daily limit
    of command creates is holding them back; None if nothing holds them. Commands added
    meanwhile are stored and sent then."""
    held = await (await held_table(self.service.runtime)).get(
      HELD_PREFIX + scope_of(guild_id)
    )
    if held is None or held.value.until <= datetime.now(UTC):
      return None
    return held.value.until

  async def refusal(
    self, *, guild_id: int | str | None = None
  ) -> RefusedCommands | None:
    """Why Discord refused a guild's (or the global) commands, if it did and they have not
    changed since; None once they sync."""
    found = await (await refused_table(self.service.runtime)).get(
      REFUSED_PREFIX + scope_of(guild_id)
    )
    return None if found is None else found.value

  async def commands(
    self, *, guild_id: int | str | None = None
  ) -> dict[str, dict[str, JsonValue]]:
    """Runtime commands: `type:name` for a global one, `type:name#<guild id>` for a
    guild's own, each with its definition and `guild_ids`. With `guild_id`, only that
    guild's (read without reading the others); without, every one."""
    scope = None if guild_id is None else scope_of(guild_id)
    return await runtime_definitions(self.service.runtime, scope)

  async def _storage(self) -> Table[_Stored]:
    if self._table is None:
      self._table = await runtime_table(self.service.runtime)
    return self._table

  async def _find(self, kind: int, name: str, guild_id: str | None) -> bool:
    """Whether this command exists where it was used: the guild's own, else global."""
    table = await self._storage()
    for scope in ([guild_id] if guild_id else []) + [GLOBAL]:
      if await table.get(table_key(kind, name, scope)) is not None:
        return True
    old = await table.get(f"{PREFIX}{kind}.{name}")  # still in the old format
    return old is not None and (
      old.value.everywhere or (guild_id is not None and guild_id in old.value.guilds)
    )

  # Serving them: one route for every runtime command ---------------------------

  def routes(self) -> list[str]:
    """The one route every runtime command arrives on (see `RUNTIME_ROUTE`), if this has a
    `@handler` to run them. A service that only adds and removes commands does not take
    them: every `RuntimeCommands` shares the route's consumer, and one without a handler
    would take its share of the interactions and leave them unanswered."""
    return [RUNTIME_ROUTE] if self._handler is not None else []

  async def start(self, service: Service) -> None:
    """Convert commands stored in the old format, then take the runtime route."""
    table = await self._storage()
    for key in await table.items(f"{PREFIX}*.*"):  # old-format keys only
      kind, name, _ = parse_key(key)
      await convert_old(table, kind, name)
    await super().start(service)

  def resolve(self, ctx: Interaction) -> Call | None:
    if ctx.type not in (
      InteractionType.APPLICATION_COMMAND,
      InteractionType.APPLICATION_COMMAND_AUTOCOMPLETE,
    ):
      return None
    return lambda: self._run(ctx)

  async def _run(self, ctx: Interaction) -> None:
    kind = int(ctx.data.get("type", CommandType.CHAT))
    name = str(ctx.data.get("name"))
    guild = None if ctx.guild_id is None else str(ctx.guild_id)
    autocomplete = ctx.type == InteractionType.APPLICATION_COMMAND_AUTOCOMPLETE
    if not await self._find(kind, name, guild):
      if autocomplete:
        await ctx.autocomplete([])
      else:
        await ctx.respond(Draft("That command no longer exists here.", ephemeral=True))
      return
    if autocomplete:
      if self._autocomplete is None:
        await ctx.autocomplete([])
        return
      focused = next(
        (item for item in ctx.data.get("options") or [] if item.get("focused")), {}
      )
      choices = await call(self._autocomplete, ctx, focused.get("value"))
      if not ctx.responded:
        await ctx.autocomplete(list(choices or [])[:25])
      return
    if self._handler is None:
      log.warning("Runtime command %s was used, but no @handler is registered", name)
      return
    await call(self._handler, ctx)

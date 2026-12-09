from collections.abc import Collection, Sequence

"""Command sync: registers converged command definitions with Discord."""

import asyncio
import hashlib
import json
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, JsonValue

from micro import log, subjects
from micro.coordination import Declarations
from micro.errors import MicroError
from micro.runtime import Component, default_backoff
from micro.service import EventSchema

from ._runtime_commands import PREFIX, _Stored, parse_key, runtime_definitions

SYNC_LOCK = "commands.sync"
SYNCED_PREFIX = "synced.commands."
ENTRY_POINT = 4
"""An Activity's entry-point command: Discord manages it, so comparisons skip it."""


class SyncFailed(MicroError, RuntimeError):
  """Some scopes could not be updated; every other scope was.

  `failures` holds each scope's error and `details` a readable account of it (Discord's
  field errors named by command). `retryable` are the scopes worth another try; the others
  Discord refused as invalid, and sending the same commands again would be refused again.
  """

  def __init__(
    self, failures: dict[str, Exception], details: dict[str, str] | None = None
  ) -> None:
    self.failures = failures
    self.details = {
      scope: (details or {}).get(scope) or str(error)
      for scope, error in failures.items()
    }
    self.retryable = {
      scope for scope, error in failures.items() if not refused_error(error)
    }
    super().__init__(
      "; ".join(f"{scope}: {detail}" for scope, detail in sorted(self.details.items()))
    )


def refused_error(error: Exception) -> bool:
  """Discord refused the request itself (4xx other than 429): a retry is refused again."""
  from micro.discord import DiscordAPIError

  return (
    isinstance(error, DiscordAPIError)
    and 400 <= error.status < 500
    and (error.status != 429)
  )


def describe(error: Exception, commands: Sequence[JsonValue] = ()) -> str:
  """Discord's error with each field error named by its command, one per line."""
  from micro.discord import DiscordAPIError

  if not isinstance(error, DiscordAPIError) or not isinstance(error.body, dict):
    return f"{type(error).__name__}: {error}"
  head = f"HTTP {error.status}"
  if error.code is not None:
    head += f" ({error.code})"
  head += f": {error.message}"
  lines: list[str] = []

  def walk(node: Any, path: list[str]) -> None:
    if not isinstance(node, dict):
      return
    for item in cast(dict[str, Any], node).get("_errors") or []:
      lines.append(f"{_field(path, commands)}: {item.get('message', item)}")
    for key, child in cast(dict[str, Any], node).items():
      if key != "_errors":
        walk(child, [*path, key])

  walk(error.body.get("errors"), [])
  return "\n".join([head, *(f"  {line}" for line in lines)])


def _field(path: list[str], commands: Sequence[JsonValue]) -> str:
  """`0.options.1.name` as `/greet options.1.name` when 0 indexes a known command."""
  if path and path[0].isdigit() and int(path[0]) < len(commands):
    command = commands[int(path[0])]
    if isinstance(command, dict):
      kind = command.get("type", 1)
      name = f"/{command.get('name')}" if kind == 1 else f"{kind}:{command.get('name')}"
      return " ".join([name, ".".join(path[1:])]).strip()
  return ".".join(path) or "request"


class CommandsSynced(BaseModel):
  """A scope's commands are now registered with Discord."""

  scope: str
  """`global` or a guild id."""
  ids: dict[str, str]
  """`{"<type>:<name>": command id}` as Discord returned them."""


class CommandsRefused(BaseModel):
  """Discord refused a scope's commands as invalid; they are not sent again unchanged."""

  scope: str
  """`global` or a guild id."""
  status: int
  code: int | None
  message: str
  """Discord's own summary, such as `Invalid Form Body`."""
  blamed: list[str]
  """`<type>:<name>` of the commands Discord's field errors point at (may be empty)."""
  detail: str
  """The readable account `CommandSync` logs: each field error named by its command."""


COMMANDS_SYNCED = EventSchema[CommandsSynced](
  id="micro.commands.synced", payload=CommandsSynced
)
"""Emitted for each scope a sync pass registers with Discord."""

COMMANDS_REFUSED = EventSchema[CommandsRefused](
  id="micro.commands.refused", payload=CommandsRefused
)
"""Emitted for each scope Discord refuses (a 4xx other than 429). Listen for it to tell
whoever added a runtime command that it was refused, or to remove it."""


async def _emit(runtime: Any, event: EventSchema[Any], payload: BaseModel) -> None:
  try:
    await runtime.jetstream.publish(
      event.subject, event.encode_json(payload), stream=subjects.EVENTS_STREAM
    )
  except Exception:
    log.warning("Could not emit %s", event.id, exc_info=True)


def _blamed(error: Exception, commands: Sequence[JsonValue]) -> list[str]:
  """`<type>:<name>` of each command a field error of Discord's points at."""
  from micro.discord import DiscordAPIError

  if not isinstance(error, DiscordAPIError) or not isinstance(error.body, dict):
    return []
  errors = error.body.get("errors")
  found: list[str] = []
  for index in cast(dict[str, Any], errors) if isinstance(errors, dict) else ():
    if index.isdigit() and int(index) < len(commands):
      command = commands[int(index)]
      if isinstance(command, dict):
        found.append(f"{command.get('type', 1)}:{command.get('name')}")
  return found


class _Synced(BaseModel):
  model_config = ConfigDict(extra="ignore")

  hash: str
  ids: dict[str, str] = {}
  """Discord's id of each command in this scope, by `"<type>:<name>"` (`"1:ticket"`)."""


class CommandSync(Component):
  """Keeps Discord's application commands equal to the converged declarations.

  Every service declares its commands; this component registers a definition
  only when every live replica declaring it agrees, so a rolling update or a
  rollback never registers a half-deployed version, and a service restarting
  never unregisters anything (`micro commands forget` retires a command).
  Each scope (global and every guild) is bulk-overwritten only when its hash
  changes, under a cluster lock, so running several replicas is safe. Scopes are
  independent: one Discord refuses (a guild the bot left) is retried and
  reported without holding up the others. The first pass after starting also
  compares each scope with what Discord has, so commands removed or edited
  elsewhere are repaired.
  """

  kind = "command-sync"

  def __init__(self, name: str = "command-sync") -> None:
    super().__init__(name)
    self._changed = asyncio.Event()
    self.synced = asyncio.Event()
    """Set after each successful pass."""
    self._verified = False
    self._refused: dict[str, str] = {}
    """Per scope, the digest of commands Discord refused: never sent again as they are."""
    self._dirty: set[str] | None = None
    """The scopes (`global`, guild ids) whose runtime commands changed since the last
    pass; None for every scope (at start, and when declared commands change)."""

  async def on_start(self) -> None:
    """Begin watching declarations and runtime commands, and run the sync loop."""
    declarations = Declarations(self.runtime, "commands")
    self._unwatch = self.runtime.directory.on_change(
      self._everything, watching=declarations.live
    )
    self._changed.set()
    self.spawn(self._loop(), name="sync")
    self.spawn(self._watch_runtime_commands(), name="runtime-commands")

  def _everything(self) -> None:
    self._dirty = None
    self._changed.set()

  def _touched(self, key: str) -> None:
    _, _, scope = parse_key(key)
    if scope is None:  # the old format names no single scope
      self._dirty = None
    elif self._dirty is not None:
      self._dirty.add(scope)
    self._changed.set()

  async def _watch_runtime_commands(self) -> None:
    """Sync again whenever a runtime command is added, changed, or removed."""
    table = await self.runtime.table(subjects.STATE_BUCKET, _Stored)
    failures = 0
    while True:
      caught_up = False
      try:
        async for change in table.watch(PREFIX + ">", lenient=True):
          failures = 0
          if change is None:
            caught_up = True
          elif caught_up:
            self._touched(change.key)  # only that guild is synced again
      except asyncio.CancelledError:
        raise
      except Exception:
        log.warning("The watch on runtime commands failed", exc_info=True)
      failures += 1
      await asyncio.sleep(default_backoff(failures))
      self._everything()  # whatever changed meanwhile is picked up by a full pass

  async def on_close(self) -> None:
    """Stop watching."""
    self._unwatch()

  async def _loop(self) -> None:
    delay = 0.5
    reported: str | None = None
    while self.active:
      await self._changed.wait()
      self._changed.clear()
      dirty, self._dirty = self._dirty, set()
      try:
        await self.sync(scopes=dirty)
        if reported is not None:
          log.info("Command sync recovered")
          reported = None
        delay = 0.5
      except asyncio.CancelledError:
        raise
      except Exception as exc:
        if isinstance(exc, SyncFailed):
          for scope in sorted(set(exc.failures) - exc.retryable):
            log.error(
              "Discord refused the commands for %s; not sent again until they change: %s",
              scope,
              exc.details[scope],
            )
          if not exc.retryable:
            reported = None
            delay = 0.5
            continue
          message = "; ".join(
            f"{scope}: {exc.details[scope]}" for scope in sorted(exc.retryable)
          )
        else:
          message = f"{type(exc).__name__}: {exc}"
        if message != reported:
          log.warning("Command sync will retry: %s", message)
          reported = message
        else:
          log.debug("Command sync is still failing: %s", message)
        if dirty is None or self._dirty is None:
          self._dirty = None  # retry what failed, with whatever changed meanwhile
        else:
          self._dirty |= dirty
        await asyncio.sleep(delay)
        delay = min(delay * 2, 30.0)
        self._changed.set()

  async def sync(
    self, *, verify: Collection[str] = (), scopes: set[str] | None = None
  ) -> bool:
    """One pass; returns True if Discord's commands changed.

    `verify` names scopes (`global`, guild ids) to compare with what Discord has even
    when they look up to date (the first pass after starting compares `global`); a guild
    is only ever compared when named, since reading guilds one by one does not scale.
    `scopes` limits the pass to those; None is every scope.
    """
    from micro.discord import DiscordHTTPClient
    from micro.discord.state import DiscordState

    http = DiscordHTTPClient(self.runtime)
    application_id = str((await DiscordState(self.runtime).application()).id)
    locks = await self.runtime.locks()
    async with locks.hold(SYNC_LOCK, ttl=30):
      try:
        changed = await sync_commands(
          self.runtime,
          http,
          application_id,
          verify={*verify, *(() if self._verified else ("global",))},
          scopes=scopes,
          refused=self._refused,
        )
      except SyncFailed:
        self._verified = True  # the scopes that worked were compared with Discord
        raise
    self._verified = True
    self.synced.set()
    return changed


async def sync_commands(
  runtime: Any,
  http: Any,
  application_id: str,
  *,
  verify: Collection[str] = (),
  scopes: set[str] | None = None,
  refused: dict[str, str] | None = None,
) -> bool:
  """Bulk-overwrite every scope whose converged commands changed (hold SYNC_LOCK).

  `refused` maps a scope to the digest of commands Discord refused as invalid; a pass
  skips that scope while its commands are still exactly those (unless `verify` names it),
  since Discord would refuse them again. It is updated in place.

  Scopes are independent, global first: one that fails is collected into a
  `SyncFailed` raised after the others were done, and a command is marked
  applied only if every scope it belongs to succeeded. With `verify`, a scope
  that looks up to date is also compared with Discord's own list when it is named in
  `verify` (`global`, guild ids). With `scopes`,
  only those are looked at, and only their runtime commands are read.
  """
  declarations = Declarations(runtime, "commands")
  view = await declarations.view()
  by_scope: dict[str, dict[str, JsonValue]] = {}
  scopes_of: dict[str, list[str]] = {}
  for key, declared in view.items():
    definition = dict(cast(dict[str, Any], declared.document))
    guilds = definition.pop("guild_ids", None) or []
    for scope in [str(guild) for guild in guilds] if guilds else ["global"]:
      by_scope.setdefault(scope, {})[key] = definition
      scopes_of.setdefault(key, []).append(scope)
  runtime_commands: dict[str, dict[str, Any]] = {}
  if scopes is None:
    runtime_commands = await runtime_definitions(runtime)
  else:
    for scope in scopes:
      runtime_commands.update(await runtime_definitions(runtime, scope))
  for key, definition in runtime_commands.items():
    guilds = cast(list[Any], definition.pop("guild_ids", None) or [])
    base = key.partition("#")[0]
    for scope in [str(guild) for guild in guilds] if guilds else ["global"]:
      in_scope = by_scope.setdefault(scope, {})
      if base in in_scope:  # declared in code for this same scope
        log.warning(
          "Runtime command %s in %s is also declared in code; using that", base, scope
        )
        continue
      in_scope[base] = definition
      scopes_of.setdefault(key, []).append(scope)
  synced = await runtime.table(subjects.STATE_BUCKET, _Synced)
  previous = {
    key.removeprefix(SYNCED_PREFIX): entry.value
    for key, entry in (await synced.items(SYNCED_PREFIX + ">")).items()
  }
  changed = False
  failed: dict[str, Exception] = {}
  details: dict[str, str] = {}
  blocked: set[str] = set()
  candidates = set(by_scope) | set(previous) if scopes is None else set(scopes)
  for scope in sorted(candidates, key=lambda item: (item != "global", item)):
    commands: list[JsonValue] = [
      _with_contexts(by_scope.get(scope, {})[key], scope)
      for key in sorted(by_scope.get(scope, {}))
    ]
    digest = hashlib.sha256(
      json.dumps(commands, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    ids: dict[str, str] = {}
    if refused is not None and refused.get(scope) == digest and scope not in verify:
      blocked.add(scope)  # unchanged since Discord refused it
      continue
    try:
      known = previous.get(scope)
      if (
        known is not None
        and known.hash == digest
        and (known.ids or not commands)  # a record from before ids were kept is redone
        and not (
          scope in verify and await _drifted(http, application_id, scope, commands)
        )
      ):
        continue
      ids = _command_ids(await _overwrite(http, application_id, scope, commands))
    except Exception as error:
      if not commands and _unreachable(error):
        # Nothing to clear in a guild the bot is no longer in.
        await synced.delete(SYNCED_PREFIX + scope)
        continue
      failed[scope] = error
      details[scope] = describe(error, commands)
      if refused_error(error):
        if refused is not None:
          refused[scope] = digest
        api = cast(Any, error)
        await _emit(
          runtime,
          COMMANDS_REFUSED,
          CommandsRefused(
            scope=scope,
            status=api.status,
            code=api.code,
            message=api.message,
            blamed=_blamed(error, commands),
            detail=details[scope],
          ),
        )
      continue
    if refused is not None:
      refused.pop(scope, None)
    changed = True
    await _emit(runtime, COMMANDS_SYNCED, CommandsSynced(scope=scope, ids=ids))
    if commands:
      await synced.put(SYNCED_PREFIX + scope, _Synced(hash=digest, ids=ids))
    else:
      await synced.delete(SYNCED_PREFIX + scope)
    log.info("Synced %d commands for %s", len(commands), scope)
  for (
    key,
    declared,
  ) in view.items():  # a pass over some scopes leaves this to a full one
    if scopes is None and not any(
      scope in failed or scope in blocked for scope in scopes_of.get(key, [])
    ):
      await declarations.mark_applied(key, declared.hash)
  if failed:
    raise SyncFailed(failed, details)
  return changed


ALL_CONTEXTS: list[JsonValue] = [0, 1, 2]
"""Servers, the bot's DM, and private channels (group DMs, other people's DMs)."""

ALL_INSTALLS: list[JsonValue] = [0, 1]
"""Installed to a server, and installed to a user."""


def _with_contexts(definition: JsonValue, scope: str) -> JsonValue:
  """A global command that does not say where it can be used gets every install type and
  every context. Left out, Discord leaves group DMs out (contexts `[0, 1]`), so even a
  user-installed command would not work there. Guild commands are never in DMs, so they
  are left as they are."""
  if scope != "global" or not isinstance(definition, dict):
    return definition
  return {
    "integration_types": ALL_INSTALLS,
    "contexts": ALL_CONTEXTS,
    **definition,
  }


def _command_ids(response: Any) -> dict[str, str]:
  """`{"<type>:<name>": id}` from Discord's answer to a bulk overwrite."""
  return {
    f"{item.get('type', 1)}:{item['name']}": str(item["id"]) for item in response or ()
  }


async def command_id(
  runtime: Any,
  name: str,
  *,
  guild_id: int | str | None = None,
  type: int = 1,
) -> str | None:
  """The id Discord gave a synced command: the guild's own, else the global one. None
  until a sync has stored it (or if there is no such command)."""
  synced = await runtime.table(subjects.STATE_BUCKET, _Synced)
  for scope in (*([str(guild_id)] if guild_id is not None else ()), "global"):
    entry = await synced.get(SYNCED_PREFIX + scope)
    if entry is not None and f"{type}:{name}" in entry.value.ids:
      return entry.value.ids[f"{type}:{name}"]
  return None


async def _overwrite(
  http: Any, application_id: str, scope: str, commands: list[JsonValue]
) -> Any:
  if scope == "global":
    return await http.call(
      "bulk_set_application_commands",
      path={"application_id": application_id},
      body=commands,
    )
  else:
    return await http.call(
      "bulk_set_guild_application_commands",
      path={"application_id": application_id, "guild_id": scope},
      body=commands,
    )


async def _drifted(
  http: Any, application_id: str, scope: str, commands: list[JsonValue]
) -> bool:
  """Whether Discord has different commands (by type and name) than we want."""
  if scope == "global":
    live = await http.call(
      "list_application_commands", path={"application_id": application_id}
    )
  else:
    live = await http.call(
      "list_guild_application_commands",
      path={"application_id": application_id, "guild_id": scope},
    )

  def identities(items: Any) -> list[tuple[int, str]]:
    return sorted(
      (item.get("type", 1), item["name"])
      for item in items
      if item.get("type", 1) != ENTRY_POINT
    )

  return identities(live) != identities(commands)


def _unreachable(error: Exception) -> bool:
  """Discord refused the scope itself: the bot is not in that guild."""
  from micro.discord import DiscordAPIError

  return isinstance(error, DiscordAPIError) and error.status in (403, 404)

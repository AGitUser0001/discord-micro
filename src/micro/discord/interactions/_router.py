"""The interaction router: raw INTERACTION_CREATE in, one routed queue item out."""

import json
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast, overload

from nats.js.errors import NotFoundError

from micro import log, subjects
from micro.discord.enums import InteractionType
from micro.discord.routes import interaction_route
from micro.schemas import events
from micro.service import Service

from ._context import respond_initially
from ._flow import Flow, Middleware, Middlewares, flow_key
from ._pattern import RouteTable
from ._runtime_commands import RUNTIME_ROUTE, runtime_table, table_key
from ._templates import (
  INTERACTIONS_KEY,
  RESPONSE_DEADLINE,
  ErrorHook,
  ensure_interactions_stream,
  report_failure,
  route_consumer,
  run_error_hook,
)

if TYPE_CHECKING:
  from micro.discord import DiscordHTTPClient
  from micro.discord.models.gateway import APIInteraction

  from ._application import Context


UNAVAILABLE = "This isn't available right now. Please try again in a moment."

_HOPS: ContextVar[tuple[tuple[str, str], ...]] = ContextVar(
  "micro_interaction_hops", default=()
)
"""The timing headers of the dispatch being routed, passed on with it."""


class InteractionRouter(Service):
  """Splits interactions onto per-route work queues.

  For each raw INTERACTION_CREATE dispatch it computes the route (command name
  or custom_id prefix), checks that something can handle it, and enqueues it
  with a TTL of Discord's response deadline, deduplicated by interaction ID.
  Run any number of replicas. `use` adds middleware that runs before routing
  and may change the payload (unwrap a signed custom ID so it routes by its real
  prefix, drop or answer an interaction); override `route`, `owned`, or
  `unroutable` to change routing (by guild, A/B, allowlists, auditing).
  """

  def __init__(
    self,
    name: str = "interaction-router",
    *,
    version: str = "0",
    concurrency: int = 64,
    ordered_by_guild: bool = False,
  ) -> None:
    super().__init__(
      name,
      version=version,
      concurrency=concurrency,
      ordered_by_guild=ordered_by_guild,
    )
    self._middleware: Middlewares[Flow] = Middlewares()
    self._on_error: ErrorHook = report_failure
    self._http: DiscordHTTPClient | None = None
    self._tables: dict[str, RouteTable] | None = None
    self._unwatch: Callable[[], None] | None = None
    self.listen(events.INTERACTION_CREATE)(self._on_interaction)
    Service.use(self, events.INTERACTION_CREATE.id, self._remember_hops)

  @overload
  def use(self, scope: Middleware, /) -> Middleware: ...
  @overload
  def use(self, scope: str, function: Middleware, /) -> Middleware: ...
  @overload
  def use(self, scope: str, /) -> Callable[[Middleware], Middleware]: ...

  def use(
    self, scope: Middleware | str, function: Middleware | None = None, /
  ) -> Middleware | Callable[[Middleware], Middleware]:
    """Add middleware ahead of routing: `use(fn)`, `use("scope", fn)`."""
    if function is None:
      return self._middleware.use(scope)  # type: ignore[arg-type]
    return self._middleware.use(scope, function)  # type: ignore[arg-type]

  def on_error(self, hook: ErrorHook) -> ErrorHook:
    """Decide what happens when middleware here raises (see `Commands.on_error`)."""
    self._on_error = hook
    return hook

  async def on_start(self) -> None:
    """Subscribe to route tables and begin routing interactions."""
    await ensure_interactions_stream(self)
    await super().on_start()
    self._unwatch = self.runtime.directory.on_change(
      self._forget_tables, watching=self._declared_routes
    )

  async def on_close(self) -> None:
    """Stop watching route tables."""
    if self._unwatch is not None:
      self._unwatch()
      self._unwatch = None
    await super().on_close()

  def _declared_routes(self) -> list[tuple[str, str]]:
    """Every declared custom ID route in the directory (what the tables are built from)."""
    return sorted(
      (str(queue), json.dumps(wire, sort_keys=True))
      for entry in self.runtime.directory.entries("service")
      for name in ("component_patterns", "modal_patterns")
      for queue, wire in (entry.metadata.get(name) or {}).items()  # type: ignore[union-attr]
    )

  def _forget_tables(self) -> None:
    self._tables = None

  def _table(self, key: str) -> RouteTable:
    """Routes declared by services (`components.match`), rebuilt when presence changes."""
    if self._tables is None:
      declared: dict[str, dict[str, dict[str, Any]]] = {
        "component_patterns": {},
        "modal_patterns": {},
      }
      for entry in self.runtime.directory.entries("service"):
        for name, routes in declared.items():
          found = entry.metadata.get(name)
          if isinstance(found, dict):
            routes.update({str(q): w for q, w in found.items() if isinstance(w, dict)})
      self._tables = {
        name: RouteTable.build(routes) for name, routes in declared.items()
      }
    return self._tables[key]

  def route(self, payload: Mapping[str, Any]) -> str | None:
    """The route of an interaction (None drops it).

    A custom ID that a declared `Route` matches goes to that route; anything
    else routes by its prefix (the part before the first ":").
    """
    data = payload.get("data")
    custom_id = data.get("custom_id") if isinstance(data, Mapping) else None
    kind = payload.get("type")
    if isinstance(custom_id, str) and kind in (
      InteractionType.MESSAGE_COMPONENT,
      InteractionType.MODAL_SUBMIT,
    ):
      key, scope = (
        ("component_patterns", "cmp.")
        if kind == InteractionType.MESSAGE_COMPONENT
        else ("modal_patterns", "mdl.")
      )
      table = self._table(key)
      if table:
        found = table.find(custom_id, scope)
        if found is not None:
          return found
    return interaction_route(payload)

  async def owned(self, route: str) -> bool:
    """Whether a worker can take this route now.

    Presence answers the common case instantly; otherwise the route's consumer
    is asked whether any worker is currently pulling from it.
    """
    for entry in self.runtime.directory.entries("service"):
      routes = entry.metadata.get(INTERACTIONS_KEY)
      if isinstance(routes, list) and route in routes:
        return True
    try:
      info = await self.runtime.jetstream.consumer_info(
        subjects.INTERACTIONS_STREAM, route_consumer(route)
      )
    except NotFoundError:
      return False
    return (info.num_waiting or 0) > 0

  async def unroutable(self, payload: Mapping[str, Any]) -> None:
    """Answer an interaction nobody handles, so Discord does not time out."""
    from micro.discord import DiscordHTTPClient

    if payload.get("type") == InteractionType.APPLICATION_COMMAND_AUTOCOMPLETE:
      body: dict[str, Any] = {"type": 8, "data": {"choices": []}}
    else:
      body = {
        "type": 4,
        "data": {
          "content": UNAVAILABLE,
          "flags": 1 << 6,
          "allowed_mentions": {"parse": []},
        },
      }
    await respond_initially(DiscordHTTPClient(self.runtime), payload, body)

  async def _on_interaction(self, ctx: Context, interaction: APIInteraction) -> None:
    from micro.discord import DiscordHTTPClient

    if self._http is None:
      self._http = DiscordHTTPClient(self.runtime)
    # Routing and the handlers read the interaction as Discord sent it: what was set,
    # with Discord's names (and anything Micro added on the way, such as a reply subject).
    payload = cast(
      dict[str, Any],
      interaction.model_dump(mode="json", by_alias=True, exclude_unset=True),
    )
    flow = Flow(payload, http=self._http, key=flow_key(payload), service=self)
    infrastructure: list[Exception] = []

    async def publish(flow: Flow) -> None:
      try:
        await self._publish(flow)
      except Exception as error:
        infrastructure.append(error)
        raise

    try:
      await self._middleware.run(flow, publish)
    except Exception as error:
      if infrastructure and error is infrastructure[0]:
        raise  # NATS trouble: let the event be redelivered
      log.exception("Interaction middleware failed in %s", self.name)
      await run_error_hook(self._on_error, flow, error)

  async def _remember_hops(
    self, call: Any, next: Callable[[], Awaitable[None]]
  ) -> None:
    """Keep when the Gateway got the interaction and when it was stored, for `_publish`."""
    hops: dict[str, str] = {}
    received = (call.message.headers or {}).get(subjects.RECEIVED_HEADER)
    if received:
      hops[subjects.RECEIVED_HEADER] = received
    metadata = getattr(call.message, "metadata", None)
    stored = getattr(metadata, "timestamp", None)
    if stored is not None:
      hops[subjects.EVENT_STORED_HEADER] = f"{stored.timestamp():.3f}"
    token = _HOPS.set(tuple(hops.items()))
    try:
      await next()
    finally:
      _HOPS.reset(token)

  async def _guild_runtime_command(self, payload: dict[str, Any]) -> bool:
    """Whether a guild's runtime command shares its name with a command declared in code.

    Discord sends `data.guild_id` only for a guild-registered command, so a declared
    global command never costs a lookup here.
    """
    data = payload.get("data") or {}
    guild_id = data.get("guild_id")
    if not guild_id:
      return False
    table = await runtime_table(self.runtime)
    key = table_key(int(data.get("type", 1)), str(data.get("name")), str(guild_id))
    return await table.get(key) is not None

  async def _publish(self, flow: Flow) -> None:
    payload = flow.payload
    route = self.route(payload)
    if route is None:
      return
    if (
      payload.get("type")
      in (
        InteractionType.APPLICATION_COMMAND,
        InteractionType.APPLICATION_COMMAND_AUTOCOMPLETE,
      )
      and await self.owned(RUNTIME_ROUTE)
      and (not await self.owned(route) or await self._guild_runtime_command(payload))
    ):
      route = RUNTIME_ROUTE  # a runtime command, if it exists
    if not await self.owned(route):
      log.warning("No worker handles interaction route %s", route)
      try:
        await self.unroutable(payload)
      except Exception:
        log.warning("Could not answer an unroutable interaction", exc_info=True)
      return
    await self.runtime.jetstream.publish(
      subjects.interaction(route),
      json.dumps(payload, separators=(",", ":")).encode(),
      stream=subjects.INTERACTIONS_STREAM,
      headers={"Nats-Msg-Id": str(payload.get("id")), **dict(_HOPS.get())},
      msg_ttl=RESPONSE_DEADLINE,
    )

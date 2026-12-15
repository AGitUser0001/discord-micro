"""What the Gateway connections know of Discord, asked for: reads of the live state.

A guild lives on exactly one shard (`(guild_id >> 22) % shard_count`), and the connection
serving that shard holds its roles, channels and members in memory. `DiscordState` asks
that connection:

    state = DiscordState(runtime)
    role = await state.role(role_id)                    # no guild needed
    channels = await state.channels(guild_id)
    member = await state.member(guild_id, user_id)
    allowed = await state.permissions(guild_id, user_id, channel_id)

    user = await state.user(user_id)                    # the same in every guild
    for known in await state.mutual_guilds(user_id):    # the guilds we know it is in
      member = await known.member()

A read answers from what the connection holds or says it has nothing (`None`). It never
asks Discord: what to do about a miss (fetch it through the API, treat it as not there)
is the caller's decision. `None` means "state does not know", which is not the same as
"it does not exist": a guild whose shard is down, reconnecting or not yet handed over
holds nothing until it is back, and members are only known to the extent events and the
`guild_members` intent have delivered them.

Anything that is not about one guild (a user, a role or channel by id alone) is asked of
every shard at once: whichever shards know it answer, and the newest copy of a user wins.
A shard that is down simply does not contribute.

The one thing that does come from Discord is your own application (`application()`,
`owner_ids()`): fetched once for the whole deployment and shared through NATS; one
`refresh=True` fetches it again for every process.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nats.errors import NoRespondersError
from nats.errors import TimeoutError as NatsTimeoutError
from pydantic import JsonValue
from pydantic_core import from_json, to_json

from micro import subjects
from micro.discord.enums import ChannelType
from micro.discord.objects import (
  Application,
  Channel,
  Guild,
  GuildEmoji,
  Member,
  Presence,
  Role,
  ScheduledEvent,
  StageInstance,
  Sticker,
  User,
  VoiceState,
)
from micro.discord.permissions import Permissions
from micro.errors import RoutingError

if TYPE_CHECKING:
  from micro.runtime import Reply, Runtime


APPLICATION_KEY = "discord.application"
"""Where the deployment's one copy of the application lives, in the state bucket."""

MEMBER_PAGE = 1500
VOICE_PAGE = 1500
THREAD_PAGE = 200
GUILD_PAGE = 100
"""Items asked for per page of a long list: as many as fit well under NATS's 1 MB message
limit with typical sizes (fewer, larger pages are faster: 1,500 members a page reads a
million in about 4 s here). Every item is still read; these only set how many travel
together."""

ADMINISTRATOR = Permissions.ADMINISTRATOR
ALL_PERMISSIONS = Permissions((1 << 53) - 1)
"""Every permission bit Discord can define (JSON-safe integer range)."""


@dataclass(frozen=True, slots=True)
class KnownGuild:
  """A guild the state knows a user is in: `member()` is that user there."""

  guild: Guild
  user_id: str
  state: DiscordState
  known_member: Member | None = None
  """The member, as the shard answered it along with the guild."""

  async def member(self) -> Member | None:
    """The user as a member of this guild (answered with the guild: no second ask)."""
    if self.known_member is not None:
      return self.known_member
    return await self.state.member(self.guild.id, self.user_id)


THREAD_TYPES = frozenset(
  (
    ChannelType.ANNOUNCEMENT_THREAD,
    ChannelType.PUBLIC_THREAD,
    ChannelType.PRIVATE_THREAD,
  )
)
"""The channel types that are threads."""


class DiscordState:
  """Reads of what the Gateway connections hold (they are asked, nothing is stored).

  Every method returns what the connections know, or `None`. A missing shard is not an
  error: it just knows nothing right now.
  """

  def __init__(self, runtime: Runtime, *, context: Any = None) -> None:
    from micro.gateway import GatewayControl

    self.runtime = runtime
    self._control = GatewayControl(runtime)
    self._context = context
    """The `Context` the objects it returns are bound to (`ctx.state` has it)."""

  async def application(self, *, refresh: bool = False) -> Application:
    """Your application. The deployment keeps one copy, in NATS: the first ask fetches it
    from Discord, every later one (from any process) reads that copy. Discord says nothing
    when it changes, so after changing it (a new owner, a team member) pass
    `refresh=True` once: it fetches it again and every process sees the new one.
    `ctx.api.get_my_application()` is the Discord call itself, uncached.

    Raises:
      DiscordAPIError: Discord refused the request (only on a fetch).
    """
    table = await self.runtime.table(subjects.STATE_BUCKET, dict[str, JsonValue])
    stored = None if refresh else await table.get(APPLICATION_KEY)
    if stored is not None:
      return self._make(Application, stored.value)
    if self._context is not None:
      api = self._context.api
    else:
      from micro.discord.http_service import DiscordHTTPClient

      api = DiscordHTTPClient(self.runtime).api
    fetched = (await api.get_my_application()).unwrap()
    # What Discord left out is None in the generated model: leave it out, so the view's
    # own defaults apply.
    data = fetched.model_dump(mode="json", by_alias=True, exclude_none=True)
    await table.put(APPLICATION_KEY, data)
    return self._make(Application, data)

  async def owner_ids(self, *, refresh: bool = False) -> frozenset[int]:
    """The ids of who owns the bot: its owner, or, for a team, the owner and every member
    who has accepted (`await ctx.state.owner_ids()`, then `interaction.user.id in ids`)."""
    return (await self.application(refresh=refresh)).owner_ids

  async def guild(self, guild_id: int | str) -> Guild | None:
    """The guild itself (its name, owner, settings). Its roles, channels and members
    are read with `roles`, `channels` and `member`.

    Args:
      guild_id: The server's id.

    Returns:
      The guild, or `None` while it is not held (its shard is down or reconnecting).
    """
    payload = await self._ask_guild(guild_id, "guild")
    return self._make(Guild, payload) if isinstance(payload, dict) else None

  async def roles(self, guild_id: int | str) -> list[Role] | None:
    """Every role of the guild.

    Args:
      guild_id: The server's id.

    Returns:
      The roles, or `None` while the guild is not held.
    """
    payloads = await self._ask_guild(guild_id, "roles")
    if not isinstance(payloads, list):
      return None
    return [
      self._make(Role, {"guild_id": str(guild_id), **p})
      for p in payloads
      if isinstance(p, dict)
    ]

  async def role(self, role_id: int | str) -> Role | None:
    """A role by id alone, from whichever guild has it.

    Args:
      role_id: The role's id.

    Returns:
      The role, or `None` if no shard knows it.
    """
    found = await self._where("role", role_id)
    return (
      None if found is None else self._make(Role, {"guild_id": found[0], **found[1]})
    )

  async def channels(self, guild_id: int | str) -> list[Channel] | None:
    """Every channel of the guild.

    Args:
      guild_id: The server's id.

    Returns:
      The channels, or `None` while the guild is not held.
    """
    payloads = await self._ask_guild(guild_id, "channels")
    if not isinstance(payloads, list):
      return None
    return [
      self._make(Channel, {"guild_id": str(guild_id), **p})
      for p in payloads
      if isinstance(p, dict)
    ]

  async def channel(
    self, channel_id: int | str, guild_id: int | str | None = None
  ) -> Channel | None:
    """A channel (a thread included) by id. With its guild, only the shard holding that
    guild is asked; without, every shard is.

    Args:
      channel_id: The channel's id.
      guild_id: The channel's server, when known.

    Returns:
      The channel, or `None` if no shard knows it.
    """
    if guild_id is None:
      found = await self._where("channel", channel_id)
    else:
      answer = await self._ask_guild(guild_id, "channel", id=str(channel_id))
      payload = answer.get("payload") if isinstance(answer, dict) else None
      found = (str(guild_id), payload) if isinstance(payload, dict) else None
    if found is None:
      return None
    return self._make(Channel, {"guild_id": found[0], **found[1]})

  async def user(self, user_id: int | str) -> User | None:
    """A user, the same in every guild: the newest copy any shard holds.

    Args:
      user_id: The user's id.

    Returns:
      The user, or `None` if no shard has seen them.
    """
    newest: tuple[int, dict[str, JsonValue]] | None = None
    for answer in await self._ask_all("user", user_id=str(user_id)):
      if not isinstance(answer, dict):
        continue
      stamp, payload = answer.get("stamp"), answer.get("payload")
      if (
        isinstance(stamp, int)
        and isinstance(payload, dict)
        and (newest is None or stamp > newest[0])
      ):
        newest = (stamp, payload)
    return None if newest is None else self._make(User, newest[1])

  async def me(self) -> User | None:
    """The bot's own user, from the Gateway's `READY`.

    Returns:
      The bot's user, or `None` while no shard has connected.
    """
    for answer in await self._ask_all("me"):
      if isinstance(answer, dict):
        return self._make(User, answer)
    return None

  async def guilds(self) -> AsyncIterator[Guild]:
    """Every guild the bot is in that a connected shard holds, a page at a time:
    `async for guild in ctx.state.guilds()`. Only one page is held at once, however many
    guilds there are; shards are read one after another, each in id order.

    Yields:
      The guilds (without their roles and channels; read those with `roles` and
      `channels`). A guild whose shard is down is missing.
    """
    try:
      count = await self._control.shard_count()
    except RoutingError:
      return
    for shard in range(count):
      async for payload in self._pages(shard, "guilds", GUILD_PAGE):
        yield self._make(Guild, payload)

  async def _pages(
    self, shard: int, operation: str, size: int, **arguments: JsonValue
  ) -> AsyncIterator[dict[str, JsonValue]]:
    """The items of a long list from one shard. The next page is asked for before this
    one is decoded and read (the shard says where it starts in a header), so the shard
    builds it while the reader works; only that one page is ever on its way."""

    def ask(after: str | None) -> asyncio.Future[Reply | None]:
      body = to_json(
        {"operation": f"{operation}_page", "after": after, "limit": size, **arguments}
      )
      return asyncio.ensure_future(self._request(shard, body))

    pending: asyncio.Future[Reply | None] | None = ask(None)
    try:
      while pending is not None:
        reply = await pending
        pending = None
        following = (
          None if reply is None else reply.headers.get(subjects.NEXT_PAGE_HEADER)
        )
        if following:
          pending = ask(following)
          # Send it now: decoding and reading this page keep the event loop busy, and the
          # request would otherwise wait for them. One turn queues it; flush puts it on
          # the wire.
          await asyncio.sleep(0)
          await self.runtime.nats.flush()
        page = None if reply is None else from_json(reply.data)
        if not isinstance(page, dict):
          return  # nobody serves the shard
        items = page.get("items")
        for item in items if isinstance(items, list) else []:
          if isinstance(item, dict):
            yield item
    finally:
      if pending is not None:
        pending.cancel()  # the reader stopped early: the page asked for is not needed

  async def _request(self, shard_id: int, body: bytes) -> Reply | None:
    """A raw question to one shard: the reply, or None if nobody serves the shard."""
    try:
      return await self.runtime.request(
        subjects.state(shard_id), body, timeout=self._control.timeout
      )
    except NoRespondersError, NatsTimeoutError:
      return None

  async def _guild_pages(
    self, guild_id: int | str, operation: str, size: int
  ) -> AsyncIterator[dict[str, JsonValue]]:
    try:
      shard = await self._control.shard_for(int(guild_id))
    except RoutingError:
      return
    async for item in self._pages(shard, operation, size, guild_id=str(guild_id)):
      yield item

  async def _list[T](
    self, guild: int | str, operation: str, view: type[T], **more: Any
  ) -> list[T] | None:
    found = await self._ask_guild(guild, operation)
    if not isinstance(found, list):
      return None
    return [self._make(view, {**more, **p}) for p in found if isinstance(p, dict)]

  async def members(self, guild_id: int | str) -> AsyncIterator[Member]:
    """Every member of the guild that the shard holds, each with its user, a page at a
    time: `async for member in ctx.state.members(guild_id)`. Only one page is held at once,
    so a guild of millions costs what one page does.

    Args:
      guild_id: The server's id.

    Yields:
      The members, in id order (none while the guild is not held). With the
      `guild_members` intent this is everyone; without it, the people the shard has seen.
      Someone who joins while you read may or may not be included.
    """
    async for payload in self._guild_pages(guild_id, "members", MEMBER_PAGE):
      yield self._make(Member, {**payload, "guild_id": str(guild_id)})

  async def threads(self, guild_id: int | str) -> AsyncIterator[Channel]:
    """The active threads of the guild, a page at a time (none while it is not held)."""
    async for payload in self._guild_pages(guild_id, "threads", THREAD_PAGE):
      yield self._make(Channel, {"guild_id": str(guild_id), **payload})

  async def emojis(self, guild_id: int | str) -> list[GuildEmoji] | None:
    """The custom emojis of the guild (`None` while the guild is not held)."""
    return await self._list(guild_id, "emojis", GuildEmoji)

  async def stickers(self, guild_id: int | str) -> list[Sticker] | None:
    """The custom stickers of the guild (`None` while the guild is not held)."""
    return await self._list(guild_id, "stickers", Sticker)

  async def stage_instances(self, guild_id: int | str) -> list[StageInstance] | None:
    """The live stages of the guild (`None` while the guild is not held)."""
    return await self._list(guild_id, "stage_instances", StageInstance)

  async def scheduled_events(self, guild_id: int | str) -> list[ScheduledEvent] | None:
    """The scheduled events of the guild (`None` while the guild is not held)."""
    return await self._list(guild_id, "scheduled_events", ScheduledEvent)

  async def voice_states(self, guild_id: int | str) -> AsyncIterator[VoiceState]:
    """Everyone in voice in the guild, a page at a time (none while it is not held)."""
    async for payload in self._guild_pages(guild_id, "voice_states", VOICE_PAGE):
      yield self._make(VoiceState, {"guild_id": str(guild_id), **payload})

  async def voice_state(
    self, guild_id: int | str, user_id: int | str
  ) -> VoiceState | None:
    """Where one user is in voice, or `None` if they are not (or the guild is not held)."""
    found = await self._ask_guild(guild_id, "voice_state", user_id=str(user_id))
    if not isinstance(found, dict):
      return None
    return self._make(VoiceState, {"guild_id": str(guild_id), **found})

  async def presence(self, guild_id: int | str, user_id: int | str) -> Presence | None:
    """A user's status and activities in the guild (needs the `guild_presences` intent)."""
    found = await self._ask_guild(guild_id, "presence", user_id=str(user_id))
    if not isinstance(found, dict):
      return None
    return self._make(Presence, {"guild_id": str(guild_id), **found})

  async def mutual_guilds(self, user_id: int | str) -> list[KnownGuild]:
    """The guilds the shards know this user to be in, each with `member()` for the user
    there. Like discord.py's `User.mutual_guilds` this is computed from what is held, so
    it is only the members the shards have seen (the member list needs the
    `guild_members` intent), and a guild whose shard is down is missing."""
    guilds: list[KnownGuild] = []
    for answer in await self._ask_all("guilds_of", user_id=str(user_id)):
      for item in answer if isinstance(answer, list) else []:
        if not isinstance(item, dict):
          continue
        if not isinstance(guild_payload := item.get("guild"), dict):
          # A shard of an older version answers the guild alone.
          guilds.append(KnownGuild(self._make(Guild, item), str(user_id), self))
          continue
        guild = self._make(Guild, guild_payload)
        member_payload = item.get("member")
        member = (
          self._make(Member, {**member_payload, "guild_id": guild.id})
          if isinstance(member_payload, dict)
          else None
        )
        guilds.append(KnownGuild(guild, str(user_id), self, member))
    return guilds

  async def member(self, guild_id: int | str, user_id: int | str) -> Member | None:
    """A guild member, with its `user` filled in. A user is a different member in each
    guild, and the same user in all of them."""
    payload = await self._ask_guild(guild_id, "member", user_id=str(user_id))
    if not isinstance(payload, dict):
      return None
    return self._make(Member, {**payload, "guild_id": str(guild_id)})

  async def permissions(
    self,
    guild_id: int | str,
    user_id: int | str,
    channel_id: int | str | None = None,
  ) -> Permissions | None:
    """A member's effective permissions, in a channel if given; None unless the guild,
    its roles, the member (and the channel) are all held."""
    guild = await self.guild(guild_id)
    roles = await self.roles(guild_id)
    member = await self.member(guild_id, user_id)
    if guild is None or roles is None or member is None:
      return None
    channel = None
    if channel_id is not None:
      channel = await self.channel(channel_id, guild_id)
      if channel is not None and channel.type in THREAD_TYPES:
        # A thread has no overwrites of its own: it takes its parent channel's.
        channel = (
          None
          if channel.parent_id is None
          else await self.channel(channel.parent_id, guild_id)
        )
      if channel is None:
        return None
    return compute_permissions(
      str(guild_id), guild.owner_id, roles, member, str(user_id), channel
    )

  # Asking the shards -----------------------------------------------------------

  def _make[T](self, view: type[T], payload: Any) -> T:
    """A view of a payload, bound to the context so its actions work."""
    made = view.model_validate(payload)  # type: ignore[attr-defined]
    return made.bind(self._context) if self._context is not None else made  # type: ignore[attr-defined]

  async def _ask(
    self, shard_id: int, operation: str, **arguments: JsonValue
  ) -> JsonValue:
    """One question to one shard's connection: its answer, or None if there is none."""
    body = to_json({"operation": operation, **arguments})
    try:
      reply = await self.runtime.request(
        subjects.state(shard_id), body, timeout=self._control.timeout
      )
    except NoRespondersError, NatsTimeoutError:
      return None  # nobody serves that shard right now
    return from_json(reply.data)

  async def _ask_guild(
    self, guild_id: int | str, operation: str, **arguments: JsonValue
  ) -> JsonValue:
    """A question about one guild, asked of the one shard that holds it."""
    try:
      shard_id = await self._control.shard_for(int(guild_id))
    except RoutingError:
      return None
    return await self._ask(shard_id, operation, guild_id=str(guild_id), **arguments)

  async def _ask_all(self, operation: str, **arguments: JsonValue) -> list[JsonValue]:
    """A question asked of every shard at once; the answers of those that gave one."""
    try:
      count = await self._control.shard_count()
    except RoutingError:
      return []
    answers = await asyncio.gather(
      *(self._ask(shard, operation, **arguments) for shard in range(count))
    )
    return [answer for answer in answers if answer is not None]

  async def _where(
    self, kind: str, object_id: int | str
  ) -> tuple[str, dict[str, JsonValue]] | None:
    """An object with a globally unique id (a channel, a role): its guild and payload."""
    for answer in await self._ask_all(kind, id=str(object_id)):
      if isinstance(answer, dict) and isinstance(
        payload := answer.get("payload"), dict
      ):
        return str(answer["guild_id"]), payload
    return None


def compute_permissions(
  guild_id: str,
  owner_id: str | None,
  roles: list[Role],
  member: Member,
  user_id: str,
  channel: Channel | None = None,
) -> Permissions:
  """Discord's permission algorithm: roles, administrator, then overwrites."""
  return Permissions(_compute(guild_id, owner_id, roles, member, user_id, channel))


def _compute(
  guild_id: str,
  owner_id: str | None,
  roles: list[Role],
  member: Member,
  user_id: str,
  channel: Channel | None,
) -> int:
  if owner_id is not None and owner_id == user_id:
    return ALL_PERMISSIONS
  by_id = {role.id: role for role in roles}
  base = int(by_id[guild_id].permissions) if guild_id in by_id else 0
  for role_id in member.roles:
    if role_id in by_id:
      base |= int(by_id[role_id].permissions)
  if base & ADMINISTRATOR:
    return ALL_PERMISSIONS
  if channel is None:
    return base
  overwrites = {item.id: item for item in channel.permission_overwrites}
  value = base
  everyone = overwrites.get(guild_id)
  if everyone is not None:
    value = (value & ~int(everyone.deny)) | int(everyone.allow)
  allow = deny = 0
  for role_id in member.roles:
    if (overwrite := overwrites.get(role_id)) is not None:
      allow |= int(overwrite.allow)
      deny |= int(overwrite.deny)
  value = (value & ~deny) | allow
  if (own := overwrites.get(user_id)) is not None:
    value = (value & ~int(own.deny)) | int(own.allow)
  return value


__all__ = (
  "ALL_PERMISSIONS",
  "DiscordState",
  "KnownGuild",
  "compute_permissions",
)

"""The interaction a handler receives, and every way to answer it.

Two layers, as in hikari. The low-level calls (`create_initial_response`,
`create_followup`, `edit_initial_response`, `delete_initial_response`) are one
Discord request each, named in Discord's vocabulary; they record what they sent
but never decide or refuse. The high-level calls (`respond`, `defer`,
`edit_response`, `delete_response`, `update_message`, `modal`, `autocomplete`)
read the interaction's state, pick the right low-level call, and raise a clear
error for a sequence Discord would reject.
"""

import asyncio
import json
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from functools import cached_property
from typing import TYPE_CHECKING, Any

from pydantic import JsonValue

from micro.discord.colour import Colour
from micro.discord.enums import InteractionType
from micro.discord.objects import Attachment, Channel, Member, Message, Role, User
from micro.discord.ui import (
  EPHEMERAL,
  IS_COMPONENTS_V2,
  Draft,
  Json,
  Modal,
  Upload,
)
from micro.errors import MicroError

from ._application import Context
from ._commands import Choice

if TYPE_CHECKING:
  from micro.discord import DiscordHTTPClient
  from micro.discord.http_service import DiscordHTTPFile
  from micro.discord.refs import ChannelRef, GuildRef, MemberRef, MessageRef, UserRef
  from micro.service import Service


TOKEN_LIFETIME = 15 * 60
_DISCORD_EPOCH_MS = 1420070400000
"""Discord interaction tokens stay valid for 15 minutes."""


class ResponseType(IntEnum):
  """Discord's interaction callback types."""

  MESSAGE_CREATE = 4
  DEFERRED_MESSAGE_CREATE = 5
  DEFERRED_MESSAGE_UPDATE = 6
  MESSAGE_UPDATE = 7
  AUTOCOMPLETE = 8
  MODAL = 9


type InputValue = str | bool | list[str] | Colour | None
"""What one modal field holds; see `Interaction.inputs`."""

CHECKBOX = 23
COLOR_PICKER = 28
_MULTI = frozenset({3, 5, 6, 7, 8, 19, 22})
"""Component types that submit a list: selects, file upload, checkbox group."""


def _submitted(components: Sequence[Any] | None) -> Iterator[Mapping[str, Any]]:
  """Every field of a modal submission, through rows, labels and containers."""
  for item in components or ():
    if not isinstance(item, Mapping):
      continue
    if "custom_id" in item:
      yield item
    if isinstance(item.get("component"), Mapping):
      yield from _submitted([item["component"]])
    yield from _submitted(item.get("components"))


@dataclass(frozen=True)
class Resolved:
  """Discord's lookup table for the ids in an interaction, as typed objects."""

  users: dict[str, User] = field(default_factory=dict)
  members: dict[str, Member] = field(default_factory=dict)
  roles: dict[str, Role] = field(default_factory=dict)
  channels: dict[str, Channel] = field(default_factory=dict)
  attachments: dict[str, Attachment] = field(default_factory=dict)
  messages: dict[str, Message] = field(default_factory=dict)

  @classmethod
  def parse(
    cls, data: Mapping[str, Any] | None, guild_id: str | None = None
  ) -> Resolved:
    """Build a `Resolved` from Discord's `resolved` object (None gives an empty one);
    `guild_id` is the server it happened in, which its members belong to."""
    data = data or {}
    raw_users = data.get("users") or {}
    users = {k: User.model_validate(v) for k, v in raw_users.items()}
    members = {
      k: Member.model_validate(
        {**v, "user": v.get("user") or raw_users.get(k), "guild_id": guild_id}
      )
      for k, v in (data.get("members") or {}).items()
    }
    return cls(
      users=users,
      members=members,
      roles={
        k: Role.model_validate({**v, "guild_id": guild_id})
        for k, v in (data.get("roles") or {}).items()
      },
      channels={
        k: Channel.model_validate(v) for k, v in (data.get("channels") or {}).items()
      },
      attachments={
        k: Attachment.model_validate(v)
        for k, v in (data.get("attachments") or {}).items()
      },
      messages={
        k: Message.model_validate(v) for k, v in (data.get("messages") or {}).items()
      },
    )


REPLY_KEY = "micro_reply"
"""Set by `InteractionEndpoint` on an interaction it is holding open: the NATS subject
on which the first response is the HTTP response Discord is waiting for."""


def uploads(files: Sequence[Upload]) -> tuple[DiscordHTTPFile, ...]:
  """Files as the multipart parts Discord reads: `files[0]`, `files[1]`, ..."""
  if not files:
    return ()
  from micro.discord.http_service import DiscordHTTPFile

  return tuple(
    DiscordHTTPFile(
      field=f"files[{index}]",
      filename=file.name,
      data=file.data,
      content_type=file.content_type,
    )
    for index, file in enumerate(files)
  )


async def respond_initially(
  http: DiscordHTTPClient,
  payload: Mapping[str, Any],
  body: Json,
  files: Sequence[Upload] = (),
) -> None:
  """Send an interaction's first response.

  Interactions from the Gateway are answered with Discord's callback endpoint.
  One that arrived over HTTP (see `InteractionEndpoint`) is answered in the
  reply to that very request, which the endpoint is holding open; that reply is
  JSON, so it cannot carry `files` (see `Interaction.respond`, which sends them
  right after acknowledging).
  """
  reply = payload.get(REPLY_KEY)
  if isinstance(reply, str):
    if files:
      raise InvalidResponse(
        "An interaction received over HTTP cannot take files in its first response."
      )
    await http.runtime.nats.publish(reply, json.dumps(body).encode())
    return
  await http.call(
    "create_interaction_response",
    path={"interaction_id": payload["id"], "interaction_token": payload["token"]},
    body=body,
    files=uploads(files),
  )


class InteractionState(StrEnum):
  """What has been sent for an interaction so far."""

  NEW = "not answered yet"
  DEFERRED_MESSAGE = "deferred in message mode"
  DEFERRED_UPDATE = "deferred in update mode"
  MESSAGE = "answered with a new message"
  UPDATED = "answered by updating its message"
  AUTOCOMPLETE = "answered with autocomplete choices"
  MODAL = "answered with a modal"


_AFTER = {
  ResponseType.MESSAGE_CREATE: InteractionState.MESSAGE,
  ResponseType.DEFERRED_MESSAGE_CREATE: InteractionState.DEFERRED_MESSAGE,
  ResponseType.DEFERRED_MESSAGE_UPDATE: InteractionState.DEFERRED_UPDATE,
  ResponseType.MESSAGE_UPDATE: InteractionState.UPDATED,
  ResponseType.AUTOCOMPLETE: InteractionState.AUTOCOMPLETE,
  ResponseType.MODAL: InteractionState.MODAL,
}


class InteractionExpired(MicroError, RuntimeError):
  """The interaction's 15-minute token expired; it can no longer be answered."""


class AlreadyResponded(MicroError, RuntimeError):
  """The interaction already has its one initial response."""


class InvalidResponse(MicroError, RuntimeError):
  """This response does not fit the interaction's type or state."""


class Submitted:
  """What the user sent with an interaction: the options of a command, the values of a
  select, the fields of a modal, and the users, roles, channels and files they refer to.
  Read it from `ctx.submitted`."""

  def __init__(
    self, data: Mapping[str, Any], guild_id: str | None, context: Any = None
  ) -> None:
    self._data = data
    self._guild_id = guild_id
    self._context = context

  def _bound[T](self, items: list[T]) -> list[T]:
    """The objects, bound to the context so their actions work."""
    if self._context is None:
      return items
    return [item.bind(self._context) for item in items]  # type: ignore[attr-defined]

  @property
  def options(self) -> dict[str, str | int | float | bool]:
    """A command's submitted options by name (subcommand options included).

    Raw values: ids stay strings, see `resolved` for the entities they name.
    """
    values: dict[str, str | int | float | bool] = {}

    def collect(options: Any) -> None:
      for item in options or ():
        if "value" in item:
          values[item["name"]] = item["value"]
        else:
          collect(item.get("options"))

    collect(self._data.get("options"))
    return values

  @property
  def values(self) -> list[str]:
    """Selected values of a select menu interaction."""
    return list(self._data.get("values") or [])

  @property
  def inputs(self) -> dict[str, InputValue]:
    """Everything a modal submission holds, by custom_id.

    Text inputs and radio groups give a string (None: nothing chosen), selects,
    checkbox groups and file uploads a list of strings (ids, for the entity selects
    and uploads: see `users`, `roles`, `channels`, `attachments`), a checkbox a bool,
    a colour picker a `Colour` (None: nothing chosen).
    """
    found: dict[str, InputValue] = {}
    for component in _submitted(self._data.get("components")):
      key = component["custom_id"]
      kind = component.get("type")
      if kind in _MULTI:
        found[key] = [str(item) for item in component.get("values") or []]
      elif kind == CHECKBOX:
        found[key] = bool(component.get("value"))
      elif kind == COLOR_PICKER:
        value = component.get("value")
        found[key] = None if value is None else Colour(value)
      else:
        found[key] = component.get("value")
    return found

  @property
  def fields(self) -> dict[str, str]:
    """The text inputs and radio groups of a modal submission, as strings."""
    return {
      key: value or ""
      for key, value in self.inputs.items()
      if not isinstance(value, bool | list | Colour)
    }

  def choices(self, custom_id: str | None = None) -> list[str]:
    """What a select, checkbox group or upload picked: raw values, or ids.

    Without a `custom_id`, the select a button-like interaction came from.
    """
    if custom_id is None:
      return self.values
    value = self.inputs.get(custom_id)
    return list(value) if isinstance(value, list) else []

  @cached_property
  def resolved(self) -> Resolved:
    """The users, members, roles, channels, attachments and messages the
    interaction's selected values or options refer to."""
    return Resolved.parse(self._data.get("resolved"), self._guild_id)

  def users(self, custom_id: str | None = None) -> list[User]:
    """The users picked in a user or mentionable select."""
    return self._bound(
      [
        self.resolved.users[i]
        for i in self.choices(custom_id)
        if i in self.resolved.users
      ]
    )

  def members(self, custom_id: str | None = None) -> list[Member]:
    """The picked users as guild members, where Discord resolved them."""
    return self._bound(
      [
        self.resolved.members[i]
        for i in self.choices(custom_id)
        if i in self.resolved.members
      ]
    )

  def roles(self, custom_id: str | None = None) -> list[Role]:
    """The roles picked in a role or mentionable select."""
    return self._bound(
      [
        self.resolved.roles[i]
        for i in self.choices(custom_id)
        if i in self.resolved.roles
      ]
    )

  def channels(self, custom_id: str | None = None) -> list[Channel]:
    """The channels picked in a channel select."""
    return self._bound(
      [
        self.resolved.channels[i]
        for i in self.choices(custom_id)
        if i in self.resolved.channels
      ]
    )

  def attachments(self, custom_id: str | None = None) -> list[Attachment]:
    """The files uploaded to a file upload field."""
    found = self.resolved.attachments
    return self._bound([found[i] for i in self.choices(custom_id) if i in found])


class Interaction:
  """One routed interaction plus its response API.

  `respond` answers it: the first call is the initial response, a call after a
  message-mode `defer(thinking=True)` fills in the deferred message, and later
  calls are follow-ups. `defer()` acknowledges silently for components (update
  mode) and shows "thinking..." for commands. `update_message` edits the message
  a component sits on, and fails if the interaction was deferred in message
  mode, because the pending message is then a new one.
  """

  def __init__(
    self,
    payload: Mapping[str, Any],
    http: DiscordHTTPClient,
    *,
    received: float | None = None,
    service: Service | None = None,
  ) -> None:
    self.payload = payload
    """The interaction exactly as Discord sent it (a dict)."""
    self.http = http
    """The HTTP client this interaction answers through."""
    self.context = Context(
      http, service=service, application_id=payload.get("application_id")
    )
    """The `Context`: `interaction.context.api` calls Discord and `.state` reads what the
    Gateway knows. Handlers usually ask for it directly: `(ctx: Context, interaction: Interaction)`."""
    self.received = time.monotonic() if received is None else received
    """When Micro received it (a monotonic clock): what `expired` measures from."""
    self.created_at: float = ((int(payload["id"]) >> 22) + _DISCORD_EPOCH_MS) / 1000
    """When Discord created the interaction (from its ID), as a Unix time."""
    self.route: Mapping[str, Any] = {}
    """What the matched `Route` extracted from the custom ID (`components.match`)."""
    self.id: str = payload["id"]
    """The interaction's id."""
    self.token: str = payload["token"]
    """Its token, valid for 15 minutes: what answers it."""
    self.application_id: str = payload["application_id"]
    """The application (your bot) it is for."""
    self.type = InteractionType(payload["type"])
    """What the user did: a command, a component, a modal submit, an autocomplete."""
    self.data: Mapping[str, Any] = payload.get("data") or {}
    """Discord's raw `data` for it: `ctx.submitted` reads this for you."""
    self.guild_id: str | None = payload.get("guild_id")
    """The server it happened in (None in a DM)."""
    self.channel_id: str | None = payload.get("channel_id") or (
      (payload.get("channel") or {}).get("id")
    )
    """The channel it happened in."""
    self.locale: str | None = payload.get("locale")
    """The user's language, e.g. `en-US`."""
    member = payload.get("member")
    self.member: Member | None = (
      Member.model_validate({**member, "guild_id": self.guild_id}) if member else None
    )
    """Who acted, as a member of the server (None in a DM)."""
    user = payload.get("user") or (member or {}).get("user")
    self.user: User = User.model_validate(user or {"id": "0"})
    """Who acted: the same person in every server."""
    message = payload.get("message")
    self.message: Message | None = Message.model_validate(message) if message else None
    """The message a component sits on (None for commands and modals)."""
    self.member = self.member.bind(self.context) if self.member else None
    self.user = self.user.bind(self.context)
    self.message = self.message.bind(self.context) if self.message else None
    self.state = InteractionState.NEW
    """What has been sent so far: `NEW` until the first response, then `MESSAGE`,
    `DEFERRED_MESSAGE`, `UPDATED`, `MODAL` and so on. `responded` and `deferred` read it."""
    self._lock = asyncio.Lock()

  # Introspection ---------------------------------------------------------------

  @property
  def custom_id(self) -> str | None:
    """The custom id of the component or modal, or None for a command."""
    return self.data.get("custom_id")

  @property
  def command_name(self) -> str | None:
    """The invoked command's name (the top-level one for subcommands)."""
    return (
      self.data.get("name")
      if self.type
      in (
        InteractionType.APPLICATION_COMMAND,
        InteractionType.APPLICATION_COMMAND_AUTOCOMPLETE,
      )
      else None
    )

  @cached_property
  def submitted(self) -> Submitted:
    """What the user sent: `options`, `values`, `fields`, `choices()`, `users()`, ..."""
    return Submitted(self.data, self.guild_id, self.context)

  # The rest of Discord, from here ----------------------------------------------------

  @property
  def channel_ref(self) -> ChannelRef:
    """This interaction's channel, to send to, pin in, start a thread from, ..."""
    if self.channel_id is None:
      raise ValueError("This interaction has no channel.")
    return self.context.api.channel(self.channel_id)

  @property
  def guild_ref(self) -> GuildRef:
    """This interaction's server: ban, roles, channels, emojis, events, ..."""
    if self.guild_id is None:
      raise ValueError("This interaction did not happen in a server.")
    return self.context.api.guild(self.guild_id)

  @property
  def user_ref(self) -> UserRef:
    """The user who triggered this, to direct-message and so on."""
    return self.context.api.user(self.user.id)

  @property
  def member_ref(self) -> MemberRef:
    """The triggering user as a member of this server: kick, timeout, roles, ..."""
    if self.guild_id is None:
      raise ValueError("This interaction did not happen in a server.")
    return self.context.api.member(self.guild_id, self.user.id)

  @property
  def message_ref(self) -> MessageRef:
    """The message a component is on (edit it, pin it, react, start a thread, ...)."""
    if self.message is None or self.channel_id is None:
      raise ValueError("This interaction did not come from a message.")
    return self.context.api.message(self.channel_id, self.message.id)

  @property
  def age(self) -> float:
    """Seconds since Discord created the interaction (needs a sane clock)."""
    return max(0.0, time.time() - self.created_at)

  @property
  def expired(self) -> bool:
    """Whether the interaction token (valid 15 minutes) has expired."""
    return time.monotonic() - self.received >= TOKEN_LIFETIME

  @property
  def responded(self) -> bool:
    """Whether an initial response has been sent."""
    return self.state is not InteractionState.NEW

  @property
  def deferred(self) -> bool:
    """Whether the interaction was deferred and not yet answered."""
    return self.state in (
      InteractionState.DEFERRED_MESSAGE,
      InteractionState.DEFERRED_UPDATE,
    )

  # High level: state-aware -----------------------------------------------------

  async def respond(self, message: Draft) -> Message | None:
    """Answer the interaction with a message: a `Draft` (`Draft("plain text")`).

    The initial response when nothing was sent, the deferred message after a
    `defer(thinking=True)`, and a follow-up (returned) otherwise. An `Upload` shown
    by a component or an embed is attached by itself.

    Args:
      message: What to send.

    Returns:
      `None` for the initial response and for the deferred message; the follow-up
      `Message` that was sent otherwise.

    Raises:
      AlreadyResponded: The interaction was answered with a modal or autocomplete
        suggestions, which leave nothing to follow up on.
    """
    draft = Draft.of(message)
    files = draft.uploads
    body = draft.to_dict()
    async with self._lock:
      match self.state:
        case InteractionState.NEW:
          await self._initial(ResponseType.MESSAGE_CREATE, body, files)
          return None
        case InteractionState.DEFERRED_MESSAGE:
          await self._edit(body, files)
          return None
        case InteractionState.MODAL | InteractionState.AUTOCOMPLETE:
          raise AlreadyResponded(f"The interaction is {self.state.value}.")
        case _:
          return await self._followup(body, files)

  async def defer(self, *, thinking: bool = False, ephemeral: bool = False) -> None:
    """Acknowledge now and answer later.

    On a component (or a modal opened from one) this is silent update mode, so
    `update_message` and `respond` both work afterwards; `thinking=True` shows
    "thinking..." and the next `respond` fills it in. Commands always think.
    `ephemeral` applies to thinking deferrals only, because an update keeps the
    visibility of the message it edits.

    Args:
      thinking: Show "thinking..." now and fill it in with the next `respond`.
      ephemeral: Make the "thinking..." message visible only to the person who
        triggered the interaction.

    Raises:
      InvalidResponse: It is an autocomplete, which cannot be deferred.
    """
    if self.type is InteractionType.APPLICATION_COMMAND_AUTOCOMPLETE:
      raise InvalidResponse("Autocomplete interactions cannot be deferred.")
    async with self._lock:
      self._require(InteractionState.NEW, "defer")
      if (
        (
          (self.type is InteractionType.MESSAGE_COMPONENT)
          or (self.type is InteractionType.MODAL_SUBMIT)
        )
        and self.message
        and not thinking
      ):
        await self._initial(ResponseType.DEFERRED_MESSAGE_UPDATE)
      else:
        data: Json | None = {"flags": EPHEMERAL} if ephemeral else None
        await self._initial(ResponseType.DEFERRED_MESSAGE_CREATE, data)

  async def edit_response(self, message: Draft) -> None:
    """Edit the message this interaction answered with.

    A part of the `Draft` left as None stays as it is, an empty one clears it. Files
    are added to the message; `Draft(keep=[...])` says which of the existing ones stay.

    Args:
      message: What the message should become.
    """
    draft = Draft.of(message)
    files = draft.uploads
    body = draft.to_dict()
    async with self._lock:
      self._require_original("edit")
      await self._edit(body, files)

  async def delete_response(self) -> None:
    """Delete the message this interaction answered with."""
    async with self._lock:
      self._require_original("delete")
      await self._delete()

  async def update_message(self, message: Draft) -> None:
    """Edit the message a component was clicked on (see `edit_response`).

    Needs a source message: always there for components, and for modal submits
    only when the modal was opened from one. Fails after a message-mode defer
    or a new-message response, where the original is no longer that message.
    """
    if (
      not (
        (self.type is InteractionType.MESSAGE_COMPONENT)
        or (self.type is InteractionType.MODAL_SUBMIT)
      )
      or self.message is None
    ):
      raise InvalidResponse(
        "update_message() needs the message a component was clicked on, and this "
        "interaction has none; use respond() or edit_response()."
      )
    draft = Draft.of(message)
    files = draft.uploads
    body = draft.to_dict()
    async with self._lock:
      match self.state:
        case InteractionState.NEW:
          await self._initial(ResponseType.MESSAGE_UPDATE, body, files)
        case InteractionState.DEFERRED_UPDATE | InteractionState.UPDATED:
          await self._edit(body, files)
        case InteractionState.DEFERRED_MESSAGE:
          raise InvalidResponse(
            "update_message() after defer(thinking=True): the pending message is "
            "a new one. Use respond(), or defer() without thinking."
          )
        case _:
          raise InvalidResponse(
            f"update_message() but the interaction is {self.state.value}; "
            "use edit_response() to change what it sent."
          )

  async def modal(self, modal: Modal) -> None:
    """Show a modal; it must be the initial response.

    Args:
      modal: The form to show. Its `custom_id` routes the submission.
    """
    if (self.type is InteractionType.MODAL_SUBMIT) or (
      self.type is InteractionType.APPLICATION_COMMAND_AUTOCOMPLETE
    ):
      raise InvalidResponse("A modal cannot answer a modal submit or an autocomplete.")
    async with self._lock:
      self._require(InteractionState.NEW, "show a modal", AlreadyResponded)
      await self._initial(ResponseType.MODAL, modal.to_dict())

  async def autocomplete(self, choices: Sequence[Choice | str | int | float]) -> None:
    """Send autocomplete suggestions (at most 25, Discord's limit).

    Args:
      choices: The suggestions: `Choice`s, or plain values that are shown as they are.
    """
    if not (self.type is InteractionType.APPLICATION_COMMAND_AUTOCOMPLETE):
      raise InvalidResponse("Suggestions only answer autocomplete interactions.")
    if len(choices) > 25:
      raise ValueError("Discord accepts at most 25 autocomplete choices.")
    items: list[JsonValue] = [
      (choice if isinstance(choice, Choice) else Choice(str(choice), choice)).to_dict()
      for choice in choices
    ]
    async with self._lock:
      self._require(InteractionState.NEW, "send suggestions", AlreadyResponded)
      await self._initial(ResponseType.AUTOCOMPLETE, {"choices": items})

  # Plumbing (callers hold the lock) --------------------------------------------

  def _check(self) -> None:
    if self.expired:
      raise InteractionExpired(
        f"Interaction {self.id} is older than 15 minutes and can no longer be answered."
      )

  def _require(
    self,
    state: InteractionState,
    action: str,
    error: type[MicroError] = AlreadyResponded,
  ) -> None:
    if self.state is not state:
      raise error(f"Cannot {action}: the interaction is {self.state.value}.")

  def _require_original(self, action: str) -> None:
    if self.state in (
      InteractionState.NEW,
      InteractionState.MODAL,
      InteractionState.AUTOCOMPLETE,
    ):
      raise InvalidResponse(
        f"Cannot {action} the response: the interaction is {self.state.value}."
      )

  async def _initial(
    self,
    kind: ResponseType,
    data: Json | None = None,
    files: Sequence[Upload] = (),
  ) -> None:
    self._check()
    if files and isinstance(self.payload.get(REPLY_KEY), str):
      await self._initial_then_files(kind, data or {}, files)
      return
    body: Json = {"type": int(kind)}
    if data is not None:
      body["data"] = data
    await respond_initially(self.http, self.payload, body, files)
    self.state = _AFTER[kind]

  async def _initial_then_files(
    self, kind: ResponseType, data: Json, files: Sequence[Upload]
  ) -> None:
    """An interaction received over HTTP is answered in a JSON reply, which cannot
    carry files: acknowledge in that reply, then put the message in place."""
    if kind is ResponseType.MESSAGE_UPDATE:
      await self._initial(ResponseType.DEFERRED_MESSAGE_UPDATE)
    elif kind is ResponseType.MESSAGE_CREATE:
      flags = data.get("flags")
      hidden = isinstance(flags, int) and flags & EPHEMERAL
      await self._initial(
        ResponseType.DEFERRED_MESSAGE_CREATE, {"flags": EPHEMERAL} if hidden else None
      )
    else:
      raise InvalidResponse("Only a message can carry files.")
    await self._edit(data, files)

  async def _followup(self, body: Json, files: Sequence[Upload] = ()) -> Message:
    self._check()
    result = await self.http.call(
      "execute_webhook",
      path={"webhook_id": self.application_id, "webhook_token": self.token},
      query={"wait": True},
      body=body,
      files=uploads(files),
    )
    return Message.model_validate(result)

  async def _edit(self, body: Json, files: Sequence[Upload] = ()) -> None:
    self._check()
    await self.http.call(
      "update_original_webhook_message",
      path={"webhook_id": self.application_id, "webhook_token": self.token},
      body=_editable(body),
      files=uploads(files),
    )
    if self.state is InteractionState.DEFERRED_MESSAGE:
      self.state = InteractionState.MESSAGE
    elif self.state is InteractionState.DEFERRED_UPDATE:
      self.state = InteractionState.UPDATED

  async def _delete(self) -> None:
    self._check()
    await self.http.call(
      "delete_original_webhook_message",
      path={"webhook_id": self.application_id, "webhook_token": self.token},
    )


def _editable(body: Json) -> Json:
  """A message body as an edit: of its flags only "components v2" can be set by one
  (whether a message is ephemeral was decided when it was created)."""
  flags = body.get("flags")
  if flags is None:
    return body
  kept = flags & IS_COMPONENTS_V2 if isinstance(flags, int) else 0
  edited = {key: value for key, value in body.items() if key != "flags"}
  if kept:
    edited["flags"] = kept
  return edited

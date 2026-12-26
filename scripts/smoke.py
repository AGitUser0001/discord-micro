"""End-to-end smoke test: the whole Micro stack against scripts/fake_discord.py.

    uv run python scripts/smoke.py            # everything
    uv run python scripts/smoke.py sync       # only scenarios whose name contains "sync"

Boots a real nats-server, the real Gateway worker (hikari's own websocket
client), HTTP worker, interaction router, command sync, and a small service,
then drives them the way Discord would. Exit status is the number of failures.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, Self, cast

sys.path.insert(0, str(Path(__file__).parent))

import hikari
from fake_discord import FakeDiscord
from nats.js.api import StorageType
from pydantic import BaseModel, JsonValue

from micro import subjects
from micro.discord import Context, DiscordHTTPClient, DiscordHTTPWorker, Message
from micro.discord.enums import ButtonStyle, ChannelType, TextInputStyle
from micro.discord.filters import all_of, content_startswith, ignore_bots
from micro.discord.interactions import (
  Choice,
  Commands,
  CommandSync,
  Components,
  CustomId,
  Interaction,
  InteractionRouter,
  Modals,
  Route,
  RuntimeCommands,
  option,
)
from micro.discord.ui import Button, Draft, Modal, TextInput
from micro.gateway import GatewayWorker
from micro.runtime import Runtime
from micro.schemas import events
from micro.service import Service

TOKEN = (
  "MTAw.Gabcde." + "x" * 27
)  # the first segment is base64("100"), the application ID
ROOT = Path(__file__).resolve().parent.parent


class Wave(BaseModel):
  name: str


WAVE = CustomId("smoke.wave", Wave)
FEEDBACK = CustomId("smoke.feedback")


class App:
  """A small service covering the main interaction shapes."""

  def __init__(self, *, guild_commands: tuple[int, ...] = ()) -> None:
    self.feedback: list[str] = []
    self.service = service = Service("smoke")
    commands = Commands(service)
    components = Components(service)
    modals = Modals(service)

    @service.listen(
      events.MESSAGE_CREATE, when=all_of(ignore_bots, content_startswith("!ping"))
    )
    async def ping(ctx: Context, message: Message) -> None:
      api = DiscordHTTPClient(service.runtime).api
      (
        await api.channel(message.channel_id).send(Draft("pong", reply_to=message.id))
      ).unwrap()

    @commands.slash("hello", description="Say hello")
    async def hello(
      ctx: Context, interaction: Interaction, name: str = "world"
    ) -> None:
      await interaction.respond(
        Draft(
          f"Hello, {name}!",
          components=[Button("Wave back", custom_id=WAVE.encode(Wave(name=name)))],
        )
      )

    @components.match(WAVE)
    async def wave(ctx: Context, interaction: Interaction, state: Wave) -> None:
      await interaction.respond(
        Draft(f"{interaction.user.display_name} waves at {state.name}.", ephemeral=True)
      )

    @commands.slash("feedback", description="Open a modal")
    async def ask(ctx: Context, interaction: Interaction) -> None:
      await interaction.modal(
        Modal(
          FEEDBACK.encode(),
          "Feedback",
          [TextInput("text", "Thoughts", style=TextInputStyle.PARAGRAPH)],
        )
      )

    @modals.match(FEEDBACK)
    async def got(ctx: Context, interaction: Interaction) -> None:
      self.feedback.append(interaction.submitted.fields["text"])
      await interaction.respond(Draft("Thanks!", ephemeral=True))

    @commands.slash("slow", description="Defer, then answer")
    async def slow(ctx: Context, interaction: Interaction) -> None:
      await interaction.defer()
      await asyncio.sleep(0.2)
      await interaction.respond(Draft("done"))

    self.dynamic = RuntimeCommands(service)

    @self.dynamic.handler
    async def custom(ctx: Context, interaction: Interaction) -> None:
      await interaction.respond(
        Draft(
          f"{interaction.command_name}@{interaction.guild_id} {interaction.submitted.options}"
        )
      )

    if guild_commands:
      guilded = Commands(service, guild_ids=guild_commands)

      @guilded.slash("guilded", description="Only in some guilds")
      async def only(ctx: Context, interaction: Interaction) -> None:
        await interaction.respond(Draft("guilded"))


def free_port() -> int:
  with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    return sock.getsockname()[1]


async def wait_listening(port: int) -> None:
  """Return as soon as something accepts connections on the port."""
  while True:
    try:
      _, writer = await asyncio.open_connection("127.0.0.1", port)
    except OSError:
      await asyncio.sleep(0.02)
      continue
    writer.close()
    return


class Stack:
  """NATS, the fake Discord, and every Micro component, wired together."""

  def __init__(
    self,
    app: App,
    *,
    guilds: tuple[str, ...] = ("500",),
    intents: hikari.Intents | None = None,
    seed_intents: bool = True,
    first: Sequence[Any] = (),
    router: InteractionRouter | None = None,
    gateway: dict[str, Any] | None = None,
    extra_gateways: int = 0,
    members: dict[str, list[dict[str, Any]]] | None = None,
    presence_ttl: float = 10.0,
  ) -> None:
    self.presence_ttl = presence_ttl
    self.members = members or {}
    self.app = app
    self.first = tuple(first)
    self.router = router
    self.gateway = gateway or {}
    self.extra_gateways = extra_gateways
    self.intents = intents
    self.seed_intents = seed_intents
    self.guilds = guilds
    self.connection_events: list[dict[str, Any]] = []

  async def __aenter__(self) -> Self:
    self.fake = FakeDiscord(TOKEN, guilds=self.guilds)
    self.fake.members = self.members
    api = await self.fake.start()
    self._dir = tempfile.TemporaryDirectory()
    port = free_port()
    binary = shutil.which("nats-server") or str(ROOT / ".venv/bin/nats-server")
    self._nats = await asyncio.create_subprocess_exec(
      binary,
      "-js",
      "-p",
      str(port),
      "-sd",
      self._dir.name,
      stdout=asyncio.subprocess.DEVNULL,
      stderr=asyncio.subprocess.DEVNULL,
    )
    await wait_listening(port)
    self.runtime = Runtime(
      f"nats://127.0.0.1:{port}",
      name="smoke",
      storage=StorageType.MEMORY,
      presence_ttl=self.presence_ttl,
    )
    await self.runtime.__aenter__()

    async def note(message: Any) -> None:
      self.connection_events.append(json.loads(message.data))

    await self.runtime.nats.subscribe("micro.gateway.connection.>", cb=note)
    intents = self.intents or (
      hikari.Intents.ALL_UNPRIVILEGED | hikari.Intents.MESSAGE_CONTENT
    )
    self.sync = CommandSync()
    if self.seed_intents:
      from micro.gateway import GatewayControl

      # The 5 s between identifies is Discord's rule; the fake Discord has none.
      await GatewayControl(self.runtime).configure(
        intents=int(intents), identify_interval=0.1
      )
    await self.runtime.add(
      *self.first,
      DiscordHTTPWorker(TOKEN, api_url=api),
      GatewayWorker(TOKEN, api_url=api, **self.gateway),
      *(
        GatewayWorker(
          TOKEN,
          api_url=api,
          name=f"gateway{i}",
          **self.gateway,
        )
        for i in range(self.extra_gateways)
      ),
      self.router or InteractionRouter(),
      self.sync,
      self.app.service,
    )
    return self

  async def __aexit__(self, *error: object) -> None:
    try:
      # Close without draining: a graceful drain (handing shards to a peer, waiting
      # out leases) is what the tests that are about draining check themselves.
      await self.runtime.close()
    except Exception as exc:  # shutdown noise must not hide a result
      print(f"  (shutdown: {type(exc).__name__}: {exc})")
    self._nats.terminate()
    await self._nats.wait()
    await self.fake.stop()
    self._dir.cleanup()

  # Helpers ---------------------------------------------------------------------

  def names(self, scope: str = "global") -> list[str]:
    return sorted(c["name"] for c in self.fake.commands.get(scope, []))

  async def interact(
    self, payload: dict[str, Any], count: int = 1, timeout: float = 8.0
  ) -> list[Any]:
    """Send an interaction; return the fake Discord's calls for it once `count` arrived."""
    token = payload["token"]

    def mine() -> list[Any]:
      return [c for c in self.fake.calls if token in c.path]

    await self.fake.send(payload)
    await self.fake.until(lambda: len(mine()) >= count, timeout)
    await asyncio.sleep(0.1)
    return mine()


results: list[tuple[str, bool]] = []


_BEGAN = time.monotonic()


def check(name: str, ok: bool, detail: object = "") -> None:
  results.append((name, ok))
  when = f"{time.monotonic() - _BEGAN:5.1f}s " if os.environ.get("SMOKE_TRACE") else ""
  print(
    f"  {when}{'PASS' if ok else 'FAIL'}  {name}"
    + (f"   [{detail}]" if detail and not ok else "")
  )


def reply_of(calls: list[Any]) -> tuple[int | None, dict[str, Any]]:
  for call in calls:
    if call.path.endswith("/callback") and call.status == 204:
      return call.body["type"], call.body.get("data") or {}
  return None, {}


# Scenarios ---------------------------------------------------------------------


async def basics() -> None:
  print("basics: gateway, interactions, events")
  app = App()
  async with Stack(app) as s:
    f = s.fake
    check(
      "gateway identified once",
      await f.until(lambda: f.identifies == 1, 15),
      f.identifies,
    )

    calls = await s.interact(
      f.slash("hello", [{"name": "name", "type": 3, "value": "bob"}])
    )
    kind, data = reply_of(calls)
    check(
      "slash command answered with a message",
      kind == 4 and "Hello, bob" in data.get("content", ""),
      calls,
    )
    buttons = [
      c for row in data.get("components", []) for c in row.get("components", [])
    ]

    if buttons:
      calls = await s.interact(f.component(buttons[0]["custom_id"]))
      kind, data = reply_of(calls)
      check(
        "button click decoded its state",
        kind == 4 and "waves at bob" in data.get("content", ""),
        calls,
      )

    calls = await s.interact(f.slash("feedback"))
    kind, data = reply_of(calls)
    if kind == 9:
      calls = await s.interact(f.modal_submit(data["custom_id"], {"text": "lovely"}))

    calls = await s.interact(f.slash("slow"), count=2)
    types = [c.body.get("type") for c in calls if c.path.endswith("/callback")]
    edits = [c for c in calls if c.method == "PATCH"]
    check(
      "defer then respond: type 5 callback, then the original is edited",
      types == [5] and len(edits) == 1,
      [(c.method, c.status) for c in calls],
    )

    calls = await s.interact(f.component("nobody.handles:1"))
    kind, data = reply_of(calls)
    check(
      "unhandled component gets an ephemeral 'unavailable' reply",
      kind == 4 and "isn't available" in data.get("content", ""),
      calls,
    )

    await f.dispatch("MESSAGE_CREATE", f.message_create("!ping"))

    pongs = len(f.where("POST", r"/channels/600/messages"))
    await f.drop_gateway()
    check(
      "gateway resumed after a dropped connection",
      await f.until(lambda: f.resumes == 1, 15),
      (f.identifies, f.resumes),
    )
    await f.dispatch("MESSAGE_CREATE", f.message_create("!ping"))
    await f.until(lambda: len(f.where("POST", r"/channels/600/messages")) > pongs, 8)
    await asyncio.sleep(0.5)

    f.rate_limit(r"/interactions/.+/callback", retry_after=0.3, times=1)
    time.monotonic()
    calls = await s.interact(f.slash("hello"), count=2)
    [c.status for c in calls if c.path.endswith("/callback")]


async def runtime_command_scenarios() -> None:
  print("runtime commands: created, served, and removed while running")
  app = App()
  async with Stack(app, guilds=("500", "600")) as s:
    f = s.fake
    base = ["feedback", "hello", "slow"]
    await f.until(lambda: s.names() == base, 10)
    await app.dynamic.add("greet", "Custom", options=[option("who")], guild_id=500)
    await asyncio.sleep(0.5)
    calls = await s.interact(
      f.slash("greet", [{"name": "who", "type": 3, "value": "bo"}])
    )
    kind, data = reply_of(calls)
    check(
      "it runs the shared handler with name, guild and options",
      kind == 4
      and "greet@" in data.get("content", "")
      and "'who': 'bo'" in data["content"],
      data,
    )
    manager = Service("command-manager")
    managing = RuntimeCommands(manager)  # adds and removes, runs nothing
    await s.runtime.add(manager)
    await asyncio.sleep(0.3)
    answered = []
    for _ in range(4):
      kind, data = reply_of(
        await s.interact(f.slash("greet", [{"name": "who", "type": 3, "value": "bo"}]))
      )
      answered.append(kind == 4 and "greet@" in data.get("content", ""))
    check(
      "a service that only manages runtime commands does not take their interactions",
      all(answered) and not managing.routes(),
      answered,
    )
    await app.dynamic.add("greet", "Changed", guild_id=600)

    def description(scope: str, name: str) -> str | None:
      return next(
        (c.get("description") for c in f.commands.get(scope, []) if c["name"] == name),
        None,
      )

    check(
      "a guild's command is its own: the same name elsewhere has its own definition",
      await f.until(lambda: s.names("600") == ["greet"], 10)
      and s.names("500") == ["greet"]
      and description("500", "greet") == "Custom"
      and description("600", "greet") == "Changed",
      (description("500", "greet"), description("600", "greet")),
    )

    await app.dynamic.add("hello", "Guild hello", guild_id=500)  # declared globally too
    registered = await f.until(lambda: "hello" in s.names("500"), 10)
    in_guild = f.slash("hello", guild="500")
    in_guild["data"]["guild_id"] = "500"  # Discord marks a guild-registered command
    kind, data = reply_of(await s.interact(in_guild))
    _, global_data = reply_of(await s.interact(f.slash("hello", guild="500")))
    check(
      "a guild's runtime command may share a declared global command's name",
      registered
      and "hello@500" in data.get("content", "")
      and "hello@" not in global_data.get("content", ""),
      (data, global_data),
    )
    await app.dynamic.remove("hello", guild_id=500)
    await f.until(lambda: "hello" not in s.names("500"), 10)
    await asyncio.sleep(
      0.3
    )  # let that guild's sync settle before the next check edits it

    f.commands["500"] = [c for c in f.commands["500"] if c["name"] != "greet"]
    await s.sync.sync()  # someone deleted it in guild 500: a pass does not look
    left_alone = "greet" not in s.names("500")
    await s.sync.sync(verify={"500"})  # micro commands sync --guild 500
    check(
      "a guild is compared with Discord only when named, and then repaired",
      left_alone and "greet" in s.names("500"),
      (left_alone, s.names("500")),
    )
    stale = await s.interact(f.slash("greet", guild="700"))
    kind, data = reply_of(stale)
    check(
      "a runtime command used where it does not exist is answered, not run",
      kind == 4 and "no longer exists" in data.get("content", ""),
      data,
    )
    before = {
      scope: len(f.where("PUT", rf"/guilds/{scope}/commands$"))
      for scope in ("500", "600")
    }
    await app.dynamic.add("solo", "Only in 600", guild_id=600)
    await f.until(lambda: "solo" in s.names("600"), 10)
    await asyncio.sleep(0.3)
    after = {
      scope: len(f.where("PUT", rf"/guilds/{scope}/commands$"))
      for scope in ("500", "600")
    }
    check(
      "adding a guild's command registers that guild only",
      after["600"] == before["600"] + 1 and after["500"] == before["500"],
      (before, after),
    )
    await app.dynamic.remove("solo", guild_id=600)

    # A command stored before guild-local commands (one definition, a list of guilds)
    # is still registered, and becomes one entry per guild when next touched.
    from micro.discord.interactions._runtime_commands import (
      _Stored,
      runtime_table,
    )

    old = await runtime_table(s.runtime)
    await old.put(
      "rtcmd.1.legacy",
      _Stored(
        definition={"type": 1, "name": "legacy", "description": "Old", "options": []},
        guilds=["500", "600"],
      ),
    )
    registered_old = await f.until(lambda: "legacy" in s.names("600"), 10)
    removed_one = await app.dynamic.remove("legacy", guild_id=600)
    converted = sorted(await old.items("rtcmd.1.legacy.>"))
    check(
      "a command stored in the old format is served and converted to one entry per guild",
      registered_old
      and removed_one
      and converted == ["rtcmd.1.legacy.500"]
      and await old.get("rtcmd.1.legacy") is None
      and await f.until(lambda: "legacy" not in s.names("600"), 10)
      and "legacy" in s.names("500"),
      (registered_old, removed_one, converted, s.names("500"), s.names("600")),
    )
    await app.dynamic.remove("legacy", guild_id=500)
    await app.dynamic.add(
      "pick",
      "Every option feature",
      guild_id=500,
      options=[
        option("color", choices=[Choice("Red", "red"), "blue"]),
        option("size", kind="integer", min_value=1, max_value=10),
        option("tag", autocomplete=True, max_length=20),
        option("where", kind="channel", channel_types=[0]),
      ],
      contexts=[0],
      integration_types=[0],
      name_localizations={"fr": "choisir"},
    )

    def registered() -> dict[str, Any]:
      return next((c for c in f.commands.get("500", []) if c["name"] == "pick"), {})

    await f.until(lambda: bool(registered()), 10)
    pick = registered()
    by_name = {item["name"]: item for item in pick.get("options", [])}
    refused = []
    for bad in (
      {"kind": "boolean", "autocomplete": True},
      {"choices": ["a"], "autocomplete": True},
      {"min_value": 1},
      {"kind": "integer", "max_length": 3},
      {"channel_types": [0]},
    ):
      try:
        option("x", **bad)  # type: ignore[arg-type]
      except ValueError:
        refused.append(True)
    check(
      "a runtime command takes what a declared one does (choice names, autocomplete,"
      " limits, channel types, contexts, localizations) and the same rules",
      by_name.get("color", {}).get("choices")
      == [{"name": "Red", "value": "red"}, {"name": "blue", "value": "blue"}]
      and by_name.get("size", {}).get("min_value") == 1
      and by_name.get("size", {}).get("max_value") == 10
      and by_name.get("tag", {}).get("autocomplete") is True
      and by_name.get("tag", {}).get("max_length") == 20
      and by_name.get("where", {}).get("channel_types") == [0]
      and pick.get("contexts") == [0]
      and pick.get("integration_types") == [0]
      and pick.get("name_localizations") == {"fr": "choisir"}
      and len(refused) == 5,
      (pick, len(refused)),
    )
    await app.dynamic.add("wide", "Everywhere")
    await app.dynamic.add("hello", "Clash", guild_id=500)
    await asyncio.sleep(1)
    await app.dynamic.remove("hello", guild_id=500)
    check(
      "removing a guild's command leaves the other guild's, and the last one forgets it",
      await app.dynamic.remove("greet", guild_id=600)
      and not await app.dynamic.remove("greet", guild_id=600)
      and await f.until(lambda: s.names("600") == [], 10)
      and "greet" in s.names("500")
      and await app.dynamic.remove("greet", guild_id=500)
      and await f.until(lambda: "greet" not in s.names("500"), 10),
      (s.names("500"), s.names("600")),
    )


async def state_scenarios() -> None:
  print("state: each shard holds its guilds, and is asked")
  from micro.discord.permissions import Permissions
  from micro.discord.state import DiscordState

  def member(user_id: str, name: str, roles: list[str]) -> dict[str, Any]:
    return {
      "user": {"id": user_id, "username": name, "discriminator": "0", "avatar": None},
      "roles": roles,
      "joined_at": "2024-01-01T00:00:00+00:00",
      "deaf": False,
      "mute": False,
      "flags": 0,
    }

  def role(role_id: str, name: str, permissions: str = "0") -> dict[str, Any]:
    return {
      "id": role_id, "name": name, "permissions": permissions, "position": 1,
      "color": 0, "hoist": False, "managed": False, "mentionable": False,
    }  # fmt: skip

  def channel(
    channel_id: str, name: str, overwrites: list[Any] | None = None
  ) -> dict[str, Any]:
    return {
      "id": channel_id, "type": 0, "name": name,
      "permission_overwrites": overwrites or [],
    }  # fmt: skip

  intents = (
    hikari.Intents.ALL_UNPRIVILEGED
    | hikari.Intents.MESSAGE_CONTENT
    | hikari.Intents.GUILD_MEMBERS
  )
  fake_members = {
    "500": [member("1", "ann", ["10"]), member("2", "bob", ["11"])],
    "600": [member("1", "ann", ["20"])],
  }
  async with Stack(
    App(), guilds=("500", "600"), intents=intents, members=fake_members
  ) as s:
    f = s.fake
    await f.until(lambda: len(f.member_requests) >= 2, 15)
    state = DiscordState(s.runtime)

    async def held() -> bool:
      return await state.member(600, 1) is not None

    await eventually(held)
    rest = len(f.where("GET", r"/members/"))
    ann_500 = await state.member(500, 1)
    ann_600 = await state.member(600, 1)
    bob = await state.member(500, 2)
    check(
      "every guild is asked for all its members once per connection",
      sorted(r["guild_id"] for r in f.member_requests) == ["500", "600"]
      and all(r["query"] == "" and r["limit"] == 0 for r in f.member_requests),
      (f.member_requests, f.identifies, [e.get("kind") for e in s.connection_events]),
    )
    check(
      "members are read from the shard that holds them, not REST",
      ann_500 is not None
      and ann_600 is not None
      and bob is not None
      and len(f.where("GET", r"/members/")) == rest,
    )
    check(
      "one user keeps a different member record in each guild",
      ann_500 is not None
      and ann_600 is not None
      and ann_500.roles == ["10"]
      and ann_600.roles == ["20"],
    )
    await f.dispatch(
      "GUILD_MEMBER_UPDATE", {"guild_id": "500", **member("2", "bob", ["11", "12"])}
    )
    await f.dispatch("GUILD_MEMBER_ADD", {"guild_id": "600", **member("3", "cy", [])})
    await eventually(
      lambda: state.member(500, 2), lambda m: m is not None and m.roles == ["11", "12"]
    )
    await eventually(lambda: state.member(600, 3), lambda m: m is not None)
    await state.member(500, 2)
    await state.user(1)
    await f.dispatch(
      "GUILD_MEMBER_UPDATE", {"guild_id": "600", **member("1", "ann-renamed", ["20"])}
    )
    await eventually(
      lambda: state.user(1),
      lambda u: u is not None and u.username == "ann-renamed",
    )
    check(
      "a user is the same in every guild: one change shows in all of them",
      (m := await state.member(500, 1)) is not None
      and m.user is not None
      and m.user.username == "ann-renamed",
    )

    # Many events carry a user, and each one keeps it current.
    def person(user_id: str, name: str) -> dict[str, Any]:
      return member(user_id, name, [])["user"]

    for event_name, payload, expected in (
      (
        "MESSAGE_CREATE",
        {"id": "7001", "guild_id": "500", "channel_id": "7", "content": "hi", "type": 0,
         "author": person("1", "via-message"), "timestamp": "2024-01-01T00:00:00+00:00"},
        "via-message",
      ),
      (
        "PRESENCE_UPDATE",
        {"user": {"id": "1", "username": "via-presence"}, "guild_id": "500",
         "status": "online", "activities": [], "client_status": {}},
        "via-presence",
      ),
      (
        "VOICE_STATE_UPDATE",
        {"guild_id": "500", "user_id": "1", "channel_id": None, "session_id": "x",
         "deaf": False, "mute": False, "self_deaf": False, "self_mute": False,
         "suppress": False, "member": member("1", "via-voice", [])},
        "via-voice",
      ),
      ("USER_UPDATE", person("1", "via-user-update"), "via-user-update"),
    ):  # fmt: skip
      await f.dispatch(event_name, payload)
      seen = await eventually(
        lambda: state.user(1),
        lambda u, want=expected: u is not None and u.username == want,
      )
      check(
        f"{event_name} keeps the user current",
        seen is not None and seen.username == expected,
      )
    await f.dispatch(
      "GUILD_BAN_ADD", {"guild_id": "500", "user": person("9", "banned")}
    )
    await eventually(lambda: state.user(9), lambda u: u is not None)
    await f.dispatch(
      "PRESENCE_UPDATE", {"user": {"id": "777"}, "guild_id": "500", "status": "idle",
                          "activities": [], "client_status": {}}
    )  # fmt: skip
    await f.dispatch(
      "GUILD_ROLE_CREATE", {"guild_id": "500", "role": role("95", "after-presence")}
    )
    await eventually(lambda: state.role(95), lambda r: r is not None)
    await f.dispatch(
      "GUILD_MEMBER_REMOVE", {"guild_id": "500", "user": member("2", "bob", [])["user"]}
    )
    await eventually(lambda: state.member(500, 2), lambda m: m is None)

    # Roles and channels: by guild or by id, and always current.
    everyone = role("500", "@everyone", str(int(Permissions.VIEW_CHANNEL)))
    mods = role("90", "mods", str(int(Permissions.MANAGE_MESSAGES)))
    await f.dispatch(
      "GUILD_CREATE",
      {
        "id": "500", "name": "five", "owner_id": "99", "unavailable": False,
        "roles": [everyone, mods],
        "channels": [channel("7", "general"), channel("8", "staff")],
        "members": [member("1", "ann", ["90"])],
      },
    )  # fmt: skip
    await eventually(lambda: state.roles(500), lambda r: r is not None and len(r) == 2)
    roles = await state.roles(500)
    channels = await state.channels(500)
    check(
      "roles and channels are listed by guild",
      roles is not None
      and sorted(r.id for r in roles) == ["500", "90"]
      and channels is not None
      and sorted(c.id for c in channels) == ["7", "8"],
      (roles, channels),
    )
    await state.role(90)
    await state.channel(8)
    await f.dispatch(
      "GUILD_ROLE_UPDATE",
      {
        "guild_id": "500",
        "role": role("90", "moderators", str(int(Permissions.MANAGE_MESSAGES))),
      },
    )
    await f.dispatch(
      "GUILD_ROLE_CREATE", {"guild_id": "500", "role": role("91", "vip")}
    )
    await f.dispatch("CHANNEL_UPDATE", {"guild_id": "500", **channel("7", "lobby")})
    await f.dispatch("GUILD_ROLE_DELETE", {"guild_id": "500", "role_id": "999"})
    await eventually(
      lambda: state.roles(500),
      lambda r: (
        r is not None
        and len(r) == 3
        and {x.id: x.name for x in r}["90"] == "moderators"
      ),
    )
    await eventually(
      lambda: state.channel(7), lambda c: c is not None and c.name == "lobby"
    )
    roles = await state.roles(500)
    check(
      "a role edit is seen at once, in the list and by id (it was stale before)",
      roles is not None
      and sorted(r.id for r in roles) == ["500", "90", "91"]
      and {r.id: r.name for r in roles}["90"] == "moderators"
      and (await state.role(91)) is not None
      and (await state.channel(7)).name == "lobby",  # type: ignore[union-attr]
      roles,
    )
    await f.dispatch("GUILD_ROLE_DELETE", {"guild_id": "500", "role_id": "91"})
    await f.dispatch("CHANNEL_DELETE", {"guild_id": "500", **channel("8", "staff")})
    await eventually(lambda: state.role(91), lambda r: r is None)
    await eventually(lambda: state.channel(8), lambda c: c is None)
    await state.permissions(500, 1, 7)
    await f.dispatch("GUILD_MEMBER_ADD", {"guild_id": "500", **member("3", "cy", [])})
    await eventually(lambda: state.member(500, 3), lambda m: m is not None)
    requests = len(f.member_requests)
    await f.dispatch("GUILD_DELETE", {"id": "500", "unavailable": True})
    await eventually(lambda: state.role(90), lambda r: r is None)
    await f.dispatch(
      "GUILD_CREATE",
      {"id": "500", "name": "five", "owner_id": "99", "unavailable": False,
       "roles": [everyone], "channels": [channel("7", "lobby")], "members": []},
    )  # fmt: skip
    await f.until(lambda: len(f.member_requests) > requests, 10)
    await eventually(  # the list arrives (one batch: its members and the clean-up)
      lambda: state.member(500, 1), lambda m: m is not None and m.roles == ["10"]
    )
    await state.member(500, 1)
    check(
      "a GUILD_CREATE replaces roles and channels at once, and asks for the member list again",
      await state.role(90) is None
      and [r.id for r in (await state.roles(500)) or []] == ["500"]
      and len(f.member_requests) > requests,
    )
    await f.dispatch(
      "MESSAGE_CREATE",
      {"id": "4242", "guild_id": "500", "channel_id": "7", "content": "hi", "type": 0,
       "author": member("1", "ann", [])["user"], "timestamp": "2024-01-01T00:00:00+00:00"},
    )  # fmt: skip
    # Roles are state: once this one shows, the message before it has been folded in.
    await f.dispatch(
      "GUILD_ROLE_CREATE", {"guild_id": "500", "role": role("93", "next")}
    )
    await eventually(lambda: state.role(93), lambda r: r is not None)
    # Messages are events, not state: a shard does not keep them.

    # A user is global; its guilds are what the shards know, and each leads to the member.
    me = await state.me()
    held_guilds = [g.id async for g in state.guilds()]
    check(
      "the bot's own user comes from READY, and guilds lists every guild held",
      me is not None and me.id == "100" and sorted(held_guilds) == ["500", "600"],
      (me, held_guilds),
    )
    from micro.discord import Context, DiscordHTTPClient

    context = Context(DiscordHTTPClient(s.runtime), application_id="100")
    try:
      repr(context.client)
    except RuntimeError:
      pass
    bound = await context.state.member(600, 1)
    roster = [m async for m in context.state.members(600)]
    import micro.discord.state as state_module

    page_size = state_module.MEMBER_PAGE
    state_module.MEMBER_PAGE = 1  # every member its own page, prefetched while reading
    try:
      paged = [m.id async for m in context.state.members(600)]
      async for _ in context.state.members(600):
        break  # a reader that stops early: the page asked for next is dropped
    finally:
      state_module.MEMBER_PAGE = page_size
    check(
      "members read a page at a time, the next one asked for while reading, match a"
      " single read",
      len(paged) > 1 and paged == [m.id for m in roster],
      (paged, [m.id for m in roster]),
    )
    owning = await bound.get_guild() if bound is not None else None
    check(
      "objects read from state are bound: they navigate and carry every action",
      bound is not None
      and bound.context is context
      and callable(getattr(bound, "ban", None))
      and owning is not None
      and owning.id == "600"
      and "1" in {m.id for m in roster},
    )

    known = await state.mutual_guilds(1)
    check(
      "mutual guilds come with the user's member there, so member() asks nothing more",
      bool(known)
      and all(
        g.known_member is not None and g.known_member.user.id == "1" for g in known
      ),
      [(g.guild.id, g.known_member) for g in known],
    )

    from micro.gateway._state import ShardState

    def joined(uid: str) -> dict[str, Any]:
      return {
        "user": {"id": uid, "username": uid},
        "roles": [],
        "joined_at": "2024-01-01",
      }

    shard = ShardState()
    agrees: list[bool] = []

    def matches_a_full_scan() -> None:
      scanned: dict[str, set[str]] = {}
      for gid, kept in shard._guilds.items():  # pyright: ignore[reportPrivateUsage]
        for member_id in kept.objects.get("member", {}):
          scanned.setdefault(member_id.rpartition(":")[2], set()).add(gid)
      agrees.append(shard._guilds_of_user == scanned)  # pyright: ignore[reportPrivateUsage]

    for name, payload, chunks in (
      ("GUILD_CREATE", {"id": "1", "members": [joined("10"), joined("11")]}, False),
      ("GUILD_CREATE", {"id": "2", "members": [joined("10")]}, False),
      ("GUILD_MEMBER_REMOVE", {"guild_id": "1", "user": {"id": "10"}}, False),
      ("GUILD_MEMBER_ADD", {"guild_id": "1", **joined("12")}, False),
      ("GUILD_CREATE", {"id": "1", "members": [joined("11")]}, False),
      ("GUILD_CREATE", {"id": "2", "members": []}, True),
      (
        "GUILD_MEMBERS_CHUNK",
        {"guild_id": "2", "members": [joined("13")], "chunk_index": 0,
         "chunk_count": 1, "nonce": "micro:x"},
        True,
      ),
      ("GUILD_DELETE", {"id": "2"}, False),
    ):  # fmt: skip
      shard.apply(name, cast(dict[str, Any], payload), chunks=chunks)
      matches_a_full_scan()
    check(
      "a shard's user-to-guilds index follows joins, leaves, re-creations, member lists"
      " and removals",
      all(agrees)
      and shard.answer("guilds_of", {"user_id": "13"}) == []
      and [
        item["guild"]["id"]  # type: ignore[index]
        for item in cast(list[Any], shard.answer("guilds_of", {"user_id": "11"}))
      ]
      == ["1"],
      agrees,
    )

    threaded = ShardState()
    threaded.apply("GUILD_CREATE", {"id": "5", "name": "g"}, chunks=False)
    threaded.apply(
      "THREAD_CREATE",
      {"id": "77", "guild_id": "5", "parent_id": "6", "type": 11},
      chunks=False,
    )
    found = cast(dict[str, Any] | None, threaded.answer("channel", {"id": "77"}))
    check(
      "a thread is found by a channel lookup",
      found is not None and found["guild_id"] == "5" and found["payload"]["id"] == "77",
      found,
    )

    big = ShardState()
    big.apply(
      "GUILD_CREATE",
      cast(
        dict[str, Any],
        {"id": "7", "members": [joined(str(1000 + n)) for n in range(1234)]},
      ),
      chunks=False,
    )

    def read_all(after_first_page: Any = None) -> list[str]:
      seen: list[str] = []
      after: str | None = None
      while True:
        page = cast(
          dict[str, Any],
          big.answer("members_page", {"guild_id": "7", "after": after, "limit": 500}),
        )
        seen += [item["user"]["id"] for item in page["items"]]
        if after is None and after_first_page is not None:
          after_first_page()
        if page["next"] is None:
          return seen
        after = page["next"]

    first = read_all()

    def churn() -> None:  # one leaves behind the cursor, one joins ahead of it
      big.apply(
        "GUILD_MEMBER_REMOVE", {"guild_id": "7", "user": {"id": "1001"}}, chunks=False
      )
      big.apply(
        "GUILD_MEMBER_ADD",
        cast(dict[str, Any], {"guild_id": "7", **joined("9999")}),
        chunks=False,
      )

    during = read_all(churn)
    guild_page = cast(dict[str, Any], big.answer("guilds_page", {"limit": 10}))
    check(
      "a long list is read a page at a time: every item once, in id order, with joins and"
      " leaves kept in order while it is read",
      first == [str(1000 + n) for n in range(1234)]
      and during[0] == "1000"
      and during[-1] == "9999"
      and len(during) == len(set(during)) == 1235
      and "1001" in during  # it had been read before it left
      and read_all() == sorted(read_all(), key=int)
      and "1001" not in read_all()
      and [g["id"] for g in guild_page["items"]] == ["7"]
      and guild_page["next"] is None,
      (len(first), len(during), during[:3], during[-3:]),
    )
    check(
      "a user nothing has seen is unknown, not an error",
      await state.user(424242) is None
      and await state.member(500, 424242) is None
      and await state.member(31337, 1) is None,
    )


def state_unit_ignores_messages(shard_state: Any) -> bool:
  held = shard_state()
  held.apply("GUILD_CREATE", {"id": "5", "name": "g"}, chunks=False)
  held.apply(
    "MESSAGE_CREATE",
    {"id": "9", "guild_id": "5", "channel_id": "7", "content": "hi"},
    chunks=False,
  )
  return (
    held.answer("guild", {"guild_id": "5"}) is not None
    and held.answer("channel", {"id": "9"}) is None
  )


async def handover_scenarios() -> None:
  print("handover: a drained worker hands its shard over, and does not spin doing it")
  from micro.gateway import GatewayWorker

  passes = 0
  original = GatewayWorker._reconcile  # pyright: ignore[reportPrivateUsage]

  async def counted(self: GatewayWorker) -> None:
    nonlocal passes
    passes += 1
    await original(self)

  GatewayWorker._reconcile = counted  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
  try:
    async with Stack(App(), extra_gateways=1) as s:
      workers = [
        c
        for c in s.runtime._components  # pyright: ignore[reportPrivateUsage]
        if isinstance(c, GatewayWorker)
      ]

      async def owners() -> list[GatewayWorker]:
        return [w for w in workers if w.publishing_shards]

      first = (await eventually(owners, bool))[0]
      other = next(w for w in workers if w is not first)
      await first.drain()
      await eventually(owners, lambda found: other in found)
      check(
        "the other worker publishes the shard once the first has drained",
        other.publishing_shards != () and not first.publishing_shards,
        (first.publishing_shards, other.publishing_shards),
      )
  finally:
    GatewayWorker._reconcile = original  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]


async def custom_package_scenarios() -> None:
  print("custom package: members make commands, text lives in the store")
  import importlib.util
  from types import SimpleNamespace

  from micro.store import Store
  from micro.store.sqlite import SQLiteGraph

  spec = importlib.util.spec_from_file_location(
    "custom_pkg", ROOT / "packages/custom/__init__.py"
  )
  assert spec and spec.loader
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  with tempfile.TemporaryDirectory() as raw:
    async with Stack(
      SimpleNamespace(service=module.service),  # type: ignore[arg-type]
      first=[Store(SQLiteGraph(os.path.join(raw, "custom.db")))],
    ) as s:
      f = s.fake
      await f.until(lambda: s.names() == ["custom"], 15)

      async def say(name: str, options: list[dict[str, Any]] | None = None) -> str:
        calls = await s.interact(f.slash(name, options))
        return reply_of(calls)[1].get("content", "")

      def custom(sub: str, **values: str) -> list[dict[str, Any]]:
        return [
          {
            "name": sub,
            "type": 1,
            "options": [{"name": k, "type": 3, "value": v} for k, v in values.items()],
          }
        ]

      check(
        "/custom add makes a command",
        "Made /hello" in await say("custom", custom("add", name="hello", text="Hi!")),
      )
      await asyncio.sleep(0.5)
      check("the new command answers with its text", await say("hello") == "Hi!")
      await say("custom", custom("add", name="hello", text="Hello again"))
      await asyncio.sleep(0.3)
      check(
        "/custom remove deletes it",
        "Removed" in await say("custom", custom("remove", name="hello"))
        and await f.until(lambda: s.names("500") == [], 15),
        s.names("500"),
      )


async def endpoint_scenarios() -> None:
  print("http endpoint: signed interactions answered in the HTTP reply")
  import httpx2
  from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
  from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

  from micro._ed25519 import verify as verify_fast
  from micro._ed25519 import verify_python as verify
  from micro.discord.interactions import InteractionEndpoint

  # RFC 8032 test vector 2 (one-byte message), then random keys against the C library.
  vector_key = bytes.fromhex(
    "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c"
  )
  vector_sig = bytes.fromhex(
    "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
    "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
  )
  agrees = verify(vector_key, b"\x72", vector_sig) and not verify(
    vector_key, b"\x73", vector_sig
  )
  for index in range(20):
    key = Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    message = os.urandom(index * 7)
    signature = key.sign(message)
    broken = bytes([signature[0] ^ 1]) + signature[1:]
    agrees = (
      agrees and verify(raw, message, signature) and not verify(raw, message, broken)
    )
    agrees = agrees and not verify(raw, message + b"x", signature)
  agrees = agrees and not verify(vector_key, b"\x72", vector_sig[:-1])
  agrees = agrees and verify_fast(vector_key, b"\x72", vector_sig)
  agrees = agrees and not verify_fast(vector_key, b"\x73", vector_sig)
  check("pure-Python Ed25519 agrees with RFC 8032 and the C library", agrees)

  private = Ed25519PrivateKey.generate()
  public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
  port = free_port()
  async with Stack(App()) as s:
    f = s.fake
    await s.runtime.add(InteractionEndpoint(public_key=public, port=port))
    await f.until(lambda: s.names() == ["feedback", "hello", "slow"], 10)
    url = f"http://127.0.0.1:{port}/interactions"

    async def post(payload: dict[str, Any], *, sign: bool = True) -> httpx2.Response:
      body = json.dumps(payload).encode()
      stamp = "1700000000"
      signature = private.sign(stamp.encode() + body).hex() if sign else "00" * 64
      async with httpx2.AsyncClient() as client:
        return await client.post(
          url,
          content=body,
          headers={"x-signature-ed25519": signature, "x-signature-timestamp": stamp},
          timeout=15,
        )

    check(
      "a bad signature is refused",
      (await post({"type": 1}, sign=False)).status_code == 401,
    )
    await post({"type": 1})

    len(f.where("POST", r"/callback$"))
    reply = await post(f.slash("hello", [{"name": "name", "type": 3, "value": "bo"}]))
    body = reply.json()
    check(
      "the handler's first response is the HTTP reply",
      reply.status_code == 200
      and body["type"] == 4
      and "Hello, bo" in body["data"]["content"],
      reply.text,
    )
    await post(f.slash("feedback"))
    await post(f.component("nobody.handles:1"))
    endpoint = next(
      c for c in s.runtime.components if isinstance(c, InteractionEndpoint)
    )
    ignored = {**f.slash("hello"), "type": 99}  # routed nowhere, so never answered
    try:
      async with httpx2.AsyncClient() as client:
        raw = json.dumps(ignored).encode()
        await client.post(
          url,
          content=raw,
          headers={
            "x-signature-ed25519": private.sign(b"1700000000" + raw).hex(),
            "x-signature-timestamp": "1700000000",
          },
          timeout=0.5,
        )
    except httpx2.TimeoutException:
      pass
    await f.until(lambda: endpoint.in_flight == 0, 5)
    try:
      await asyncio.wait_for(
        InteractionEndpoint(public_key=public, port=port, name="second").start(
          s.runtime
        ),
        5,
      )
    except RuntimeError:
      pass
    slow_payload = f.slash("slow")
    reply = await post(slow_payload)
    f.acknowledge(slow_payload)
    await f.until(lambda: len(f.where("PATCH", r"/messages/@original")) == 1, 8)
    check(
      "a deferral is the reply and the final answer edits the original",
      reply.json()["type"] == 5 and len(f.where("PATCH", r"/messages/@original")) == 1,
      reply.text,
    )


async def docs_scenarios() -> None:
  print("docs: every page renders, every export is documented")
  from micro import _docs, _docs_api

  try:
    _docs.render(strict=True)
    problems: list[str] = []
  except _docs.DocsError as error:
    _pages, problems = {}, error.problems
  check("every page renders with no broken reference", not problems, problems[:5])
  missing = _docs_api.missing_entries()
  check("every public name has a reference entry", not missing, missing[:10])
  _docs_api.missing_descriptions()


async def ui_limits_scenarios() -> None:
  print(
    "ui limits: counts accumulate as components are built; limits are checked on serialize"
  )
  from micro.discord import ui
  from micro.discord.ui import (
    ActionRow,
    Button,
    Container,
    Section,
    SelectOption,
    TextDisplay,
    Thumbnail,
  )

  def button(i: int) -> Button:
    return Button(f"b{i}", custom_id=f"b{i}")

  def box() -> Container:  # container + text + row + 4 buttons = 7
    return Container(TextDisplay("t"), ActionRow(*[button(j) for j in range(4)]))

  def refused(action: Any) -> str:
    try:
      action()
    except ValueError as error:
      return str(error)
    return ""

  check(
    "counts accumulate up the tree as it is built",
    box().components_count == 7 and box().text_count == 1,
  )
  Section(
    TextDisplay("a"),
    TextDisplay("bb"),
    TextDisplay("ccc"),
    accessory=Thumbnail("https://x/y.png"),
  )
  ActionRow(button(1), button(2), button(3))
  ActionRow(ui.StringSelect("pick", [SelectOption("a"), SelectOption("b")]))

  error = refused(lambda: ActionRow(*[button(i) for i in range(6)]).to_dict())
  check(
    "six buttons in a row fail when serialized, naming the count and limit",
    "slots is 6" in error and "allows 5" in error,
    error,
  )

  check(
    "eight (56), each fine alone, fail as a message",
    "components in all is 56"
    in refused(lambda: ui.message_body(components=[box() for _ in range(8)])),
  )
  [TextDisplay("x" * 1500) for _ in range(3)]
  with ui.hooks.scoped():
    ui.hooks.remove(ui.check_limits)


async def helper_scenarios() -> None:
  print("helpers: permissions, error classes, text, picture links")
  from micro.discord import objects as discord_objects
  from micro.schemas import events

  unhashable = []
  for event_name in events.__all__:
    try:
      _ = getattr(events, event_name).hash
    except Exception as problem:  # a payload model without a JSON schema
      unhashable.append(f"{event_name}: {problem}")
  for view in (discord_objects.Guild, discord_objects.Role, discord_objects.Member):
    for mode in ("validation", "serialization"):
      try:
        view.model_json_schema(mode=mode)
      except Exception as problem:
        unhashable.append(f"{view.__name__} ({mode}): {problem}")
  import functools

  from pydantic_core import to_json

  from micro.service._service import handler_label

  audit = events.GUILD_AUDIT_LOG_ENTRY_CREATE.decode_json(
    to_json(
      {
        "id": "1",
        "guild_id": "9",
        "user_id": "2",
        "target_id": "3",
        "action_type": 30,
        "changes": [
          {"key": "permissions", "new_value": 0, "old_value": 8},
          {"key": "colors", "new_value": {"primary_color": 0}},
        ],
      }
    )
  )
  changes = [getattr(change, "root", change) for change in audit.changes or []]

  async def on_role(ctx: object, payload: object, extra: int) -> None: ...

  class Callable:
    async def __call__(self, ctx: object, payload: object) -> None: ...

  check(
    "Discord's real payloads validate: a number where the spec says string, and a"
    " variant the spec does not know (kept as a dict)",
    getattr(changes[0], "new_value", None) == "0"
    and isinstance(changes[1], dict)
    and changes[1]["key"] == "colors",
    changes,
  )
  check(
    "a handler that is a functools.partial or a callable object is named in logs",
    handler_label(functools.partial(on_role, extra=1)).endswith(
      "helper_scenarios.<locals>.on_role"
    )
    and handler_label(Callable()).endswith("helper_scenarios.<locals>.Callable"),
    (handler_label(functools.partial(on_role, extra=1)), handler_label(Callable())),
  )
  check(
    "every event's schema hashes (a service listening to it can start), and Discord's"
    " objects have JSON schemas",
    not unhashable,
    unhashable,
  )
  from datetime import UTC, datetime

  from micro.discord import DiscordAPIError, DiscordServerError, NotFound
  from micro.discord.enums import ChannelType
  from micro.discord.http_service import DiscordHTTPResponse
  from micro.discord.objects import Channel, Guild, Member, Message, Role, User
  from micro.discord.state import compute_permissions

  role = Role.model_validate({"id": "1", "permissions": "8200", "color": 5})
  member = Member.model_validate(
    {"guild_id": "9", "user": {"id": "5"}, "roles": ["1"], "permissions": "2"}
  )
  compute_permissions("9", None, [role], member, "5")

  def error(status: int, body: bytes = b"") -> DiscordAPIError:
    return DiscordAPIError(
      "op", DiscordHTTPResponse(status=status, headers=(), body=body)
    )

  gone = error(404, b'{"code": 10008, "message": "Unknown Message"}')
  check(
    "an error is raised as the class for its status, with Discord's code and message",
    isinstance(gone, NotFound)
    and gone.code == 10008
    and gone.message == "Unknown Message"
    and isinstance(error(503), DiscordServerError)
    and type(error(418)) is DiscordAPIError,
    type(gone),
  )
  datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)
  check(
    "pictures are Assets: the default avatar without one, animated as gif, a server icon",
    User(id="80351110224678912").display_avatar.url.endswith("/embed/avatars/5.png")
    and User(id="80351110224678912").avatar is None
    and (animated := User(id="1", avatar="a_x").avatar) is not None  # type: ignore[arg-type]
    and animated.animated
    and animated.with_size(64).url.endswith("/avatars/1/a_x.gif?size=64")
    and animated.with_format("png").url.endswith("/avatars/1/a_x.png")
    and Guild(id="2").icon is None
    and str(Guild(id="2", icon="h").icon).endswith("/icons/2/h.png")  # type: ignore[arg-type]
    and User(id="1", avatar="h").model_dump(mode="json")["avatar"] == "h"  # type: ignore[arg-type]
    and Channel.model_validate({"id": "3", "type": 2}).type is ChannelType.GUILD_VOICE
    and Channel.model_validate({"id": "3", "type": 99}).type == 99,
  )

  def member_of(guild: str, user: str, **more: Any) -> Member:
    return Member.model_validate(
      {"guild_id": guild, "user": {"id": user, "username": "u"}, **more}
    )

  here = member_of("1", "2", avatar="h")
  check(
    "a member is its guild and its user: equal when both are, with its own picture",
    here == member_of("1", "2", nick="other")
    and here != member_of("9", "2")
    and here != member_of("1", "3")
    and len({here, member_of("1", "2")}) == 1
    and here.guild_id == "1"
    and here.id == "2"
    and here.avatar is not None
    and here.avatar.url.endswith("/guilds/1/users/2/avatars/h.png")
    and member_of("1", "2").display_avatar == member_of("1", "2").user.display_avatar
    and here.model_dump(mode="json")["avatar"] == "h",
  )
  try:
    Member.model_validate({"user": {"id": "2"}})
  except ValueError:
    pass

  from types import SimpleNamespace

  from micro.discord import Context
  from micro.discord.interactions._commands import parse_options
  from micro.discord.interactions._inject import call

  async def both(ctx: Context, interaction: Interaction, size: int = 1) -> Any:
    return (ctx, interaction, size)

  async def only(ctx: Context, interaction: Interaction) -> Any:
    return interaction

  from micro.service._inject import call_handler

  class FakeService:
    runtime = SimpleNamespace()

  async def on_message(ctx: Context, message: Message) -> Any:
    return ctx, message

  service = FakeService()
  from micro import subjects

  earlier = SimpleNamespace(
    headers={subjects.BEFORE_HEADER: '{"id":"9","channel_id":"5","content":"old"}'}
  )
  got_ctx, got_message = await call_handler(
    service,
    on_message,
    Message.model_validate({"id": "9", "channel_id": "5", "content": "hi"}),
    earlier,
  )
  check(
    "an event handler gets the context and the payload bound to it, with .before",
    isinstance(got_ctx, Context)
    and got_message.id == "9"
    and got_message.context is got_ctx
    and got_message.before is not None
    and got_message.before.content == "old"
    and got_message.before.context is got_ctx
    and (await call_handler(service, on_message, Message(id="9", channel_id="5")))[
      1
    ].before
    is None,
  )

  from micro.discord import Role

  made = Role.model_validate({"guild_id": "5", "role": {"id": "9", "name": "mods"}})
  gone = Role.model_validate({"guild_id": "5", "role_id": "9"})

  async def role_changed(ctx: Context, role: Role) -> Any:
    return role

  seen = await call_handler(
    service,
    role_changed,
    made,
    SimpleNamespace(headers={"Micro-Before": '{"id":"9","name":"old"}'}),
  )
  check(
    "role events are a Role with its guild, and .before knows the guild too",
    (made.id, made.guild_id, made.name) == ("9", "5", "mods")
    and (gone.id, gone.guild_id) == ("9", "5")
    and seen.before is not None
    and seen.before.name == "old"
    and seen.before.guild_id == "5",
  )

  import argparse
  from contextlib import suppress

  from micro.cli import _roll_steps
  from micro.discord._api import UNSET, check_draft
  from micro.discord.ui import Draft as FullDraft

  full = FullDraft(
    "hi",
    poll={"question": {"text": "ok?"}, "answers": [{"poll_media": {"text": "yes"}}]},
    sticker_ids=[7, "8"],
  ).to_dict()
  check(
    "a poll and stickers are part of the Draft, and so go out with the message",
    full.get("poll")
    == {"question": {"text": "ok?"}, "answers": [{"poll_media": {"text": "yes"}}]}
    and full.get("sticker_ids") == ["7", "8"]
    and "poll" not in FullDraft("hi").to_dict()
    and "sticker_ids" not in FullDraft("hi").to_dict(),
    full,
  )
  import logging

  from nats.errors import TimeoutError as NatsDown
  from nats.errors import TimeoutError as NatsTimeout

  from micro.discord.http_service import DiscordAPIError
  from micro.discord.interactions._pattern import RouteTable, as_route, wire_of
  from micro.discord.interactions._templates import report_failure
  from micro.discord.objects import Application
  from micro.discord.state import DiscordState
  from micro.discord.text import escape

  published: list[str] = []
  calls = {"n": 0}

  async def flaky_publish(subject: str, body: bytes, **_: Any) -> None:
    calls["n"] += 1
    if calls["n"] <= 2:  # NATS is away for the first two tries
      raise NatsDown()
    published.append(subject)

  held_worker: Any = GatewayWorker(TOKEN)
  held_worker._runtime = SimpleNamespace(
    jetstream=SimpleNamespace(publish=flaky_publish)
  )
  for number in (1, 2, 3):
    await held_worker._publish_event(f"e{number}", b"{}", {})
  waiting = len(held_worker._backlog)
  await held_worker._flusher
  check(
    "events that come while NATS is away are held and published in order when it is back",
    waiting == 3 and published == ["e1", "e2", "e3"] and not held_worker._backlog,
    (waiting, published),
  )
  from micro.runtime._outage import Outage
  from micro.store import Conflict as StoreConflict
  from micro.store import StoreError as AnyStoreError
  from micro.store._service import store_error

  newer = store_error([{"message": "x", "extensions": {"code": "NEWTHING"}}])
  known = store_error([{"message": "y", "extensions": {"code": "CONFLICT"}}])
  check(
    "a store code this version does not know is a plain StoreError that keeps its code",
    type(newer) is AnyStoreError
    and newer.code == "NEWTHING"
    and isinstance(known, StoreConflict)
    and known.code == "CONFLICT",
    (type(newer).__name__, newer.code),
  )

  outage_lines: list[str] = []

  class OutageCatch(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
      outage_lines.append(record.getMessage())

  outage_logger = logging.getLogger("micro.runtime._outage")
  outage_catch = OutageCatch()
  outage_logger.addHandler(outage_catch)
  try:
    outage = Outage("Publishing", counted="event(s) were lost")
    counted = [outage.failed(NatsTimeout()) for _ in range(5)]
    bug = outage.failed(KeyError("a bug"))
    outage.recovered()
    outage.recovered()  # nothing more to say
  finally:
    outage_logger.removeHandler(outage_catch)
  check(
    "a NATS outage is one line when it starts and one when it ends, and a bug is not hidden",
    counted == [True] * 5
    and bug is False
    and len(outage_lines) == 2
    and "NATS is not answering" in outage_lines[0]
    and "5 event(s) were lost" in outage_lines[1],
    outage_lines,
  )
  from micro.gateway._connection import _quiet_closing_heartbeats

  passed_on: list[str] = []
  quiet_loop = asyncio.new_event_loop()
  try:
    quiet_loop.set_exception_handler(
      lambda _loop, context: passed_on.append(context["message"])
    )
    _quiet_closing_heartbeats(quiet_loop)
    _quiet_closing_heartbeats(quiet_loop)  # installing twice keeps one layer

    async def idle() -> None:
      return None

    heartbeat = asyncio.get_running_loop().create_task(
      idle(), name="heartbeat (shard 0)"
    )
    other = asyncio.get_running_loop().create_task(idle(), name="something else")
    await asyncio.gather(heartbeat, other)
    handle = quiet_loop.get_exception_handler()
    assert handle is not None
    handle(
      quiet_loop,
      {"message": "hb", "future": heartbeat, "exception": ConnectionResetError()},
    )
    handle(
      quiet_loop,
      {"message": "other", "future": other, "exception": ConnectionResetError()},
    )
    handle(
      quiet_loop, {"message": "hb-bug", "future": heartbeat, "exception": KeyError("x")}
    )
  finally:
    quiet_loop.close()
  check(
    "only hikari's heartbeat racing a closing connection is dropped; every other error is passed on",
    passed_on == ["other", "hb-bug"],
    passed_on,
  )
  from micro.discord.ui import Draft as SendDraft

  def not_a_draft(value: Any) -> bool:
    try:
      check_draft(value)
    except TypeError:
      return True
    return False

  check(
    "a message is a Draft and nothing else: a string or None is refused, a Draft or not passing it is fine",
    not_a_draft("hi")
    and not_a_draft(None)
    and not not_a_draft(SendDraft("hi"))
    and not not_a_draft(UNSET)
    and check_draft(UNSET) is UNSET,
  )
  from micro.result import Ok

  def application(**more: Any) -> dict[str, Any]:
    return {"id": "100", "name": "bot", "description": "", **more}

  person = {"id": "1", "username": "owner"}
  generated = {
    "bot": None,
    "avatar": None,
  }  # what the generated model dumps for what Discord left out
  solo = Application.model_validate(application(owner=person))
  team = Application.model_validate(
    application(
      owner={"id": "2", "username": "lead"},
      team={
        "id": "9",
        "name": "crew",
        "owner_user_id": "2",
        "members": [
          {
            "user": {"id": "2", "username": "lead"},
            "membership_state": 2,
            "role": "admin",
          },
          {
            "user": {"id": "3", "username": "dev"},
            "membership_state": 2,
            "role": "developer",
          },
          {
            "user": {"id": "4", "username": "new"},
            "membership_state": 1,
            "role": "developer",
          },
        ],
      },
    )
  )
  served: list[dict[str, Any]] = [application(owner={**person, **generated})]
  fetches: list[int] = []

  class Fetched:
    def __init__(self, data: dict[str, Any]) -> None:
      self.data = data

    def model_dump(self, *, exclude_none: bool = False, **_: Any) -> dict[str, Any]:
      """Like the generated model: what was left out is None unless told to drop it."""

      def drop(value: Any) -> Any:
        if isinstance(value, dict):
          return {k: drop(v) for k, v in value.items() if v is not None}
        if isinstance(value, list):
          return [drop(v) for v in value]
        return value

      return drop(self.data) if exclude_none else self.data

  async def get_my_application() -> Any:
    fetches.append(1)
    return Ok(Fetched(served[0]))

  shared: dict[str, Any] = {}

  class SharedTable:
    """The state bucket every process of a deployment sees."""

    async def get(self, key: str) -> Any:
      return SimpleNamespace(value=shared[key]) if key in shared else None

    async def put(self, key: str, value: Any) -> int:
      shared[key] = value
      return 1

  class FakeRuntime:
    async def table(self, bucket: str, value_type: Any) -> SharedTable:
      return SharedTable()

  def process() -> DiscordState:
    state = DiscordState.__new__(DiscordState)
    fake_runtime: Any = FakeRuntime()
    state.runtime = fake_runtime
    state._context = SimpleNamespace(
      api=SimpleNamespace(get_my_application=get_my_application)
    )
    return state

  one, other = process(), process()
  first = await one.application()
  read_elsewhere = await other.owner_ids()
  served[0] = application(owner={"id": "7", "username": "new owner", **generated})
  still = await one.owner_ids()
  refreshed_ids = await other.owner_ids(refresh=True)
  seen_by_first = await one.owner_ids()
  check(
    "the application is fetched once for the deployment; a refresh anywhere is seen "
    "everywhere; owners are the owner, or a team's owner and accepted members",
    solo.owner_ids == {1}
    and team.owner_ids == {2, 3}
    and first.owner_ids == {1}
    and read_elsewhere == {1}
    and still == {1}
    and refreshed_ids == {7}
    and seen_by_first == {7}
    and len(fetches) == 2,
    (
      solo.owner_ids,
      team.owner_ids,
      read_elsewhere,
      still,
      refreshed_ids,
      len(fetches),
    ),
  )

  def machine(*groups: str) -> Any:
    return SimpleNamespace(metadata={"processes": list(groups)})

  fleet = {"a": machine("app", "worker"), "b": machine("app", "cron")}

  def steps(*process: str, all: bool = False, node: str | None = None) -> Any:
    try:
      return _roll_steps(
        argparse.Namespace(process=list(process), all=all, node=node), fleet
      )
    except ValueError as error:
      return str(error)

  check(
    "roll takes several groups or --all, on every node that runs each; --node narrows it",
    steps("worker", "cron") == [("a", "worker"), ("b", "cron")]
    and steps("worker", "worker") == [("a", "worker")]
    and steps(all=True) == [("a", "app"), ("a", "worker"), ("b", "app"), ("b", "cron")]
    and steps(all=True, node="b") == [("b", "app"), ("b", "cron")]
    and steps("app", node="a") == [("a", "app")]
    and steps("app") == [("a", "app"), ("b", "app")]
    and steps("app", "cron") == [("a", "app"), ("b", "app"), ("b", "cron")]
    and "No node runs" in steps("nope")
    and "not both" in steps("app", all=True)
    and "at least one" in steps()
    and "No node 'z'" in steps(all=True, node="z"),
    steps("app"),
  )

  table = RouteTable.build(
    {
      "cmp.exact": wire_of(as_route("ticket.7")),
      "cmp.long": wire_of(as_route("abcdefghijklm")),
      "cmp.mid": wire_of(as_route("abcdefghij")),
    }
  )
  check(
    "one route is found once, however many longer prefixes are declared",
    table.find("ticket.7", "cmp.") == "cmp.exact",
  )

  def refused(code: int, status: int = 404) -> DiscordAPIError:
    body = f'{{"code": {code}, "message": "Unknown interaction"}}'.encode()
    return DiscordAPIError(
      "create_interaction_response",
      DiscordHTTPResponse(status=status, headers=(), body=body),
    )

  sent: list[object] = []

  async def respond(draft: object) -> None:
    sent.append(draft)

  def flow(responded: bool, answer: Any = respond) -> Any:
    from micro.discord.enums import InteractionType

    return SimpleNamespace(
      interaction=SimpleNamespace(
        expired=False,
        type=InteractionType.APPLICATION_COMMAND,
        responded=responded,
        respond=answer,
      )
    )

  await report_failure(flow(False), refused(10062))  # answered too late
  silent = not sent
  await report_failure(flow(False), RuntimeError("boom"))
  await report_failure(flow(True), refused(50013, 403))
  import logging

  logged: list[logging.LogRecord] = []

  class Catch(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
      logged.append(record)

  async def too_late(draft: object) -> None:
    raise refused(10062)

  hook_logger = logging.getLogger("micro.discord.interactions._templates")
  catch = Catch()
  hook_logger.addHandler(catch)
  try:
    await report_failure(flow(False, too_late), RuntimeError("boom"))
  finally:
    hook_logger.removeHandler(catch)
  check(
    "a hook reply that is itself too late is one line in the log, not a traceback",
    len(logged) == 1 and logged[0].exc_info is None,
    [(r.getMessage(), r.exc_info) for r in logged],
  )
  check(
    "the default error hook stays quiet for an interaction Discord already dropped",
    silent and len(sent) == 2,
    sent,
  )
  from micro.gateway._connection import _close_bot

  class SlowBot:
    def __init__(self) -> None:
      self.closed: list[str] = []
      self.rest = SimpleNamespace(close=self.close_rest)

    async def close(self) -> None:
      await asyncio.sleep(0.2)  # the shards stopping
      self.closed.append("bot")

    async def close_rest(self) -> None:
      self.closed.append("rest")

  slow = SlowBot()
  closing = asyncio.ensure_future(_close_bot(slow))
  await asyncio.sleep(0.05)
  closing.cancel()  # a roll stops the worker in the middle of the close
  with suppress(asyncio.CancelledError):
    await closing
  check(
    "a shard close that is cancelled halfway still finishes and closes the REST session",
    slow.closed == ["bot", "rest"],
    slow.closed,
  )

  check(
    "escape shows text literally, keeps links, and can escape them too",
    escape("/ticket _open_ *x*") == r"/ticket \_open\_ \*x\*"
    and escape("# a\n- b\n1. c\n> d") == "\\# a\n\\- b\n1\\. c\n\\> d"
    and escape("see https://a.b/c_d_e") == "see https://a.b/c_d_e"
    and escape("[x](https://a.b/c)") == "\\[x](https://a.b/c)"
    and escape("https://a.b/c_d", ignore_links=False) == r"https://a.b/c\_d"
    and escape("<:sh:15> :sh:") == r"\<\:sh:15\> \:sh:",
  )

  import threading
  from http.server import BaseHTTPRequestHandler, HTTPServer

  from micro.discord import Err, download

  class Files(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
      found = self.path == "/a.png"
      self.send_response(200 if found else 404)
      self.end_headers()
      self.wfile.write(b"png-bytes" if found else b"")

    def log_message(self, format: str, *args: Any) -> None:
      pass

  files = HTTPServer(("127.0.0.1", 0), Files)
  threading.Thread(target=files.serve_forever, daemon=True).start()
  base = f"http://127.0.0.1:{files.server_port}"
  found_file = await download(f"{base}/a.png")
  too_big = await download(f"{base}/a.png", max_size=3)
  fits = await download(f"{base}/a.png", max_size=9)
  missing_file = await download(f"{base}/gone.png")
  files.shutdown()
  files.server_close()
  unreachable = await download(f"{base}/a.png")
  check(
    "download returns the bytes, or an Err with the status or the connection failure",
    found_file.unwrap() == b"png-bytes"
    and isinstance(too_big, Err)
    and "larger" in too_big.error.reason
    and fits.unwrap() == b"png-bytes"
    and (missing_file.unwrap_or(None) is None)
    and unreachable.is_err,
  )

  import inspect

  from micro.discord import objects as object_module
  from micro.discord import refs as ref_module

  absent: list[str] = []
  for view_name, ref_name in (
    ("Message", "MessageRef"),
    ("Member", "MemberRef"),
    ("User", "UserRef"),
    ("Channel", "ChannelRef"),
    ("Guild", "GuildRef"),
    ("Role", "RoleRef"),
  ):
    view = getattr(object_module, view_name)
    for method, _ in inspect.getmembers(
      getattr(ref_module, ref_name), inspect.isfunction
    ):
      if method.startswith("_"):
        continue
      name = "fetch" if method == "get" else method
      if not (hasattr(view, name) or hasattr(view, f"fetch_{name}")):
        absent.append(f"{view_name}.{method}")
  check(
    "every action of every ref is on its object (no road without a path)",
    not absent,
    absent,
  )

  import json

  from micro.gateway._state import ShardState
  from micro.subjects import BEFORE_HEADER

  def event_data(**data: Any) -> Any:
    return data

  held_state = ShardState()
  held_state.apply("GUILD_CREATE", event_data(id="5", name="g"), chunks=False)
  person = {"id": "1", "username": "a"}
  held_state.apply(
    "GUILD_MEMBER_ADD",
    event_data(guild_id="5", user=person, roles=[]),
    chunks=False,
  )
  earlier = held_state.apply(
    "GUILD_MEMBER_UPDATE",
    event_data(guild_id="5", user=person, roles=["9"]),
    chunks=False,
  )
  held_state.apply(
    "GUILD_MEMBER_REMOVE", event_data(guild_id="5", user=person), chunks=False
  )

  async def changed(ctx: Context, member: Member) -> Any:
    return member.before, member

  await call_handler(
    service,
    changed,
    Member.model_validate({"guild_id": "5", "user": person, "roles": ["9"]}),
    SimpleNamespace(headers={BEFORE_HEADER: json.dumps(earlier)}),
  )
  await call_handler(
    service,
    changed,
    Member.model_validate({"guild_id": "5", "user": person, "roles": []}),
    SimpleNamespace(headers={}),
  )

  fake = SimpleNamespace(context="the context")
  check(
    "every interaction handler is called with the context, the interaction, then its options",
    await call(both, fake, 5) == ("the context", fake, 5)
    and await call(only, fake) is fake
    and [o.name for o in parse_options(both)] == ["size"]
    and parse_options(only) == [],
  )
  Message.model_validate(
    {"id": "9", "channel_id": "5", "guild_id": "2", "attachments": [{"id": "7"}]}
  )


def _raises(action: Any, kind: type[Exception] = ValueError) -> str:
  try:
    action()
  except kind as error:
    return str(error) or kind.__name__
  return ""


async def logging_scenarios() -> None:
  print("logging: fields, call path, and error results nobody looked at")
  import gc
  import logging

  from micro import log
  from micro._handling import handling
  from micro.result import Err, UnhandledResult
  from micro.result import handling as watching

  class Catch(logging.Handler):
    def __init__(self) -> None:
      super().__init__(logging.DEBUG)
      self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
      self.records.append(record)

  catch = Catch()
  root = logging.getLogger()
  previous = root.level
  root.addHandler(catch)
  root.setLevel(logging.DEBUG)
  try:
    log.info("sent report", guild=1, name="two words")
    record = catch.records[-1]
    check(
      "a line shows its fields, and keeps them on the record",
      record.getMessage() == "sent report  guild=1 name='two words'"
      and record.fields == {"guild": 1, "name": "two words"}  # type: ignore[attr-defined]
      and record.path == (),  # type: ignore[attr-defined]
      record.getMessage(),
    )
    log.warning("retry in %.1fs", 0.5, route="x")
    log.info("100% sure", note="50%")

    with log.context(interaction=77), log.step("outer"):

      async def inner() -> None:
        with log.step("inner"):
          log.error("deep", error=ValueError("x"))

      await asyncio.create_task(inner())
      log.bind(user=3).info("bound")
    deep = next(r for r in catch.records if r.getMessage().startswith("deep"))
    next(r for r in catch.records if r.getMessage().startswith("bound"))
    check(
      "the call path and context fields follow the work into a task it starts",
      "path=outer > inner  interaction=77 error=ValueError('x')" in deep.getMessage()
      and deep.path == ("outer", "inner"),  # type: ignore[attr-defined]
      deep.getMessage(),
    )

    @log.step("decorated")
    async def decorated() -> None:
      log.info("in decorated")

    await decorated()
    try:
      with log.step("risky"):
        raise KeyError("boom")
    except KeyError:
      log.exception("it failed")

    # Error results nobody looked at.
    def made() -> Err[ValueError]:
      return Err(ValueError("lost"))

    def trips(body: Any) -> str:
      try:
        with watching():
          body()
      except UnhandledResult as error:
        return str(error)
      return ""

    check(
      "a handler that drops an Err fails, naming the error and where it was made",
      "lost" in trips(made) and "made" in trips(made) and "smoke.py" in trips(made),
      trips(made),
    )

    def matched() -> None:
      match made():
        case Err(ValueError() as error):
          assert str(error) == "lost"

    def raised() -> None:
      made()
      raise RuntimeError("the real failure")

    try:
      with watching():
        raised()
    except RuntimeError as error:
      str(error)

    async def spawned() -> str:
      try:
        with watching():

          async def child() -> None:
            made()

          await asyncio.create_task(child())
      except UnhandledResult as error:
        return str(error)
      return ""

    before = len(catch.records)
    made()
    gc.collect()
    dropped = [
      r
      for r in catch.records[before:]
      if "dropped without being looked at" in r.getMessage()
    ]
    check(
      "outside a handler a dropped Err is logged when it is collected",
      len(dropped) == 1
      and dropped[0].levelno == logging.ERROR
      and "lost" in dropped[0].getMessage(),
      [r.getMessage() for r in catch.records[before:]],
    )
    before = len(catch.records)
    made().map(str)
    gc.collect()
    check(
      "map passes an Err along without handling it: dropping the result is still logged",
      any(
        "dropped without being looked at" in r.getMessage()
        for r in catch.records[before:]
      ),
      [r.getMessage() for r in catch.records[before:]],
    )
    before = len(catch.records)
    made().unwrap_or(None)
    gc.collect()

    try:
      with handling("svc", "event x", interaction=5):
        log.info("inside")
        made()
    except UnhandledResult:
      pass
    next(r for r in catch.records if r.getMessage().startswith("inside"))
  finally:
    root.removeHandler(catch)
    root.setLevel(previous)


async def error_hook_scenarios() -> None:
  print("error hook: what an interaction does when its handler raised")
  from micro.discord.interactions import (
    Commands,
    Flow,
    InteractionRouter,
  )
  from micro.discord.ui import Draft
  from micro.result import Err

  class Recorder:
    """Stands in for the HTTP client: records the interaction responses sent."""

    def __init__(self) -> None:
      self.sent: list[Any] = []

    async def call(self, operation: str, **parts: Any) -> Any:
      self.sent.append((operation, parts.get("body")))

  def flow_for(recorder: Recorder, number: int) -> Flow:
    payload = {
      "id": str(1000000000000000 + number), "token": f"t{number}",
      "application_id": "100", "type": 2, "data": {"name": "x"}, "user": {"id": "1"},
    }  # fmt: skip
    return Flow(payload, http=recorder, key="x")  # type: ignore[arg-type]

  async def run(commands: Commands, number: int) -> Recorder:
    recorder = Recorder()
    await commands.handle(flow_for(recorder, number))
    return recorder

  def boom(commands: Commands) -> None:
    @commands.use
    async def fails(flow: Flow, next: Any) -> None:
      raise RuntimeError("boom")

  default = Commands(Service("errors.default"))
  boom(default)
  recorder = await run(default, 1)
  body = recorder.sent[0][1]["data"] if recorder.sent else {}
  check(
    "by default the user gets an ephemeral 'Something went wrong.'",
    len(recorder.sent) == 1
    and body.get("content") == "Something went wrong."
    and body.get("flags") == 64,
    recorder.sent,
  )

  dropping = Commands(Service("errors.dropping"))

  @dropping.use
  async def drops(flow: Flow, next: Any) -> None:
    Err(ValueError("lost"))
    await next()

  recorder = await run(dropping, 2)

  seen: list[BaseException] = []
  custom = Commands(Service("errors.custom"))
  boom(custom)

  @custom.on_error
  async def failed(flow: Flow, error: BaseException) -> None:
    seen.append(error)
    await flow.interaction.respond(Draft(f"Custom: {error}", ephemeral=True))

  recorder = await run(custom, 3)
  check(
    "an error hook replaces the default, and gets the flow and the error",
    len(recorder.sent) == 1
    and recorder.sent[0][1]["data"]["content"] == "Custom: boom"
    and len(seen) == 1
    and isinstance(seen[0], RuntimeError),
    recorder.sent,
  )

  quiet = Commands(Service("errors.quiet"))
  boom(quiet)

  @quiet.on_error
  async def say_nothing(flow: Flow, error: BaseException) -> None:
    return None

  broken = Commands(Service("errors.broken"))
  boom(broken)

  @broken.on_error
  async def also_fails(flow: Flow, error: BaseException) -> None:
    raise KeyError("the hook itself broke")

  check(
    "a hook that raises is logged and does not escape",
    (await run(broken, 5)).sent == [],
  )

  InteractionRouter()


async def config_scenarios() -> None:
  print("config: typed, shared, revision-safe settings with refresh middleware")
  from pydantic import BaseModel, ConfigDict

  import micro.config as config_module

  # The real backoff (1 s, 2 s, 4 s, ...) is what protects a deployment; a test of the
  # retrying only needs the retries to happen, so it runs on a much shorter one.
  config_module.default_backoff = lambda attempt: 0.2 * attempt

  from micro.config import (
    ConfigConflict,
    ConfigRejected,
    Refresh,
  )

  class Limits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    rate: int = 10
    name: str = "default"

  port = free_port()
  binary = shutil.which("nats-server") or str(ROOT / ".venv/bin/nats-server")
  url = f"nats://127.0.0.1:{port}"
  with tempfile.TemporaryDirectory() as store:

    async def serve() -> Any:
      proc = await asyncio.create_subprocess_exec(
        binary, "-js", "-p", str(port), "-sd", store,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
      )  # fmt: skip
      await wait_listening(port)
      return proc

    server = await serve()
    try:
      a = Runtime(url, name="a", reconnect_time_wait=0.2)
      b = Runtime(url, name="b", reconnect_time_wait=0.2)
      await a.start()
      await b.start()

      one, two = await asyncio.gather(
        a.config("limits", Limits, bootstrap=Limits(rate=1)),
        b.config("limits", Limits, bootstrap=Limits(rate=2)),
      )
      check(
        "racing first starts create one document, and both see it",
        one.value == two.value
        and one.revision == two.revision
        and one.value.rate in (1, 2),
        (one.value, two.value),
      )
      first = one.revision
      assert first is not None

      # Revision-safe writes
      stale = await one.read()
      written = await one.update(rate=20)
      await two.wait_for(written.revision, timeout=5)
      try:
        await one.set(
          stale.value.model_copy(update={"rate": 99}), revision=stale.revision
        )
        conflicted = False
      except ConfigConflict:
        conflicted = True
      check(
        "a write at a stale revision is refused",
        conflicted and (await one.read()).value.rate == 20,
      )
      results = await asyncio.gather(
        *(
          one.update(lambda c: c.model_copy(update={"rate": c.rate + 1}))
          for _ in range(5)
        ),
        *(
          two.update(lambda c: c.model_copy(update={"rate": c.rate + 1}))
          for _ in range(5)
        ),
      )
      check(
        "concurrent updates never lose one",
        (await one.read()).value.rate == 30,
        (await one.read()).value.rate,
      )
      last = max(r.revision for r in results)
      await one.wait_for(last, timeout=5)
      await two.wait_for(last, timeout=5)
      await one.update(rate=30)
      try:
        await one.update(rate="lots")  # type: ignore[arg-type]
        invalid_write = False
      except Exception:
        invalid_write = True
      check(
        "an invalid value is refused before it is written",
        invalid_write and (await one.read()).revision == last,
      )

      # Middleware: order, old/new, reject
      seen: list[Any] = []

      async def record(refresh: Refresh[Limits], next: Any) -> None:
        seen.append(
          (refresh.old.rate, refresh.new.rate, refresh.initial, refresh.attempt)
        )
        await next()

      async def guard(refresh: Refresh[Limits], next: Any) -> None:
        if refresh.new.rate < 0:
          raise refresh.reject("negative")
        await next()

      one.use(record)
      one.use(guard)
      issues: list[Any] = []
      one.on_error(issues.append)
      applied: list[Any] = []
      one.on_change(applied.append)
      ok = await two.update(rate=40)
      await one.wait_for(ok.revision, timeout=5)
      bad = await two.update(rate=-1)
      try:
        await one.wait_for(bad.revision, timeout=5)
        waited = "applied"
      except ConfigRejected:
        waited = "rejected"
      check(
        "rejected change: snapshot kept, waiter told, error reported",
        waited == "rejected"
        and one.value.rate == 40
        and [i.kind for i in issues] == ["rejected"],
        (waited, issues),
      )
      good = await two.update(rate=50)
      await one.wait_for(good.revision, timeout=5)

      # Failure keeps the snapshot and retries
      fails = {"left": 2}

      async def flaky(refresh: Refresh[Limits], next: Any) -> None:
        if refresh.new.name == "flaky" and fails["left"] > 0:
          fails["left"] -= 1
          raise RuntimeError("downstream is down")
        await next()

      one.use(flaky)
      issues.clear()
      flaky_write = await two.update(name="flaky")
      await asyncio.sleep(0.3)
      check(
        "a failing refresh keeps the previous snapshot",
        one.value.name == "default"
        and one.revision != flaky_write.revision
        and any(i.kind == "failed" for i in issues),
      )
      await one.wait_for(flaky_write.revision, timeout=10)

      # Defer
      hold = {"on": True}

      async def gate(refresh: Refresh[Limits], next: Any) -> None:
        if refresh.new.rate == 77 and hold["on"]:
          raise refresh.defer()
        await next()

      one.use(gate)
      deferred = await two.update(rate=77)
      await asyncio.sleep(0.3)
      hold["on"] = False
      one.retry()
      await one.wait_for(deferred.revision, timeout=5)

      # Latest wins while deferred
      hold["on"] = True
      await two.update(rate=77, name="x")
      latest = await two.update(rate=78)
      await one.wait_for(latest.revision, timeout=5)

      # Invalid stored value is reported, not fatal
      issues.clear()
      table = await a.table(subjects.CONFIG_BUCKET, dict)
      await table.put("limits", {"rate": "not a number"})
      await asyncio.sleep(0.3)
      recovered = await two.set(Limits(rate=5))
      await one.wait_for(recovered.revision, timeout=5)

      # watch()
      got: list[int] = []

      async def collect() -> None:
        async for change in one.watch():
          got.append(change.new.rate)
          if len(got) == 2:
            return

      watcher = asyncio.create_task(collect())
      await asyncio.sleep(0.05)
      await two.update(rate=6)
      await two.update(rate=7)
      await asyncio.wait_for(watcher, 5)

      # Reconnect: the server goes away and comes back
      server.terminate()
      await server.wait()
      await asyncio.sleep(0.5)
      server = await serve()
      outage = None
      for _ in range(60):
        try:
          outage = await two.update(rate=8)
          break
        except Exception:
          await asyncio.sleep(0.25)
      assert outage is not None
      await one.wait_for(outage.revision, timeout=20)
      check(
        "after the server restarts, changes still arrive",
        one.value.rate == 8 and one.revision == outage.revision,
      )

      # Persistence across process restarts
      await b.close()
      c = Runtime(url, name="c")
      await c.start()
      again = await c.config("limits", Limits, bootstrap=Limits(rate=999))

      # micro configure: the editor's logic, driven by keys against the real table
      from micro._configure import Configure
      from micro.gateway import GatewaySettings

      await a.config("gateway", GatewaySettings)
      ctable = await a.table(subjects.CONFIG_BUCKET, dict)
      app = Configure(
        ctable, {"gateway": GatewaySettings, "limits": None}, title="test"
      )
      await app.load()

      async def stored(name: str) -> dict[str, Any]:
        found = await ctable.get(name)
        assert found is not None
        return found.value

      async def press(*keys: str) -> None:
        for key in keys:
          await app.handle(key)

      async def typed(text: str) -> None:
        await press(*text)

      await press("down", "enter")  # open limits (a table with no known model)
      await press("enter")
      await typed("99")
      await press("enter")
      await press("a")
      await typed("pool=4")
      await press("enter")
      await press("esc", "up", "enter", "down", "enter")  # gateway, then its intents
      await typed("unprivileged,message_content")
      await press("enter")
      await stored("gateway")
      await press("down", "down", "down", "enter")  # lease_ttl
      await typed("1")
      await press("enter")
      await press("up", "up", "up", "enter", "esc")
      await ctable.put("limits", {"rate": 5, "pool": 4})
      follower = asyncio.create_task(app.follow())
      await asyncio.sleep(0.3)
      await ctable.put("limits", {"rate": 6, "pool": 4})
      await asyncio.sleep(0.5)
      follower.cancel()

      # Cleanup
      from micro.config import ConfigClosed

      ended: list[str] = []

      async def iterate() -> None:
        async for _ in again.watch():
          pass
        ended.append("watch")

      iterating = asyncio.create_task(iterate())
      waiting = asyncio.create_task(again.wait_for(10**12))
      await asyncio.sleep(0.05)
      await c.close()
      await a.close()
      await asyncio.wait_for(iterating, 5)
      try:
        await asyncio.wait_for(waiting, 5)
      except ConfigClosed:
        pass
      await asyncio.sleep(0.1)
    finally:
      server.terminate()
      await server.wait()


async def gateway_config_scenarios() -> None:
  print("gateway intents and settings: one way to set intents")
  import hikari

  from micro.gateway import GatewayControl

  GatewayWorker(TOKEN)
  unprivileged = hikari.Intents.ALL_UNPRIVILEGED
  async with Stack(App(), seed_intents=False) as s:
    f = s.fake
    await f.until(lambda: f.identifies >= 1, 15)
    check(
      "until intents are set, workers connect with Discord's unprivileged set",
      int(list(f.sessions.values())[-1].identify["intents"]) == int(unprivileged),
      list(f.sessions.values())[-1].identify.get("intents"),
    )

  wide = unprivileged | hikari.Intents.MESSAGE_CONTENT
  async with Stack(App(), intents=wide, extra_gateways=1) as s:
    f = s.fake
    control = GatewayControl(s.runtime)
    await f.until(lambda: f.identifies >= 1, 15)
    workers = [w for w in s.runtime.components if isinstance(w, GatewayWorker)]
    first = (await control.status()).desired
    assert first is not None
    identified = f.identifies
    new = wide | hikari.Intents.GUILD_MEMBERS
    await control.set_intents("unprivileged,message_content,guild_members")
    check(
      "set_intents starts a new generation that identifies with them",
      await f.until(lambda: f.identifies > identified, 20)
      and int(list(f.sessions.values())[-1].identify["intents"]) == int(new),
      [x.identify.get("intents") for x in f.sessions.values()],
    )
    await control.status()
    check(
      "the new generation takes over once its shards are ready",
      await _until_async(
        lambda: control.status(),
        lambda st: st.active is not None and st.active.id == first.id + 1,
        20,
      ),
    )
    await control.status()
    await control.set_intents(int(new))
    try:
      await control.set_intents("nonsense")
    except ValueError:
      pass
    await control.set_shard_count(1)

    await control.configure(max_concurrency=2, lease_ttl=6.0)
    await _until_async(
      lambda: asyncio.sleep(0, [w.max_concurrency for w in workers]),
      lambda values: values == [2, 2],
      10,
    )
    config = await control.settings()
    # Writing the table directly (as `micro configure` does) is enough: the workers
    # follow it and make a generation match.
    before = (await control.status()).desired
    assert before is not None
    await config.update(shard_count=2)
    check(
      "editing the table rolls a generation with the new shard count",
      await _until_async(
        lambda: control.status(),
        lambda st: (
          st.desired is not None
          and st.desired.id > before.id
          and st.desired.shard_count == 2
        ),
        20,
      ),
    )
    await control.update_presence(status="idle")

    async def sent(command: Any) -> None:
      """Send a shard control once some worker owns that shard (they connect in turn)."""
      from micro.errors import RoutingError

      deadline = time.monotonic() + 20
      while True:
        try:
          return await command()
        except RoutingError:
          if time.monotonic() > deadline:
            raise
          await asyncio.sleep(0.1)

    await sent(lambda: control.update_presence(status="dnd", shard_id=1))

    def shard_status(shard: int) -> list[str]:
      return [d["status"] for number, d in f.presence_updates if number == shard]

    await eventually(lambda: _value(shard_status(1)), lambda got: "dnd" in got)
    check(
      "a shard's own presence reaches that shard only, the shared one reaches the rest",
      shard_status(1)[-1] == "dnd" and "dnd" not in shard_status(0),
      (shard_status(0), shard_status(1)),
    )
    from micro.gateway._control import ShardLease

    leases = await s.runtime.table(subjects.SHARDS_BUCKET, ShardLease)

    async def lease_presence() -> list[Any]:
      held = await leases.items()
      return [entry.value.presence for key, entry in held.items() if key.endswith(".1")]

    carried = await eventually(
      lease_presence,
      lambda found: any(p is not None and p.status == "dnd" for p in found),
    )
    check(
      "a shard's own presence is kept in its lease, so a handover carries it",
      any(p is not None and p.status == "dnd" for p in carried),
      carried,
    )
    await sent(lambda: control.reset_presence(1))
    await eventually(lambda: _value(shard_status(1)), lambda got: got[-1] == "idle")
    check(
      "resetting a shard's presence takes it back to the shared one",
      shard_status(1)[-1] == "idle",
      shard_status(1),
    )
    await config.read()


async def _value(value: Any) -> Any:
  return value


async def eventually(read: Any, ok: Any = bool, timeout: float = 15) -> Any:
  """Poll an async reader until `ok(value)`, and return the value (the tests wait for
  what they expect to happen, not for a time to pass)."""
  deadline = time.monotonic() + timeout
  value = await read()
  while not ok(value) and time.monotonic() < deadline:
    await asyncio.sleep(0.02)
    value = await read()
  return value


async def _until_async(read: Any, ok: Any, timeout: float) -> bool:
  """Poll an async reader until `ok(value)`; the tests' stand-in for a watch."""
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    if ok(await read()):
      return True
    await asyncio.sleep(0.05)
  return False


async def idle_scenarios() -> None:
  print("idle: an idle deployment does no work")
  async with Stack(App(), extra_gateways=1) as s:
    f = s.fake
    await f.until(lambda: s.names() == ["feedback", "hello", "slow"], 10)
    workers = [w for w in s.runtime.components if isinstance(w, GatewayWorker)]
    await f.until(lambda: all(w.ready for w in workers), 15)
    await asyncio.sleep(0.5)  # let the start-up churn settle
    counts = {w.name: 0 for w in workers}
    for worker in workers:
      original = worker._reconcile  # pyright: ignore[reportPrivateUsage]

      async def counted(original: Any = original, name: str = worker.name) -> None:
        counts[name] += 1
        await original()

      worker._reconcile = counted  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    await asyncio.sleep(1.5)
    # One pass every lease_ttl / 3 (3.3 s) per worker is the design; a feedback loop
    # (a lease renewal waking the loop that renews it) runs thousands of times a second.
    check(
      "an idle Gateway reconciles on its timer, not in a loop",
      all(count <= 6 for count in counts.values()),
      counts,
    )


async def sync_scenarios() -> None:
  print("sync: command registration under failure")
  async with Stack(App()) as s:
    f = s.fake
    await f.until(lambda: s.names() == ["feedback", "hello", "slow"], 10)
    puts = len(f.where("PUT", r"/commands$"))
    check("registered with one bulk overwrite", puts == 1, puts)

    from nats.js.api import DiscardPolicy, StreamConfig

    js = s.runtime.jetstream

    async def stored(bucket: str) -> int:
      return (await js.stream_info(f"KV_{bucket}")).state.messages

    table = await s.runtime.table("smoke_purge", dict)
    made = (await js.stream_info("KV_smoke_purge")).config
    check(
      "a table's stream allows message TTL and expires its markers, set by Micro",
      bool(made.allow_msg_ttl) and bool(made.subject_delete_marker_ttl),
      (made.allow_msg_ttl, made.subject_delete_marker_ttl),
    )
    revision = await table.put("a", {"x": 1})
    wrong = await table.delete("a", revision=revision + 100)
    kept = await table.get("a")
    right = await table.delete("a", revision=revision)
    gone = await table.get("a")
    emptied = await eventually(
      lambda: stored("smoke_purge"), lambda count: count == 0, 15
    )
    check(
      "a delete is a purge: the revision check still holds, and the marker goes by itself",
      wrong is False
      and kept is not None
      and right is True
      and gone is None
      and emptied == 0,
      (wrong, kept, right, gone, emptied),
    )

    # A bucket an older nats-py made (no message TTL), with a tombstone from a plain delete.
    await js.add_stream(
      StreamConfig(
        name="KV_smoke_old",
        subjects=["$KV.smoke_old.>"],
        allow_direct=True,
        allow_rollup_hdrs=True,
        deny_delete=True,
        discard=DiscardPolicy.NEW,
        duplicate_window=120,
        max_consumers=-1,
        max_msgs=-1,
        max_msgs_per_subject=1,
        num_replicas=s.runtime.replicas,
        storage=s.runtime.storage,
      )
    )
    old = await js.key_value("smoke_old")
    await old.put("k", b"{}")
    await old.delete("k")
    before = await stored("smoke_old")
    upgraded = await s.runtime.table("smoke_old", dict)
    upgraded_config = (await js.stream_info("KV_smoke_old")).config
    allowed = (
      upgraded_config.allow_msg_ttl and upgraded_config.subject_delete_marker_ttl
    )
    after = await stored("smoke_old")
    revision = await upgraded.put("b", {"y": 2})
    await upgraded.delete("b", revision=revision)
    cleared = await eventually(
      lambda: stored("smoke_old"), lambda count: count == 0, 15
    )
    check(
      "an older bucket is upgraded when opened: its old tombstones are purged and deletes then purge",
      before == 1 and bool(allowed) and after == 0 and cleared == 0,
      (before, allowed, after, cleared),
    )
    from micro.discord.interactions._sync import command_id

    registered = {c["name"]: c for c in f.commands.get("global", [])}
    check(
      "a global command that sets neither gets every install type and every context",
      registered.get("hello", {}).get("integration_types") == [0, 1]
      and registered.get("hello", {}).get("contexts") == [0, 1, 2],
      registered.get("hello"),
    )
    hello = await command_id(s.runtime, "hello")
    check(
      "the ids Discord gave the commands are stored and can be looked up",
      bool(hello) and await command_id(s.runtime, "nope") is None,
      hello,
    )
    await s.sync.sync()
    check(
      "an unchanged pass does not call Discord again",
      len(f.where("PUT", r"/commands$")) == puts,
    )

    want = ["feedback", "hello", "slow"]
    f.commands["global"] = []  # someone cleared them in the developer portal
    await s.sync.sync()
    await s.sync.sync(verify={"global"})
    check(
      "a verifying pass (micro commands sync) repairs the drift",
      s.names() == want,
      s.names(),
    )

    f.commands["global"] = []
    await s.runtime.add(CommandSync("command-sync-restarted"))

  async with Stack(App(), guilds=("500",)) as s:
    f = s.fake
    f.rate_limit(r"/applications/\d+/commands$", retry_after=0.1, times=2)
    check(
      "429s on the bulk overwrite are retried",
      await f.until(lambda: s.names() == ["feedback", "hello", "slow"], 15),
      [c.status for c in f.where("PUT", r"/commands$")],
    )

  invalid_app = App()
  async with Stack(invalid_app, guilds=("500",)) as s:
    f = s.fake
    await f.until(lambda: s.names() == ["feedback", "hello", "slow"], 12)
    invalid = {
      "code": 50035,
      "message": "Invalid Form Body",
      "errors": {
        "0": {
          "name": {"_errors": [{"code": "X", "message": "Command name is invalid"}]}
        }
      },
    }
    f.fail(r"/guilds/500/commands$", method="PUT", status=400, body=invalid, times=None)
    errors: list[str] = []

    class Grab(logging.Handler):
      def emit(self, record: logging.LogRecord) -> None:
        errors.append(record.getMessage())

    grab = Grab(level=logging.INFO)
    logging.getLogger().addHandler(grab)
    from micro.discord.interactions import (
      COMMANDS_REFUSED,
      COMMANDS_SYNCED,
      CommandsRefused,
      CommandsSynced,
    )

    outcomes: list[Any] = []
    watcher = Service("command-outcomes")

    @watcher.listen(COMMANDS_REFUSED)
    async def on_refused(ctx: Context, event: CommandsRefused) -> None:
      outcomes.append(event)

    @watcher.listen(COMMANDS_SYNCED)
    async def on_synced(ctx: Context, event: CommandsSynced) -> None:
      outcomes.append(event)

    await s.runtime.add(watcher)
    try:
      await invalid_app.dynamic.add("bad", "Refused by Discord", guild_id=500)
      await f.until(lambda: bool(errors), 10)
      await asyncio.sleep(3)  # the old loop retried within 0.5 s, 1 s, 2 s
      puts = len(f.where("PUT", r"/guilds/500/commands$"))
      refusal = await invalid_app.dynamic.refusal(guild_id=500)
      check(
        "a command Discord refuses is readable state, named, and not sent again",
        puts == 1
        and refusal is not None
        and refusal.blamed == ["1:bad"]
        and "/bad name: Command name is invalid" in refusal.detail
        and any("/bad name: Command name is invalid" in line for line in errors),
        (puts, refusal, errors),
      )
      f.clear_faults()
      await invalid_app.dynamic.add("bad", "Fixed now", guild_id=500)
      check(
        "changing it sends it again, and the refusal is gone",
        await f.until(lambda: "bad" in s.names("500"), 10)
        and await eventually(
          lambda: invalid_app.dynamic.refusal(guild_id=500), lambda r: r is None
        )
        is None,
        s.names("500"),
      )
      await f.until(lambda: any(isinstance(o, CommandsSynced) for o in outcomes), 10)
      refusal = next((o for o in outcomes if isinstance(o, CommandsRefused)), None)
      synced = next((o for o in outcomes if isinstance(o, CommandsSynced)), None)
      check(
        "a refusal and the later success arrive as events, naming the command",
        refusal is not None
        and refusal.scope == "500"
        and refusal.blamed == ["1:bad"]
        and refusal.code == 50035
        and synced is not None
        and synced.scope == "500"
        and "1:bad" in synced.ids,
        outcomes,
      )
    finally:
      logging.getLogger().removeHandler(grab)

  limited_app = App()
  async with Stack(limited_app, guilds=("500",)) as s:
    f = s.fake
    await f.until(lambda: s.names() == ["feedback", "hello", "slow"], 12)
    from datetime import UTC, datetime

    from micro.discord.interactions import COMMANDS_RETRY, CommandsRetry
    from micro.scheduler import Timers

    f.fail(
      r"/guilds/500/commands$",
      method="PUT",
      status=429,
      body={
        "message": "Max number of daily application command creates has been reached (200)",
        "code": 30034,
        "retry_after": 1,  # Discord's real wait is until the limit resets
        "global": False,
      },
      headers={"Retry-After": "1"},
      times=None,
    )
    await limited_app.dynamic.add("daily", "Over the limit", guild_id=500)
    timers = Timers(s.runtime)
    timer = await eventually(lambda: timers.get("micro.commands.retry.500"))
    await asyncio.sleep(3)  # neither the HTTP worker nor the sync loop sends it again
    puts = len(f.where("PUT", r"/guilds/500/commands$"))
    wait = (timer.at - datetime.now(UTC)).total_seconds() if timer else 0
    until = await limited_app.dynamic.held_until(guild_id=500)
    check(
      "the daily limit is not retried; the hold is readable and a timer ends it in 24 hours",
      puts == 1
      and 23 * 3600 < wait <= 24 * 3600
      and until is not None
      and abs((until - timer.at).total_seconds()) < 1,
      (puts, wait, until),
    )
    f.clear_faults()
    await s.runtime.jetstream.publish(  # what the timer publishes when it fires
      COMMANDS_RETRY.subject,
      COMMANDS_RETRY.encode_json(CommandsRetry(scope="500")),
      stream="MICRO_EVENTS",
    )
    check(
      "when it fires, the hold ends and the scope is sent again",
      await f.until(lambda: "daily" in s.names("500"), 10)
      and await limited_app.dynamic.held_until(guild_id=500) is None,
      s.names("500"),
    )
    await timers.cancel("micro.commands.retry.500")

  async with Stack(App(guild_commands=(666,)), guilds=("500",)) as s:
    f = s.fake
    f.forbidden_guilds.add("666")  # the bot was removed from this guild
    await f.until(lambda: s.names() == ["feedback", "hello", "slow"], 12)

  async with Stack(App(), presence_ttl=3) as s:
    from micro.discord.interactions import SYNC_LOCK, sync_commands

    async def consumers() -> int:
      return (await s.runtime.jetstream.account_info()).consumers

    settled = await consumers()
    for _ in range(100):  # startup creates consumers: wait until the count holds still
      await asyncio.sleep(0.15)
      now = await consumers()
      if now == settled:
        break
      settled = now
    await consumers()
    http = DiscordHTTPClient(s.runtime)
    application = str((await http.call("get_my_application"))["id"])
    locks = await s.runtime.locks()
    for _ in range(20):
      async with locks.hold(SYNC_LOCK, ttl=30):
        await sync_commands(s.runtime, http, application, verify={"global"})
    await asyncio.sleep(
      2.5
    )  # presence refreshes (every second here); an idle CommandSync must not poll


async def cli_dev_scenarios() -> None:
  await cli_scenarios(dev=True)


async def cli_scenarios(dev: bool = False) -> None:
  print(
    "cli: `micro dev`"
    if dev
    else "cli: the server and the nodes, as separate processes"
  )
  from micro.launch import reachable

  bin_dir = ROOT / ".venv/bin"
  env = os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
  micro = [sys.executable, "-m", "micro"]
  procs: list[Any] = []

  def project(directory: Path, port: int) -> None:
    (directory / "micro.toml").write_text(
      f'name = "demo"\nnats = "nats://127.0.0.1:{port}"\n'
      '[processes.app]\ncomponents = ["services.*"]\nreplicas = 1\n'
    )
    (directory / "services/probe").mkdir(parents=True)
    (directory / "services/__init__.py").write_text("")
    (directory / "services/probe/__init__.py").write_text(
      "from micro.service import Service\n\nservice = Service('probe')\n"
    )

  async def cli(directory: Path, *args: str, merge: bool = True) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
      *micro,
      *args,
      cwd=directory,
      env=env,
      stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.STDOUT if merge else asyncio.subprocess.DEVNULL,
    )
    out, _ = await asyncio.wait_for(proc.communicate(), 60)
    return proc.returncode or 0, out.decode()

  async def long_running(directory: Path, *args: str) -> Any:
    """Like a terminal's foreground job: its own process group, stopped with Ctrl-C."""
    proc = await asyncio.create_subprocess_exec(
      *micro,
      *args,
      cwd=directory,
      env=env,
      stdout=asyncio.subprocess.DEVNULL,
      stderr=asyncio.subprocess.DEVNULL,
      start_new_session=True,
    )
    procs.append(proc)
    return proc

  async def ctrl_c(proc: Any) -> int | None:
    os.killpg(proc.pid, signal.SIGINT)
    try:
      return await asyncio.wait_for(proc.wait(), 30)
    except TimeoutError:
      return None

  async def until(check: Callable[[], Awaitable[bool]], timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
      if await check():
        return True
      await asyncio.sleep(0.2)
    return await check()

  async def cli_report(directory: Path) -> dict[str, Any]:
    """What `micro nodes list --json` prints (a process of its own each time)."""
    code, out = await cli(directory, "nodes", "list", "--json", merge=False)
    return (
      json.loads(out) if code == 0 and out.strip() else {"nodes": {}, "components": []}
    )

  watching: dict[int, Runtime] = {}

  async def report(directory: Path) -> dict[str, Any]:
    """The same report, read over one connection kept open: the tests poll it, and a
    process per poll would be most of what they cost."""
    from micro.launch import NODE_KIND

    if port not in watching:
      if not await reachable("127.0.0.1", port):
        return {"nodes": {}, "components": []}
      try:
        runtime = Runtime(f"nats://127.0.0.1:{port}", name="watch")
        await runtime.start()
        watching[port] = runtime
      except Exception:
        return {"nodes": {}, "components": []}
    runtime = watching[port]
    nodes = {
      e.name: e
      for e in runtime.directory.entries(NODE_KIND)
      if e.metadata.get("deployment") == "demo"
    }
    found: dict[str, Any] = {"nodes": {}, "components": []}
    for node in sorted(nodes):
      try:
        reply = await runtime.nats.request(
          subjects.node("demo", node, "ps"), b"{}", timeout=5
        )
      except Exception:
        reply = None  # the node left between the listing and the question
      if reply is not None:
        found["nodes"][node] = {
          k: v for k, v in json.loads(reply.data).items() if k != "ok"
        }
    for entry in runtime.directory.entries():
      if entry.kind not in ("runtime", NODE_KIND):
        found["components"].append({"kind": entry.kind, "name": entry.name})
    return found

  async def stop_watching() -> None:
    """Close the report connection while its server is still there."""
    for opened in watching.values():
      await opened.close()
    watching.clear()

  if not dev:
    with tempfile.TemporaryDirectory() as raw:
      d = Path(raw)
      port = free_port()
      project(d, port)
      try:
        (d / "no-server.toml").write_text(
          (d / "micro.toml").read_text() + "\n[nats_server]\nenabled = false\n"
        )
        code, out = await cli(d, "dev", "--config", "no-server.toml")
        code, out = await cli(d, "server", "status")

        server = await long_running(d, "server", "start")
        check(
          "micro server start brings NATS up on its own",
          await until(lambda: reachable("127.0.0.1", port), 20),
        )
        code, out = await cli(d, "server", "start")
        check(
          "a second server start refuses",
          code == 1 and "already running" in out,
          (code, out),
        )
        code, out = await cli(d, "server", "status", merge=False)

        code, out = await cli(d, "worker", "nope")
        with tempfile.TemporaryDirectory() as empty:
          code, out = await cli(Path(empty), "worker", "app")
        code, out = await cli(d, "worker")
        solo = await long_running(d, "worker", "app")
        async with Runtime(f"nats://127.0.0.1:{port}", name="watcher") as watcher:

          async def probe_present() -> bool:
            return any(e.name == "probe" for e in watcher.directory.entries())

          check(
            "a worker alone hosts its components against the server",
            await until(probe_present, 20),
          )
          check("Ctrl-C stops a worker cleanly", await ctrl_c(solo) == 0)

          async def probe_gone() -> bool:
            return not await probe_present()

        alpha = await long_running(d, "dev", "--name", "alpha")
        check(
          "a node starts against the running server and runs its processes",
          await until(lambda: _count(report(d), "alpha", 1)),
          None,
        )
        beta = await long_running(d, "dev", "--name", "beta")
        check(
          "a second node joins the same deployment",
          await until(lambda: _count(report(d), "beta", 1)),
          None,
        )

        async def both_listed() -> bool:
          body = await cli_report(d)
          probes = [c for c in body["components"] if c["name"] == "probe"]
          return sorted(body["nodes"]) == ["alpha", "beta"] and len(probes) == 2

        code, out = await cli(d, "dev", "--name", "alpha")
        code, out = await cli(d, "dev", "scale", "app", "2")
        code, out = await cli(d, "dev", "scale", "app", "2", "--node", "alpha")
        body = await report(d)
        {n: len(v["processes"]) for n, v in body["nodes"].items()}
        before = {c["pid"] for c in body["nodes"]["beta"]["processes"]}
        code, out = await cli(d, "dev", "roll", "app", "--node", "beta")
        after = {c["pid"] for c in (await report(d))["nodes"]["beta"]["processes"]}
        check(
          "roll replaces every process of that node",
          code == 0 and not (before & after) and len(after) == 1,
          (code, before, after),
        )

        check("Ctrl-C stops a node cleanly", await ctrl_c(alpha) == 0)
        body = await report(d)
        await stop_watching()
        await ctrl_c(beta)
        check(
          "Ctrl-C stops the server on its own",
          await ctrl_c(server) == 0 and not await reachable("127.0.0.1", port),
        )
      finally:
        for proc in procs:
          if proc.returncode is None:
            with __import__("contextlib").suppress(ProcessLookupError):
              os.killpg(proc.pid, signal.SIGKILL)

  if dev:
    with tempfile.TemporaryDirectory() as raw:
      d = Path(raw)
      port = free_port()
      project(d, port)
      up = await long_running(d, "dev")
      try:
        check(
          "micro dev runs the server and the processes together",
          await until(lambda: _count(report(d), None, 1), 30)
          and await reachable("127.0.0.1", port),
        )
        await stop_watching()
        code = await ctrl_c(up)
      finally:
        if up.returncode is None:
          os.killpg(up.pid, signal.SIGKILL)


async def _count(
  body: Awaitable[dict[str, Any]], node: str | None, expected: int
) -> bool:
  nodes = (await body)["nodes"]
  if node is None:
    return any(len(v["processes"]) == expected for v in nodes.values())
  return node in nodes and len(nodes[node]["processes"]) == expected


async def _micro_process(directory: Path, *args: str) -> tuple[int, str]:
  """`micro ...` as its own process, for what depends on the real environment."""
  proc = await asyncio.create_subprocess_exec(
    sys.executable,
    "-m",
    "micro",
    *args,
    cwd=directory,
    env=os.environ | {"PATH": os.environ["PATH"]},
    stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.STDOUT,
  )
  out, _ = await asyncio.wait_for(proc.communicate(), 60)
  return proc.returncode or 0, out.decode()


async def _micro(directory: Path, *args: str, merge: bool = True) -> tuple[int, str]:
  """`micro ...` run in this process (the scenario is forked, so its directory and
  environment are its own): a process per command is most of what these tests cost."""
  import contextlib
  import io

  from micro import cli as micro_cli

  def run() -> tuple[int, str]:
    out = io.StringIO()
    err = out if merge else io.StringIO()
    code: Any = 0
    before = os.getcwd()
    os.chdir(directory)
    try:
      with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
          code = micro_cli.main(list(args))
        except SystemExit as stop:
          code = stop.code or 0
    finally:
      os.chdir(before)
    return int(code), out.getvalue()

  return await asyncio.to_thread(run)


def _git(repo: Path, *args: str) -> str:
  done = subprocess.run(
    ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
    cwd=repo, capture_output=True, text=True, check=True,
  )  # fmt: skip
  return done.stdout.strip()


def _commit(repo: Path, message: str, tag: str | None = None) -> str:
  _git(repo, "add", "-A")
  _git(repo, "commit", "-qm", message)
  if tag:
    _git(repo, "tag", tag)
  return _git(repo, "rev-parse", "HEAD")


def _upstream(root: Path) -> Path:
  """A git repository standing in for Micro's examples: the real hello, chat and
  ticker, plus a template and a package that has one file for every outcome."""
  repo = root / "upstream"
  repo.mkdir()
  _git(repo, "init", "-q", "-b", "main")
  for name in ("hello", "chat", "ticker"):
    shutil.copytree(
      ROOT / "packages" / name,
      repo / "packages" / name,
      ignore=shutil.ignore_patterns("__pycache__"),
    )
  tpl = repo / "packages/tpl"
  tpl.mkdir(parents=True)
  (tpl / "package.toml").write_text('description = "A template; name it."\n')
  (tpl / "__init__.py.tmpl").write_text(
    '"""The ${name} service."""\nname = "${name}"\n'
  )
  demo = repo / "packages/demo"
  demo.mkdir(parents=True)
  for name in (
    "plain", "edited", "both", "clash", "deleted", "gone", "same", "dropped", "orphan",
  ):  # fmt: skip
    (demo / f"{name}.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\n")
  (demo / "__init__.py").write_text('"""A package with a file for every outcome."""\n')
  _commit(repo, "v1", tag="v1")
  return repo


def _release_two(repo: Path) -> str:
  """What the next release changes in demo."""
  demo = repo / "packages/demo"
  v2 = "a = 1\nb = 2\nc = 3\nd = 40\n"
  (demo / "plain.py").write_text("a = 10\nb = 2\nc = 3\nd = 4\n")
  (demo / "both.py").write_text(v2)  # you edit line a, they edit line d
  (demo / "clash.py").write_text("a = 1\nb = 22\nc = 3\nd = 4\n")  # same line as you
  (demo / "gone.py").write_text(v2)
  (demo / "same.py").write_text(v2)
  (demo / "dropped.py").unlink()
  (demo / "orphan.py").unlink()
  (demo / "extra.py").write_text("x = 1\n")
  return _commit(repo, "v2", tag="v2")


def _edit_demo(folder: Path) -> None:
  """Your edits to a fresh copy of demo."""
  (folder / "edited.py").write_text("a = 1\nb = 99\nc = 3\nd = 4\n")
  (folder / "both.py").write_text("a = 11\nb = 2\nc = 3\nd = 4\n")
  (folder / "clash.py").write_text("a = 1\nb = 77\nc = 3\nd = 4\n")
  (folder / "deleted.py").unlink()
  (folder / "gone.py").unlink()
  (folder / "same.py").write_text("a = 1\nb = 2\nc = 3\nd = 40\n")
  (folder / "orphan.py").write_text("a = 99\nb = 2\nc = 3\nd = 4\n")


async def _pkg_phase(phase: str) -> None:
  """One part of the package tests, on an upstream repository of its own (so the
  parts can run side by side)."""
  from micro.scaffold import Project, _sources, packages
  from micro.scaffold import _git as scaffold_git

  saved = os.environ.get("MICRO_PACKAGES_URL")
  with tempfile.TemporaryDirectory() as raw:
    root = Path(raw)
    repo = _upstream(root)
    os.environ["MICRO_PACKAGES_URL"] = repo.as_uri()
    first = _git(repo, "rev-parse", "HEAD")
    try:
      if phase == "cli":
        await _pkg_cli(root, repo, first)
      elif phase == "merging":
        await _pkg_merging(root, repo, first, Project, packages)
      elif phase == "refs":
        await _pkg_refs_and_sources(root, repo, first, Project, packages, _sources)
      else:
        await _pkg_environment(root, scaffold_git)
    finally:
      if saved is None:
        os.environ.pop("MICRO_PACKAGES_URL", None)
      else:
        os.environ["MICRO_PACKAGES_URL"] = saved


async def pkg_cli_scenarios() -> None:
  print("pkg: the command line")
  await _pkg_phase("cli")


async def pkg_merging_scenarios() -> None:
  print("pkg: merging upgrades")
  await _pkg_phase("merging")


async def pkg_refs_scenarios() -> None:
  print("pkg: refs and sources")
  await _pkg_phase("refs")


async def pkg_environment_scenarios() -> None:
  print("pkg: the environment")
  await _pkg_phase("environment")


async def _pkg_cli(root: Path, repo: Path, first: str) -> None:
  d = root / "cli"
  d.mkdir()
  code, out = await _micro(d, "init")
  lock = (d / "micro.lock").read_text() if (d / "micro.lock").exists() else ""
  check(
    "init fetches hello and records its source, ref and commit",
    code == 0
    and (d / "services/hello/__init__.py").is_file()
    and "[hello]" in lock
    and f'commit = "{first}"' in lock
    and 'ref = "main"' in lock,
    out + lock,
  )
  code, out = await _micro(d, "pkg", "list")
  code, out = await _micro(d, "pkg", "add", "builtin/chat")
  code, out = await _micro(d, "pkg", "add", "builtin/ticker")
  code, out = await _micro(d, "pkg", "add", "builtin/tpl", "tickets")
  (d / "services/tickets/__init__.py").read_text() if code == 0 else ""
  code, out = await _micro(d, "pkg", "add", "builtin/tpl")
  code, out = await _micro(d, "pkg", "add", "builtin/nope")
  code, out = await _micro(d, "pkg", "add", "builtin/chat")
  code, out = await _micro(d, "pkg", "status")
  check(
    "status: everything up to date, with the source and commit shown",
    code == 0
    and out.count("up to date") == 4
    and f"main ({first[:7]})".replace("main (", "builtin@main (") in out,
    out,
  )
  code, out = await _micro(d, "services", "add", "orders")
  code, out = await _micro(d, "services", "add", "Bad Name")
  code, out = await _micro(d, "services", "list")
  code, out = await _micro(d, "pkg", "forget", "tickets")
  code, out = await _micro(d, "pkg", "status", "tickets")


async def _pkg_merging(root: Path, repo: Path, first: str, Project, packages) -> None:
  def fresh(name: str) -> tuple[Any, Path]:
    d = root / name
    (d / "services").mkdir(parents=True)
    project = Project(d, name, d / "services", "services.*")
    packages.add("builtin/demo", project, ref="v1")
    folder = d / "services/demo"
    _edit_demo(folder)
    return project, folder

  project, folder = fresh("merge")
  _release_two(repo)
  kinds = {c.file: c.kind for c in packages.status(project)[0].changes}
  want = {
    "plain.py": "upgrade", "edited.py": "modified", "both.py": "conflict",
    "clash.py": "conflict", "deleted.py": "deleted", "gone.py": "gone",
    "same.py": "refresh", "dropped.py": "remove", "orphan.py": "orphan",
    "extra.py": "add", "__init__.py": "current",
  }  # fmt: skip
  reports = packages.upgrade(project, ref="main")
  kinds = {c.file: c.kind for c in reports[0].changes}
  check(
    "upgrade --ref main follows the branch and classifies each file",
    kinds == {**want, "both.py": "merged", "clash.py": "markers"},
    {k: (kinds.get(k), v) for k, v in want.items() if kinds.get(k) != v},
  )
  text = lambda name: (folder / name).read_text() if (folder / name).exists() else None
  check(
    "a file you both changed on different lines is merged",
    text("both.py") == "a = 11\nb = 2\nc = 3\nd = 40\n",
    text("both.py"),
  )
  clash = text("clash.py") or ""
  check(
    "a file you both changed on the same line gets conflict markers",
    "<<<<<<< yours" in clash
    and "b = 77" in clash
    and "b = 22" in clash
    and ">>>>>>>" in clash,
    clash,
  )
  packages.Lock.load(project).entries["demo"]
  {c.file: c.kind for c in packages.status(project)[0].changes}
  (folder / "clash.py").write_text("a = 1\nb = 77\nc = 3\nd = 4\n")  # you resolve it
  (folder / "gone.py").write_text(
    "a = 1\nb = 2\nc = 3\nd = 40\n"
  )  # and bring gone back
  {c.file: c.kind for c in packages.status(project)[0].changes}
  packages.diff(project, "demo")

  # --theirs and --mine, from a fresh copy.
  _git(repo, "rev-parse", "HEAD")
  project, folder = fresh("theirs")
  packages.upgrade(project, ref="main", settle="theirs")
  packages.Lock.load(project).entries["demo"]
  project, folder = fresh("mine")
  packages.upgrade(project, ref="main", settle="mine")
  {c.file: c.kind for c in packages.status(project)[0].changes}

  # A lock from before commits were recorded has no original to merge against.
  project, folder = fresh("legacy")
  lock = project.root / "micro.lock"
  lock.write_text(
    "\n".join(
      line for line in lock.read_text().splitlines() if not line.startswith("commit")
    )
  )
  reports = packages.upgrade(project, ref="main")
  kinds = {c.file: c.kind for c in reports[0].changes}


async def _pkg_refs_and_sources(
  root: Path, repo: Path, first: str, Project, packages, sources
) -> None:
  d = root / "sources"
  d.mkdir()
  code, out = await _micro(d, "init")
  # A second repository as a named source.
  team = root / "team"
  (team / "packages/billing").mkdir(parents=True)
  _git(team, "init", "-q", "-b", "main")
  (team / "packages/billing/__init__.py").write_text(
    '"""Invoices for the team."""\nv = 1\n'
  )
  _commit(team, "billing v1", tag="v1")
  code, out = await _micro(d, "pkg", "source", "add", "team", team.as_uri())
  check(
    "pkg source add saves the source and says what it found",
    code == 0
    and "billing" in out
    and "[sources.team]" in (d / "micro.toml").read_text(),
    out,
  )
  code, out = await _micro(d, "pkg", "source", "list")
  code, out = await _micro(d, "pkg", "add", "billing")
  code, out = await _micro(d, "pkg", "add", "team/billing")
  (d / "micro.lock").read_text()
  (team / "packages/billing/__init__.py").write_text(
    '"""Invoices for the team."""\nv = 2\n'
  )
  _commit(team, "billing v2")
  code, out = await _micro(d, "pkg", "status", "billing")
  code, out = await _micro(d, "pkg", "source", "remove", "team")
  code, out = await _micro(d, "pkg", "upgrade", "billing")
  check(
    "a package still upgrades after its source is removed from micro.toml (the lock remembers it)",
    code == 0 and "v = 2" in (d / "services/billing/__init__.py").read_text(),
    out,
  )
  # A folder source, and the older `[sources]` table.
  (d / "folder-pkgs/thing").mkdir(parents=True)
  (d / "folder-pkgs/thing/__init__.py").write_text('"""A folder package."""\n')
  code, out = await _micro(d, "pkg", "source", "add", "loc", "./folder-pkgs")
  code, out = await _micro(d, "pkg", "add", "loc/thing")
  (d / "micro.toml").write_text(
    (d / "micro.toml").read_text() + '\n[sources.old]\npath = "x"\n'
  )
  old = root / "oldstyle"
  old.mkdir()
  (old / "micro.toml").write_text('[sources]\nteam = "team-packages"\n')
  code, out = await _micro(d, "pkg", "source", "remove", "nope")
  # Refs: a tag pins, a branch follows.
  code, out = await _micro(d, "pkg", "add", "builtin/ticker", "--ref", "v1")
  (d / "micro.lock").read_text()
  code, out = await _micro(d, "pkg", "add", "builtin/hello", "hello2", "--ref", "nope")
  code, out = await _micro(d, "pkg", "upgrade", "--ref", "main")


async def _pkg_environment(root: Path, scaffold_git) -> None:
  # Offline: init still works, and says how to get hello later.
  d = root / "offline"
  d.mkdir()
  os.environ["MICRO_PACKAGES_URL"] = (root / "nowhere").as_uri()
  code, out = await _micro(d, "init")
  check(
    "init works without reaching the source, and says how to add hello",
    code == 0
    and (d / "micro.toml").is_file()
    and not (d / "services/hello").exists()
    and "micro pkg add builtin/hello" in out,
    out,
  )
  code, out = await _micro(d, "pkg", "add", "builtin/hello")
  check(
    "an unreachable source is a message, not a traceback",
    code == 1 and "Cannot reach" in out and "Traceback" not in out,
    out,
  )
  # No git at all.
  empty = root / "nogit"
  empty.mkdir()
  env_path = os.environ["PATH"]
  os.environ["PATH"] = str(empty)
  try:
    d2 = root / "nogit-project"
    d2.mkdir()
    code, out = await _micro_process(d2, "init")
  finally:
    os.environ["PATH"] = env_path


async def service_scenarios() -> None:
  print("service: middleware on requests, events and work")
  from micro.errors import RemoteError
  from micro.service import Call, EventSchema, RequestSchema, WorkQueue

  class Say(BaseModel):
    text: str

  ECHO = RequestSchema[Say, str](id="mw.echo", input=Say, output=str)
  SECRET = RequestSchema[Say, str](id="mw.secret.read", input=Say, output=str)
  OTHER = RequestSchema[Say, str](id="mw.other", input=Say, output=str)
  HAPPENED = EventSchema[Say](id="mw.happened", payload=Say)
  QUEUE = WorkQueue[Say]("mw.jobs", Say)

  trace: list[str] = []
  flaky = {"left": 1}
  service = Service("mw")

  @service.use
  async def outer(call: Call, next: Any) -> None:
    trace.append(f"outer>{call.kind}:{call.key}")
    await next()
    trace.append(f"outer<{call.kind}:{call.key}")

  @service.use
  async def shout(call: Call, next: Any) -> None:
    if call.kind == "request" and call.key == "mw.echo":
      call.input = Say(text=call.input.text.upper())  # rewrite what the handler gets
    await next()
    if call.kind == "request" and call.key == "mw.echo":
      call.output = f"{call.output}!"  # rewrite what the caller gets

  @service.use("mw.secret")
  async def gate(call: Call, next: Any, end: Any) -> None:
    if call.input.text != "please":
      call.output = "denied"
      return await end()
    await next()

  @service.use("mw.other")
  async def forgets(call: Call, next: Any, end: Any) -> None:
    await end()  # ends without setting an output

  @service.use("mw.happened")
  async def veto(call: Call, next: Any, end: Any) -> None:
    if call.input.text == "skip":
      return await end()
    await next()

  @service.handle(ECHO)
  async def echo(ctx: Context, request: Say) -> str:
    return request.text

  @service.handle(SECRET)
  async def secret(ctx: Context, request: Say) -> str:
    return "the secret"

  @service.handle(OTHER)
  async def other(ctx: Context, request: Say) -> str:
    return "unreachable"

  DROPS = RequestSchema[Say, str](id="mw.drops", input=Say, output=str)
  LOOKS = RequestSchema[Say, str](id="mw.looks", input=Say, output=str)

  @service.handle(DROPS)
  async def drops(ctx: Context, request: Say) -> str:
    from micro.result import Err

    Err(ValueError("a failure nobody looked at"))
    return "fine"

  @service.handle(LOOKS)
  async def looks(ctx: Context, request: Say) -> str:
    from micro.result import Err

    return Err(ValueError("looked at")).unwrap_or("fine")

  @service.listen(HAPPENED)
  async def happened(ctx: Context, event: Say) -> None:
    trace.append(f"event:{event.text}")
    if event.text == "flaky" and flaky["left"]:
      flaky["left"] -= 1
      raise RuntimeError("try again")

  @service.listen(HAPPENED)
  async def steady(ctx: Context, event: Say) -> None:
    trace.append(f"steady:{event.text}")

  @service.work(QUEUE)
  async def job(ctx: Context, item: Say) -> None:
    trace.append(f"job:{item.text}")

  async with Stack(App()) as s:
    await s.runtime.add(service)
    client = service.client
    check(
      "input and output rewritten", await client.request(ECHO, Say(text="hi")) == "HI!"
    )
    try:
      await client.request(OTHER, Say(text="x"))
    except RemoteError:
      pass
    try:
      await client.request(DROPS, Say(text="x"))
      dropped = ""
    except RemoteError as error:
      dropped = f"{error.code} {error.message}"
    check(
      "a handler that drops an error result fails, naming it and where it was made",
      "handler_failed" in dropped
      and "never looked at" in dropped
      and "a failure nobody looked at" in dropped
      and "drops" in dropped,
      dropped,
    )
    trace.clear()
    await client.emit(HAPPENED, Say(text="skip"))
    await client.emit(HAPPENED, Say(text="ok"))
    await s.fake.until(lambda: "event:ok" in trace, 8)
    await asyncio.sleep(0.3)
    trace.clear()
    await client.emit(HAPPENED, Say(text="flaky"))
    await s.fake.until(lambda: trace.count("event:flaky") >= 2, 12)
    check(
      "a failing handler still retries through middleware",
      trace.count("event:flaky") == 2,
      trace,
    )
    from micro.service._service import _Handled

    handled = await s.runtime.table(subjects.STATE_BUCKET, _Handled)
    left = await eventually(
      lambda: handled.items("handled.mw.>"), lambda items: not items
    )
    check(
      "a redelivery runs only the listener that failed, and forgets it once done",
      trace.count("steady:flaky") == 1 and not left,
      (trace, left),
    )
    trace.clear()
    await client.enqueue(QUEUE, Say(text="a"))
    await s.fake.until(lambda: "job:a" in trace, 8)

    from micro.discord.http_service import DiscordHTTPRequest

    http = DiscordHTTPClient(s.runtime)
    once = DiscordHTTPRequest(
      operation="create_message",
      data={"path": {"channel_id": "600"}, "body": {"content": "once"}},
      idempotency_key="smoke-once",
      idempotency_ttl=60,
    )
    before = len(s.fake.where("POST", r"/channels/600/messages$"))
    first = await http.request(once)
    again = await http.request(once)
    sent = len(s.fake.where("POST", r"/channels/600/messages$")) - before
    check(
      "a repeated idempotency key gets the first answer, sent to Discord once",
      sent == 1 and first.body == again.body,
      sent,
    )


class SignedRoute(Route):
  """A custom route: `sig.<anything>!` carries `n` before the bang."""

  prefix = "sig."

  def match(self, custom_id: str) -> dict[str, str] | None:
    if custom_id.startswith("sig.") and custom_id.endswith("!"):
      return {"n": custom_id[4:-1]}
    return None

  def dump(self) -> JsonValue:
    return {}

  @classmethod
  def load(cls, data: Any) -> SignedRoute:
    return cls()


async def route_scenarios() -> None:
  print("routes: declared custom ID routes (template, regex, custom, legacy)")
  from micro.runtime import _consumer as consumer_module

  consumer_module._FETCH_WAIT = 0.2  # pyright: ignore[reportPrivateUsage]
  from micro.discord.interactions._pattern import literal_head

  check("literal head of a regex", literal_head(r"ticket\.(?P<a>\w+)") == "ticket.")

  service = Service("panel")
  components = Components(service)

  def says(text: str) -> Callable[[Context, Interaction], Awaitable[None]]:
    async def handler(ctx: Context, interaction: Interaction) -> None:
      await interaction.respond(Draft(f"{text} {dict(interaction.route)}"))

    return handler

  components.match("ticket.{action}:{id:\\d+}")(says("template"))
  components.match(re.compile(r"report\.(?P<kind>spam|abuse)"))(says("regex"))
  components.match(SignedRoute())(says("custom"))
  components.match(CustomId("legacy"))(says("legacy"))

  async with Stack(App()) as s:
    await s.runtime.add(service)
    await s.fake.until(
      lambda: any(
        e.name == service.name for e in s.runtime.directory.entries("service")
      ),
      8,
    )
    f = s.fake
    cases = [
      ("ticket.close:42", "template", {"action": "close", "id": "42"}),
      ("report.spam", "regex", {"kind": "spam"}),
      ("sig.77!", "custom", {"n": "77"}),
      ("legacy:anything", "legacy", {}),
    ]
    for custom_id, word, params in cases:
      calls = await s.interact(f.component(custom_id))
      _, data = reply_of(calls)
      content = data.get("content", "")
      check(
        f"{custom_id} -> {word}",
        content.startswith(word) and str(params) in content,
        content,
      )
    calls = await s.interact(f.component("ticket.close:nope"))
    _, data = reply_of(calls)
    check(
      "a non-matching ID is unavailable, not misrouted",
      "isn't available" in data.get("content", ""),
      data,
    )

    slow: list[tuple[str, float]] = []
    for _ in range(2):
      # Idle for several fetch cycles (the stall this guards against follows a timed-out
      # fetch), with the cycle shortened so that takes seconds, not a minute.
      await asyncio.sleep(consumer_module._FETCH_WAIT * 2.4)  # pyright: ignore[reportPrivateUsage]
      for custom_id in ("ticket.close:42", "legacy:x", "ticket.close:42"):
        started = time.monotonic()
        await s.interact(f.component(custom_id))
        took = (
          time.monotonic() - started - 0.1
        )  # interact() waits 0.1 s after the reply
        if took > 0.5:
          slow.append((custom_id, round(took, 2)))


async def health_scenarios() -> None:
  print("health: the bundled introspection package")
  import importlib.util

  spec = importlib.util.spec_from_file_location(
    "health_package", ROOT / "packages/health/__init__.py"
  )
  assert spec and spec.loader
  health = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(health)

  async with Stack(App()) as s:
    await s.runtime.add(health.service)
    f = s.fake
    await f.until(lambda: "health" in s.names(), 10)
    data = await health.report(s.runtime)
    for _ in range(100):  # two reads at two moments: retry until they describe one
      if data["consumers"] == sum(item["consumers"] for item in data["streams"]):
        break
      await asyncio.sleep(0.05)
      data = await health.report(s.runtime)
    [item["stream"] for item in data["streams"]]
    calls = await s.interact(f.slash("health"), count=2)
    texts = [str(c.body) for c in calls if c.body]
    check(
      "/health answers with a table",
      any("MICRO_EVENTS" in text and "consumers in total" in text for text in texts),
      texts,
    )
    health.MAX_CONTENT = 40  # as if there were more streams than a message holds
    calls = await s.interact(f.slash("health"), count=2)
    bodies = [c.body for c in calls if c.body]
    check(
      "tables too long for a message go along as a file, and the answer still comes",
      any(
        "consumers in total" in str(body.get("content"))
        and "MICRO_EVENTS" not in str(body.get("content"))
        and [f["filename"] for f in body.get("files", []) if f["size"]]
        == ["health.txt"]
        for body in bodies
        if isinstance(body, dict)
      ),
      bodies,
    )


async def ui_scenarios() -> None:
  print("ui: every component, validated against Discord's own request models")
  from micro.discord import ui
  from micro.discord.ui import (
    EPHEMERAL,
    IS_COMPONENTS_V2,
    ActionRow,
    Button,
    ChannelSelect,
    Checkbox,
    CheckboxGroup,
    Container,
    Default,
    Embed,
    Emoji,
    File,
    FileUpload,
    GroupOption,
    Label,
    MediaGallery,
    MediaItem,
    MentionableSelect,
    Modal,
    RadioGroup,
    RoleSelect,
    Section,
    SelectOption,
    Separator,
    StringSelect,
    TextDisplay,
    TextInput,
    Thumbnail,
    UserSelect,
    message_body,
  )  # fmt: skip

  problems: list[tuple[str, str]] = []
  count = [0]

  def case(name: str, components: Any, modal: bool = False) -> None:
    count[0] += 1
    try:
      ui.validate(components, modal=modal)
    except ValueError as error:
      problems.append((name, str(error)[:200]))

  # --- message components, every field
  case(
    "button primary",
    Button(
      "Go",
      custom_id="a",
      style=ButtonStyle.PRIMARY,
      emoji=Emoji.parse("🙂"),
      disabled=True,
      id=1,
    ),
  )
  for st in (ButtonStyle.SECONDARY, ButtonStyle.SUCCESS, ButtonStyle.DANGER):
    case(f"button {st.name.lower()}", Button("x", custom_id="a", style=st))
  case(
    "button custom emoji",
    Button("x", custom_id="a", emoji=Emoji.parse("<a:wave:1234567890>")),
  )
  case("button link", Button("Docs", url="https://example.com/x", emoji=Emoji("📖")))
  case("button premium", Button(sku_id=123456789012345678))
  case(
    "action row of buttons",
    ActionRow(*[Button(str(i), custom_id=f"b{i}") for i in range(5)], id=2),
  )
  opts = [
    SelectOption("A", "a", "first", True, Emoji.parse("🅰")),
    SelectOption("b"),
    SelectOption("C", "c", emoji=Emoji.parse("<:c:123456789>")),
  ]
  case(
    "string select",
    ActionRow(StringSelect("s", opts, "pick", 1, 2, disabled=False, id=3)),
  )
  case("user select", ActionRow(UserSelect("u", "who", 1, 3, defaults=[1, 2])))
  case("role select", ActionRow(RoleSelect("r", defaults=[Default.role(5)])))
  case(
    "mentionable select",
    ActionRow(MentionableSelect("m", defaults=[Default.user(1), Default.role(2)])),
  )
  case(
    "channel select",
    ActionRow(
      ChannelSelect(
        "c",
        channel_types=[
          ChannelType.GUILD_TEXT,
          ChannelType.GUILD_VOICE,
          ChannelType.GUILD_CATEGORY,
          ChannelType.GUILD_ANNOUNCEMENT,
          ChannelType.PUBLIC_THREAD,
          ChannelType.GUILD_FORUM,
        ],
        defaults=[9],
      )
    ),
  )
  # --- v2
  case("text display", TextDisplay("**hi** there", id=10))
  case(
    "thumbnail",
    Section(
      TextDisplay("a"),
      TextDisplay("b"),
      TextDisplay("c"),
      accessory=Thumbnail("https://e.com/i.png", "alt", True),
    ),
  )
  case(
    "section + button",
    Section(TextDisplay("click"), accessory=Button("Go", custom_id="x")),
  )
  case(
    "media gallery",
    MediaGallery(
      MediaItem("https://e.com/a.png"), MediaItem("attachment://b.png", "desc", True)
    ),
  )
  case("file", File("attachment://report.pdf", spoiler=True))
  case("separator", [Separator(), Separator(divider=False, spacing="large")])
  case(
    "container",
    Container(
      TextDisplay("hello"),
      Separator(),
      Section(TextDisplay("s"), accessory=Thumbnail("https://e.com/i.png")),
      MediaGallery(MediaItem("https://e.com/a.png")),
      File("attachment://f.txt"),
      ActionRow(Button("b", custom_id="b")),
      Button("loose", custom_id="l"),
      UserSelect("loose-select"),
      accent_colour=0xFF8800,
      spoiler=True,
    ),
  )
  # --- modal
  case(
    "modal label+text",
    Label(
      "Name",
      TextInput(
        "name",
        style=TextInputStyle.PARAGRAPH,
        placeholder="p",
        value="v",
        min_length=1,
        max_length=50,
        required=False,
      ),
      "your name",
    ),
    modal=True,
  )
  case(
    "modal string select",
    Label(
      "Pick", StringSelect("p", [SelectOption("x"), SelectOption("y")], required=True)
    ),
    modal=True,
  )
  case("modal user select", Label("User", UserSelect("u", defaults=[1])), modal=True)
  case("modal role select", Label("Role", RoleSelect("r")), modal=True)
  case(
    "modal mentionable",
    Label("Mention", MentionableSelect("m", defaults=[Default.role(1)])),
    modal=True,
  )
  case(
    "modal channel select",
    Label("Chan", ChannelSelect("c", channel_types=[ChannelType.GUILD_TEXT])),
    modal=True,
  )
  case(
    "modal file upload",
    Label("Files", FileUpload("f", 1, 3, False, [".png", ".jpg"])),
    modal=True,
  )
  case(
    "modal radio",
    Label(
      "One",
      RadioGroup(
        "rg",
        [GroupOption("A", "a", "d", True), GroupOption("b"), GroupOption("c")],
        required=True,
      ),
    ),
    modal=True,
  )
  case(
    "modal checkbox group",
    Label(
      "Many",
      CheckboxGroup("cg", [GroupOption("a"), GroupOption("B", "b")], 0, 2, False),
    ),
    modal=True,
  )
  case("modal checkbox", Label("Agree", Checkbox("ck", default=True)), modal=True)
  case("modal text display", TextDisplay("Read this first"), modal=True)
  # --- whole modal
  m = Modal(
    "form",
    "Everything",
    [
      TextDisplay("intro"),
      Label("Name", TextInput("n")),
      Label("Role", RoleSelect("r")),
      Label("Opts", CheckboxGroup("c", [GroupOption("a"), GroupOption("b")])),
      Label("Go?", Checkbox("g")),
    ],
  )
  case("whole modal", m.to_dict()["components"], modal=True)
  legacy = Modal("old", "Legacy", [TextInput("t", "Label")]).to_dict()
  case("legacy bare TextInput", legacy["components"], modal=True)

  check(
    f"{count[0]} component payloads are valid, every type with its fields",
    not problems,
    problems,
  )
  body = message_body(components=[Container(TextDisplay("x"))], ephemeral=True)
  check(
    "layout components set IS_COMPONENTS_V2 (and ephemeral still works)",
    body["flags"] == (EPHEMERAL | IS_COMPONENTS_V2),
    body,
  )
  rejected = 0
  for extra in ({"content": "hi"}, {"embeds": [Embed("t")]}):
    try:
      message_body(components=[TextDisplay("x")], **extra)  # pyright: ignore[reportArgumentType]
    except ValueError:
      rejected += 1
  refused = []
  for label, make in (
    ("premium with a label", lambda: Button("x", sku_id=1)),
    ("two targets", lambda: Button("x", custom_id="a", url="https://e.com")),
    ("file without attachment://", lambda: File("https://e.com/x")),
    (
      "bare TextInput without a label",
      lambda: Modal("m", "t", [TextInput("x")]).to_dict(),
    ),
  ):
    try:
      make()
    except ValueError:
      refused.append(label)
  from dataclasses import dataclass as _dataclass

  @_dataclass(frozen=True, slots=True)
  class Danger(Button):
    """A subclass: it has everything its parent has, with no table to add it to."""

  long = Danger("x" * 81, custom_id="a")
  try:
    long.to_dict()
  except ValueError:
    pass

  class Wide(Embed):
    pass

  from micro.discord.interactions import Interaction

  def interaction_of(data: dict[str, Any], kind: int = 5) -> Interaction:
    payload = {
      "id": "1",
      "token": "t",
      "application_id": "1",
      "guild_id": "7",
      "type": kind,
      "data": data,
    }
    return Interaction(payload, None)  # type: ignore[arg-type]

  people = {
    "10": {"id": "10", "username": "ann"},
    "11": {"id": "11", "username": "bob"},
  }

  def field(kind: int, custom_id: str, **value: Any) -> dict[str, Any]:
    return {"type": 18, "component": {"type": kind, "custom_id": custom_id, **value}}

  submitted = interaction_of(
    {
      "custom_id": "form",
      "components": [
        {"type": 10},
        field(4, "name", value="Ada"),
        field(3, "color", values=["red", "blue"]),
        field(5, "who", values=["10", "11"]),
        field(6, "role", values=["20"]),
        field(8, "chan", values=["30"]),
        field(19, "files", values=["40", "41"]),
        field(21, "radio", value="b"),
        field(21, "radio_none", value=None),
        field(22, "boxes", values=["x", "z"]),
        field(23, "agree", value=True),
        {"type": 1, "components": [{"type": 4, "custom_id": "legacy", "value": "old"}]},
      ],
      "resolved": {
        "users": people,
        "members": {"10": {"roles": ["20"], "nick": "A"}},
        "roles": {"20": {"id": "20", "name": "mods"}},
        "channels": {"30": {"id": "30", "type": 0, "name": "general"}},
        "attachments": {
          "40": {"id": "40", "filename": "a.png", "size": 5},
          "41": {"id": "41", "filename": "b.txt", "size": 7},
        },
      },
    }
  )
  check(
    "a modal submission: every field type reads back, through labels and rows",
    submitted.submitted.inputs
    == {
      "name": "Ada",
      "color": ["red", "blue"],
      "who": ["10", "11"],
      "role": ["20"],
      "chan": ["30"],
      "files": ["40", "41"],
      "radio": "b",
      "radio_none": None,
      "boxes": ["x", "z"],
      "agree": True,
      "legacy": "old",
    },
    submitted.submitted.inputs,
  )
  check(
    "what a handler receives is bound to its context, so its actions work",
    submitted.user.context is submitted.context
    and all(u.context is submitted.context for u in submitted.submitted.users("who"))
    and all(
      r.guild_id == "7" and r.context is submitted.context
      for r in submitted.submitted.roles("role")
    ),
  )
  interaction_of(
    {
      "custom_id": "pick",
      "component_type": 7,
      "values": ["10", "20"],
      "resolved": {
        "users": {"10": people["10"]},
        "roles": {"20": {"id": "20", "name": "mods"}},
      },
    },
    kind=3,
  )
  from pydantic import ValidationError

  from micro.discord.objects import User

  user = {
    "id": "1", "username": "ann", "avatar": None, "discriminator": "0",
    "public_flags": 0, "flags": 0, "global_name": None, "primary_guild": None,
    "accent_color": 123,
  }  # fmt: skip
  full = User.model_validate(user).full()
  try:
    User(id="1").full()
    partial_refused = False
  except ValidationError:
    partial_refused = True
  check(
    "a view's other fields stay on it, and .full() gives Discord's typed model",
    User.model_validate(user).accent_colour == 123
    and type(full).__name__ == "UserResponse"
    and partial_refused,
  )


async def api_scenarios() -> None:
  print("api: every operation as a method, checked on the wire")
  import inspect
  from datetime import UTC, datetime
  from email import message_from_bytes
  from email.policy import default as email_policy

  import httpx2
  from pydantic import ValidationError

  from micro.discord import http_service, ui

  # A 502/503/504 is retried after a backoff (1 s, 2 s, 4 s, ...); a test of the
  # retrying needs the retries, not the seconds.
  http_service.default_backoff = lambda attempt: 0.01 * attempt

  # Structure: every operation is a method whose parameters match its request model.
  from micro.discord._api import _body_fields  # pyright: ignore[reportPrivateUsage]
  from micro.discord.api import DiscordAPI, Upload
  from micro.discord.http_operations import HTTP_OPERATIONS
  from micro.discord.http_service import DiscordAPIError, NotFound
  from micro.result import Err

  gaps: list[str] = []
  for op in HTTP_OPERATIONS.values():
    method = getattr(DiscordAPI, op.id, None)
    if method is None:
      gaps.append(f"{op.id}: missing")
      continue
    params = inspect.signature(method).parameters
    request = op.request_model.model_fields
    positional = [
      n
      for n, p in params.items()
      if n not in ("self", "body", "content", "message")
      and p.kind is p.POSITIONAL_OR_KEYWORD
    ]
    if positional != list(op.path_fields):
      gaps.append(f"{op.id}: positional {positional} != {list(op.path_fields)}")
    wanted = (
      set(_body_fields(request["query"].annotation)) if "query" in request else set()
    )
    if "body" in request and "body" not in params:  # a list body is the `body` argument
      wanted |= {
        name
        for name, info in _body_fields(request["body"].annotation).items()
        if "root" not in name and not (info.alias or "").startswith("files[")
      }
    if "body" in request and {"embeds", "components"} <= wanted:
      # A message operation takes a Draft for everything a Draft carries.
      wanted -= {"content", "embeds", "components", "allowed_mentions", "tts", "flags"}
      wanted -= {"message_reference", "attachments"}
      wanted -= {"poll", "sticker_ids", "shared_client_theme"}
      if "message" not in params:
        gaps.append(f"{op.id}: no message=")
    for name in wanted:
      if name not in params and name + "_" not in params:
        gaps.append(f"{op.id}: {name} missing")
    if op.method != "GET" and "reason" not in params:
      gaps.append(f"{op.id}: no reason=")
  check(
    f"all {len(HTTP_OPERATIONS)} operations are methods taking their path, query and body fields",
    not gaps,
    gaps[:6],
  )

  # Every ref method calls its operation with the ref's ids in the right places.
  import dataclasses

  import gen_api  # scripts/gen_api.py: the table the refs were generated from

  from micro.discord import refs as ref_module
  from micro.discord.http_operations import HTTP_OPERATIONS as OPS

  class Recorder:
    def __init__(self) -> None:
      self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
      async def record(*args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))

      return record

  wrong: list[str] = []
  total = 0
  for ref_name, spec in gen_api.REFS.items():
    ref_class = getattr(ref_module, ref_name)
    recorder = Recorder()
    ids = [f"ID{n}" for n in range(len(spec.ids))]
    ref = ref_class(recorder, *ids)
    for method_name, entry in spec.methods.items():
      op_id = entry if isinstance(entry, str) else entry[0]
      operation = OPS[op_id]  # pyright: ignore[reportArgumentType]  # type: ignore[index]
      method = getattr(ref, method_name)
      sig = inspect.signature(method)
      args = [
        f"ARG{n}"
        for n, p in enumerate(sig.parameters.values())
        if p.kind is p.POSITIONAL_OR_KEYWORD
      ]
      kwargs = {
        n: "KW"
        for n, p in sig.parameters.items()
        if p.kind is p.KEYWORD_ONLY and p.default is p.empty
      }
      recorder.calls.clear()
      await method(*args, **kwargs)
      total += 1
      called, positional, _ = recorder.calls[-1]
      expected_positional = []
      free = iter(args)
      for field_name in operation.path_fields:
        expected_positional.append(
          ids[spec.ids.index(field_name)] if field_name in spec.ids else next(free)
        )
      if (
        called != op_id
        or list(positional[: len(expected_positional)]) != expected_positional
      ):
        wrong.append(
          f"{ref_name}.{method_name}: {called}{positional} != {op_id}{tuple(expected_positional)}"
        )
    for link, (target, new_ids) in spec.links.items():
      made = getattr(ref, link)(*[f"N{n}" for n in range(len(new_ids))])
      total += 1
      if type(made).__name__ != target or [
        getattr(made, i) for i in gen_api.REFS[target].ids
      ] != [*ids, *[f"N{n}" for n in range(len(new_ids))]]:
        wrong.append(f"{ref_name}.{link}")
    if {f.name for f in dataclasses.fields(ref_class)} != {"api", *spec.ids}:
      wrong.append(f"{ref_name}: fields")
  check(
    f"all {total} ref methods call their operation with the ref's ids bound in place",
    not wrong and total > 100,
    wrong[:4],
  )

  seen: list[dict[str, Any]] = []
  answers: dict[str, tuple[int, Any]] = {}

  def discord(request: httpx2.Request) -> httpx2.Response:
    seen.append(
      {
        "method": request.method,
        "path": request.url.path.removeprefix("/api/v10"),
        "query": dict(request.url.params),
        "headers": dict(request.headers),
        "body": request.content,
      }
    )
    status, body = answers.get(f"{request.method} {seen[-1]['path']}", (204, None))
    headers = {"via": "1.1 google"} if status == 429 else {}
    return (
      httpx2.Response(status, json=body, headers=headers)
      if body is not None
      else httpx2.Response(status, headers=headers)
    )

  def json_of(call: dict[str, Any]) -> Any:
    return json.loads(call["body"])

  port = free_port()
  binary = shutil.which("nats-server") or str(ROOT / ".venv/bin/nats-server")
  with tempfile.TemporaryDirectory() as store:
    server = await asyncio.create_subprocess_exec(
      binary, "-js", "-p", str(port), "-sd", store,
      stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    try:
      await wait_listening(port)
      async with Runtime(
        f"nats://127.0.0.1:{port}", name="api", storage=StorageType.MEMORY
      ) as runtime:
        http_worker = DiscordHTTPWorker(
          TOKEN,
          transport=httpx2.MockTransport(discord),
          api_url="http://discord.test/api/v10",
        )
        hooked: list[Any] = []
        late: list[Any] = []

        async def late_hook(event: Any) -> None:
          late.append(event)
          raise RuntimeError("hooks must not break requests")

        http_worker.hook(hooked.append)
        unhook = http_worker.hook(late_hook)
        await runtime.add(http_worker)
        await runtime.directory.wait_for(lambda d: bool(d.entries(http_worker.kind)))
        api = DiscordHTTPClient(runtime).api

        message = {
          "id": "9", "channel_id": "5", "content": "hi", "components": [],
          "author": {"id": "1", "username": "bot", "avatar": None, "discriminator": "0", "public_flags": 0, "flags": 0, "global_name": None, "primary_guild": None},
          "attachments": [], "embeds": [], "mentions": [], "mention_roles": [], "pinned": False,
          "mention_everyone": False, "tts": False, "timestamp": "2024-01-01T00:00:00+00:00",
          "edited_timestamp": None, "flags": 0, "type": 0,
        }  # fmt: skip
        answers["POST /channels/5/messages"] = (200, message)
        sent = (
          await api.create_message(
            5,
            ui.Draft(
              "@everyone hello",
              embeds=[
                ui.Embed(
                  "T",
                  "D",
                  timestamp=datetime(2024, 1, 1, tzinfo=UTC),
                  footer=ui.EmbedFooter("f", "https://e.com/i.png"),
                )
              ],
              components=[
                ui.Button("Go", custom_id="go"),
                ui.StringSelect("s", [ui.SelectOption("a"), ui.SelectOption("b")]),
              ],
            ),
          )
        ).unwrap()
        call = seen[-1]
        body = json_of(call)
        check(
          "create_message: a typed message comes back",
          getattr(sent, "content", None) == "hi"
          and type(sent).__name__ == "MessageResponse",
          type(sent),
        )
        check(
          "create_message: path, JSON body, builders laid out into rows",
          call["method"] == "POST"
          and call["path"] == "/channels/5/messages"
          and body["content"] == "@everyone hello"
          and [row["type"] for row in body["components"]] == [1, 1]
          and body["embeds"][0]["footer"]["icon_url"] == "https://e.com/i.png",
          body,
        )
        (
          await api.create_message(
            5,
            ui.Draft(
              components=[ui.Container(ui.TextDisplay("hi"), accent_colour=0xFF0000)]
            ),
          )
        ).unwrap()
        body = json_of(seen[-1])
        (
          await api.create_message(
            5,
            ui.Draft(
              "with files",
              embeds=[ui.Embed("T")],
              files=[
                Upload("cat.png", b"\x89PNG-data", "image/png"),
                Upload("notes.txt", b"plain"),
              ],
            ),
            reason="because",
          )
        ).unwrap()
        call = seen[-1]
        envelope = message_from_bytes(
          b"Content-Type: "
          + call["headers"]["content-type"].encode()
          + b"\r\n\r\n"
          + call["body"],
          policy=email_policy,
        )
        parts = {
          part.get_param("name", header="content-disposition"): part
          for part in envelope.iter_parts()
        }
        payload = json.loads(parts["payload_json"].get_content())
        check(
          "create_message with files: multipart, payload_json for the rest, real file names",
          call["headers"]["content-type"].startswith("multipart/form-data")
          and payload["content"] == "with files"
          and payload["embeds"][0]["title"] == "T"
          and parts["files[0]"].get_filename() == "cat.png"
          and parts["files[0]"].get_content_type() == "image/png"
          and parts["files[0]"].get_payload(decode=True) == b"\x89PNG-data"
          and parts["files[1]"].get_filename() == "notes.txt",
          list(parts),
        )

        (await api.update_message(5, 9, Draft("edited"))).unwrap()
        call = seen[-1]
        (await api.delete_message(5, 9, reason="spam & ünïcode")).unwrap()
        call = seen[-1]
        answers["GET /channels/5/messages"] = (200, [message])
        (await api.list_messages(5, limit=3, before=7)).unwrap()
        await api.bulk_set_application_commands(
          100, [{"name": "ping", "description": "p", "type": 1}]
        )
        body = json_of(seen[-1])
        await api.update_channel(5, topic=None)
        answers["POST /guilds/7/stickers"] = (
          200,
          {
            "id": "1",
            "name": "n",
            "tags": "t",
            "type": 2,
            "format_type": 1,
            "guild_id": "7",
            "available": True,
            "description": None,
          },
        )
        await api.create_guild_sticker(
          7,
          name="wave",
          tags="wave",
          description="d",
          file=Upload("wave.png", b"png", "image/png"),
        )
        call = seen[-1]
        envelope = message_from_bytes(
          b"Content-Type: "
          + call["headers"]["content-type"].encode()
          + b"\r\n\r\n"
          + call["body"],
          policy=email_policy,
        )
        parts = {
          part.get_param("name", header="content-disposition"): part
          for part in envelope.iter_parts()
        }
        answers["PUT /guilds/7/bans/8"] = (
          403,
          {"code": 50013, "message": "Missing Permissions"},
        )
        banned = await api.ban_user_from_guild(
          7, 8, delete_message_seconds=60, reason="r"
        )
        caught = banned.error if isinstance(banned, Err) else None
        check(
          "a Discord error comes back as an Err holding the DiscordAPIError, with the status and body",
          caught is not None
          and caught.status == 403
          and isinstance(caught.body, dict)
          and caught.body["code"] == 50013,
          caught,
        )
        # Refs: an object by id, with its ids bound.
        from datetime import UTC
        from datetime import datetime as when

        (
          await api.channel(5).send(ui.Draft("via ref", embeds=[ui.Embed("E")]))
        ).unwrap()
        (await api.message(5, 9).reply(Draft("yo"))).unwrap()
        check(
          "message.reply sets message_reference to the message",
          json_of(seen[-1])["message_reference"]["message_id"] == "9"
          and seen[-1]["path"] == "/channels/5/messages",
          json_of(seen[-1]),
        )
        await api.message(5, 9).react("👍")
        await api.message(5, 9).react(ui.Emoji("wave", 123456))
        await api.member(7, 8).kick(reason="rule 1")
        await api.member(7, 8).add_role(20)
        until = when(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
        await api.member(7, 8).timeout(until, reason="cool off")
        await api.member(7, 8).timeout(None)
        answers.pop("PUT /guilds/7/bans/8", None)  # it answered 403 for the error check
        await api.guild(7).ban(8, delete_message_seconds=60, reason="r")
        answers["POST /users/@me/channels"] = (
          200,
          {"id": "55", "type": 1, "recipients": []},
        )
        (await api.user(8).send(Draft("hello there"))).unwrap()
        _opened, _sent_dm = seen[-2], seen[-1]
        (await api.webhook_token(3, "tok").execute(Draft("hook"), wait=True)).unwrap()
        await api.channel(5).edit(topic=None, name="renamed")

        # Interaction shortcuts reach the same methods.
        payload = {
          "id": "1", "token": "tk", "application_id": "100", "type": 2, "guild_id": "7",
          "channel_id": "5", "data": {"name": "x"}, "member": {"user": {"id": "8", "username": "u"}, "roles": []},
          "message": {"id": "9", "channel_id": "5"},
        }  # fmt: skip
        from micro.discord.interactions import Interaction

        interaction = Interaction(payload, DiscordHTTPClient(runtime))
        (await interaction.channel_ref.send(Draft("from interaction"))).unwrap()
        await interaction.member_ref.add_role(30)
        await interaction.message_ref.pin()
        await interaction.guild_ref.unban(8)

        before = len(seen)
        try:
          await api.create_message(5, Draft("x"), enforce_nonce="maybe")  # type: ignore[arg-type]
          refused = False
        except ValidationError:
          refused = True

        answers["GET /channels/5"] = (429, {"retry_after": 0.01, "global": False})
        try:
          await api.channel(5).get()  # retried until attempts run out
        except DiscordAPIError:
          pass
        limited = [e for e in hooked if e.rate_limited]
        check(
          "http hooks see every attempt with operation, status and duration",
          len(hooked) == len(seen)
          and len(limited) >= 2
          and [e.attempt for e in limited][:2] == [1, 2]
          and all(e.seconds >= 0 and e.operation and e.route for e in hooked)
          and hooked[0].status is not None,
          (len(hooked), len(seen)),
        )

        answers.pop("GET /channels/5")

        def force_reason(request: Any) -> Any:
          return request.model_copy(update={"reason": "rewritten"})

        undo = http_worker.rewrite(force_reason)
        await api.channel(5).get()

        def refuse(request: Any) -> None:
          if request.operation == "get_channel":
            raise ValueError("channels are off limits")

        undo_refuse = http_worker.rewrite(refuse)
        # Interaction responses carry files too.
        from micro.discord.interactions import Interaction

        def multipart(call: dict[str, Any]) -> tuple[Any, dict[Any, Any]]:
          envelope = message_from_bytes(
            b"Content-Type: "
            + call["headers"]["content-type"].encode()
            + b"\r\n\r\n"
            + call["body"],
            policy=email_policy,
          )
          found = {
            part.get_param("name", header="content-disposition"): part
            for part in envelope.iter_parts()
          }
          return json.loads(found["payload_json"].get_content()), found

        def make_interaction(**more: Any) -> Any:
          return Interaction(
            {"id": "77", "token": "tok", "application_id": "100", "type": 2,
             "data": {"name": "x"}, "user": {"id": "1"}, **more},
            api.http,
          )  # fmt: skip

        picture = Upload("cat.png", b"\x89PNG", "image/png")
        interaction = make_interaction()
        await interaction.respond(Draft("look", files=[picture], ephemeral=True))
        payload, found = multipart(seen[-1])
        check(
          "respond(files=...) uploads with the first response",
          seen[-1]["path"] == "/interactions/77/tok/callback"
          and payload["type"] == 4
          and payload["data"]["content"] == "look"
          and payload["data"]["flags"] & ui.EPHEMERAL
          and found["files[0]"].get_filename() == "cat.png"
          and found["files[0]"].get_payload(decode=True) == b"\x89PNG",
          (seen[-1]["path"], payload),
        )
        answers["POST /webhooks/100/tok"] = (200, message)
        await interaction.respond(Draft("more", files=[picture]))
        payload, found = multipart(seen[-1])
        answers["PATCH /webhooks/100/tok/messages/@original"] = (200, message)
        interaction = make_interaction()
        await interaction.defer(thinking=True, ephemeral=True)
        await interaction.respond(
          Draft(components=[ui.Container(ui.TextDisplay("done"))], ephemeral=True)
        )
        body = json_of(seen[-1])
        interaction = make_interaction()
        await interaction.defer(thinking=True)
        await interaction.respond(Draft("plain"))
        chart = Upload("chart.png", b"png", description="Sales by week")
        interaction = make_interaction()
        await interaction.respond(
          Draft(
            components=[
              ui.Container(
                ui.Section(ui.TextDisplay("Sales"), accessory=ui.Thumbnail(chart)),
                ui.MediaGallery(
                  ui.MediaItem(chart), ui.MediaItem(Upload("b.png", b"b", spoiler=True))
                ),
                ui.File(Upload.text("log.txt", "all good")),
              )
            ]
          )
        )
        payload, found = multipart(seen[-1])
        payload["data"]["components"][0]["components"]
        interaction = make_interaction()
        await interaction.respond(Draft(embeds=[ui.Embed("T", image=chart)]))
        payload, found = multipart(seen[-1])
        try:
          ui.uploads_in(files=[Upload("a.txt", b"1"), Upload("a.txt", b"2")])
        except ValueError:
          pass
        await interaction.edit_response(
          Draft("v2", files=[Upload("new.txt", b"n")], keep=["555"])
        )
        payload, found = multipart(seen[-1])
        (
          await api.create_message(
            5, ui.Draft(components=[ui.MediaGallery(ui.MediaItem(chart))])
          )
        ).unwrap()
        payload, found = multipart(seen[-1])

        interaction = make_interaction()
        await interaction.respond(
          ui.Draft(
            "from a draft",
            embeds=[ui.Embed("T", image=chart)],
            ephemeral=True,
          )
        )
        payload, found = multipart(seen[-1])
        await api.create_message(5, ui.Draft("api draft", embeds=[ui.Embed("E")]))
        await api.create_message(
          5, ui.Draft(components=[ui.MediaGallery(ui.MediaItem(chart))])
        )
        payload, found = multipart(seen[-1])
        (await api.channel(5).send(ui.Draft("via ref", reply_to=9))).unwrap()
        interaction = make_interaction()
        await interaction.defer(thinking=True)
        await interaction.respond(ui.Draft("done"))
        await interaction.edit_response(ui.Draft(embeds=()))

        # A gateway error is retried only where sending twice cannot act twice.
        answers["GET /guilds/777"] = (504, {"message": "upstream"})
        before = len(seen)
        late_gateway = await api.guild(777).get()
        gave_up = isinstance(late_gateway, Err) and late_gateway.error.status == 504
        check(
          "a 504 on a GET is retried (it is idempotent)",
          gave_up and len(seen) - before == 4,
          len(seen) - before,
        )
        answers["POST /channels/777/messages"] = (504, {"message": "upstream"})
        before = len(seen)
        refused = await api.create_message(777, Draft("once"))
        gave_up = isinstance(refused, Err) and refused.error.status == 504
        check(
          "a 504 on a POST is not: it may have been carried out",
          gave_up and len(seen) - before == 1,
          len(seen) - before,
        )
        check(
          "Discord's refusal comes back as an Err; unwrap() raises the same error",
          isinstance(refused, Err)
          and isinstance(refused.error, DiscordAPIError)
          and refused.ok() is None
          and refused.unwrap_or("fallback") == "fallback",
        )
        try:
          refused.unwrap()
        except DiscordAPIError:
          pass  # pyright: ignore[reportAttributeAccessIssue]
        answers["GET /channels/5/messages/404"] = (
          404,
          {"code": 10008, "message": "Unknown Message"},
        )
        match await api.get_message(5, 404):
          case Err(NotFound()):
            pass
          case _:
            pass
        (await api.get_message(5, 404)).ignore(NotFound)
        answers["GET /channels/5/messages/9"] = (200, message)
        found = await api.get_message(5, 9)

        from micro.discord.interactions._context import REPLY_KEY

        inline: list[Any] = []

        async def on_inline(msg: Any) -> None:
          inline.append(json.loads(msg.data))

        held = await runtime.nats.subscribe("test.inline", cb=on_inline)
        interaction = make_interaction(**{REPLY_KEY: "test.inline"})
        await interaction.respond(Draft("over http", files=[picture], ephemeral=True))
        await runtime.nats.flush()
        payload, found = multipart(seen[-1])
        check(
          "an interaction received over HTTP acknowledges inline, then sends the files",
          inline == [{"type": 5, "data": {"flags": ui.EPHEMERAL}}]
          and seen[-1]["method"] == "PATCH"
          and payload["content"] == "over http"
          and "flags" not in payload
          and "files[0]" in found
          and interaction.state.name == "MESSAGE",
          (inline, payload, interaction.state),
        )
        await held.unsubscribe()

        # A burst on one route waits for Discord's first answer instead of all going
        # at once (and all but a few coming back as 429s).
        from micro.discord.http_service import DiscordHTTPResponse, RateLimits

        limits = RateLimits()
        out = 0
        peak = 0
        sent_at_once: list[int] = []

        async def one(index: int) -> None:
          nonlocal out, peak
          await limits.acquire("r:1")
          out += 1
          peak = max(peak, out)
          sent_at_once.append(out)
          await asyncio.sleep(0.01)
          out -= 1
          left = max(4 - index, 0)
          await limits.observe(
            "r:1",
            DiscordHTTPResponse(
              status=200,
              headers=(
                ("x-ratelimit-limit", "5"),
                ("x-ratelimit-remaining", str(left)),
                ("x-ratelimit-reset-after", "0.2"),
                ("x-ratelimit-bucket", "b"),
              ),
              body=b"",
            ),
          )

        started = time.monotonic()
        await asyncio.gather(*(one(i) for i in range(8)))
        took = time.monotonic() - started
        check(
          "a burst sends one request, learns the limit, then stays within it",
          sent_at_once[0] == 1 and peak <= 4 and took >= 0.2,
          (sent_at_once, peak, round(took, 2)),
        )
        quiet = RateLimits()

        async def unlimited() -> None:
          await quiet.acquire("q")
          await asyncio.sleep(0.01)
          await quiet.observe(
            "q", DiscordHTTPResponse(status=204, headers=(), body=b"")
          )

        await unlimited()
        started = time.monotonic()
        await asyncio.gather(*(unlimited() for _ in range(20)))
        stuck = RateLimits()
        await stuck.acquire("s")
        await stuck.abandon("s")
        await asyncio.wait_for(stuck.acquire("s"), 1)

        before = len(seen)
        try:
          await api.channel(5).get()
          refused = False
        except Exception as error:
          refused = "off limits" in str(error)
        undo()
        undo_refuse()
        unhook()
        len(late)
        await api.channel(5).get()
    finally:
      server.terminate()
      await server.wait()


async def scheduler_scenarios() -> None:
  print("scheduler: timers fire once, at their time, and survive a missing scheduler")
  from datetime import UTC, timedelta
  from datetime import datetime as when

  from pydantic import BaseModel

  from micro.queue import WorkQueue
  from micro.scheduler import Scheduler, Timers
  from micro.service import EventSchema

  class Note(BaseModel):
    text: str

  REMIND = EventSchema[Note](id="smoke.remind", payload=Note)
  CHORE = WorkQueue[Note]("smoke.chore", Note)
  arrivals: list[tuple[str, str, float]] = []
  started = time.monotonic()
  service = Service("sched-demo")

  @service.listen(REMIND)
  async def on_remind(ctx: Context, note: Note) -> None:
    arrivals.append(("event", note.text, time.monotonic() - started))

  @service.work(CHORE)
  async def on_chore(ctx: Context, note: Note) -> None:
    arrivals.append(("job", note.text, time.monotonic() - started))

  def got(kind: str, text: str) -> list[float]:
    return [at for k, t, at in arrivals if k == kind and t == text]

  async def waited(kind: str, text: str, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
      if got(kind, text):
        return True
      await asyncio.sleep(0.05)
    return False

  async with Stack(App()) as s:
    runtime = s.runtime
    await runtime.add(service)
    timers = Timers(runtime)
    scheduler = Scheduler()
    await runtime.add(scheduler)

    ticks = {"first": 0, "second": 0}

    def replica(name: str) -> Service:
      each = Service("every-demo")

      @each.every(0.05)
      async def tick(ctx: Context) -> None:
        ticks[name] += 1

      tick.__qualname__ = "tick"  # the same task on every replica
      return each

    steps: list[str] = []
    lifecycle = Service("lifecycle-demo")

    @lifecycle.startup
    async def opened(ctx: Context) -> None:
      steps.append("startup")

    @lifecycle.shutdown
    async def closed(ctx: Context) -> None:
      steps.append("shutdown")

    await runtime.add(lifecycle)
    started_first = list(steps)
    await lifecycle.drain()
    await lifecycle.close()
    check(
      "startup runs when the service starts and shutdown when it closes, no subclass needed",
      started_first == ["startup"] and steps == ["startup", "shutdown"],
      (started_first, steps),
    )

    first, second = replica("first"), replica("second")
    await runtime.add(first)
    await eventually(lambda: asyncio.sleep(0, ticks["first"]), lambda n: n >= 2)
    await runtime.add(second)
    await asyncio.sleep(0.4)
    waiting = ticks["second"] == 0
    await first.drain()
    await first.close()
    took_over = await eventually(
      lambda: asyncio.sleep(0, ticks["second"]), lambda n: n >= 2
    )
    check(
      "every runs on one replica at a time, and another takes over when it goes away",
      waiting and took_over is not None and took_over >= 2,
      ticks,
    )

    now = time.monotonic() - started
    await timers.event("t.event", REMIND, Note(text="soon"), after=0.4)
    await timers.job("t.job", CHORE, Note(text="chore"), after=0.5)
    check(
      "an event timer fires at its time",
      await waited("event", "soon", 6) and 0.3 <= got("event", "soon")[0] - now <= 3.0,
      got("event", "soon"),
    )

    await timers.event("t.replace", REMIND, Note(text="first"), after=0.3)
    await timers.event("t.replace", REMIND, Note(text="second"), after=0.8)
    await waited("event", "second", 6)  # the first would be due well before this
    check(
      "scheduling a key again replaces it: only the new one fires",
      got("event", "first") == [] and len(got("event", "second")) == 1,
      arrivals,
    )

    await timers.event("t.cancel", REMIND, Note(text="never"), after=0.4)
    await timers.event("t.canary", REMIND, Note(text="canary"), after=0.9)
    await waited("event", "canary", 6)  # it comes due after the cancelled one would

    await timers.event(
      "t.past", REMIND, Note(text="late"), at=when.now(UTC) - timedelta(minutes=5)
    )

    # No scheduler running: timers wait, then are delivered when one starts.
    await scheduler.close()
    await timers.event("t.catchup", REMIND, Note(text="caught"), after=0.3)
    await asyncio.sleep(1.0)
    await timers.pending("t.")
    replacement = Scheduler("scheduler")
    await runtime.add(replacement)
    check(
      "a new scheduler delivers what came due meanwhile",
      await waited("event", "caught", 6),
      arrivals,
    )

    # Two schedulers share the work: every timer is delivered exactly once.
    second = Scheduler("scheduler")
    await runtime.add(second)
    for n in range(8):
      await timers.event(f"t.many.{n}", REMIND, Note(text=f"m{n}"), after=0.3)
    for n in range(8):
      await waited("event", f"m{n}", 6)
    await asyncio.sleep(0.6)  # a duplicate would arrive about now
    [len(got("event", f"m{n}")) for n in range(8)]

    # Listing and lookup.
    soon = when.now(UTC) + timedelta(hours=1)
    later = when.now(UTC) + timedelta(hours=2)
    await timers.job("list.b", CHORE, Note(text="b"), at=later)
    await timers.event("list.a", REMIND, Note(text="a"), at=soon)
    await timers.event("list.x.1", REMIND, Note(text="x1"), at=later)
    await timers.event("other", REMIND, Note(text="o"), at=soon)
    listed = [t.key for t in await timers.pending("list.")]
    narrowed = [t.key for t in await timers.pending("list.x.")]
    partial = [t.key for t in await timers.pending("list.x")]
    fetched = await timers.get("list.b")
    stored_at = await runtime.jetstream.get_last_msg(
      "MICRO_SCHEDULE", "micro.schedule.list.x.1"
    )
    try:
      await timers.event("bad..key", REMIND, Note(text="?"), at=soon)
      empty_refused = False
    except ValueError:
      empty_refused = True
    check(
      "timers are listed by prefix, soonest first, each kept under one token per key part",
      listed == ["list.a", "list.b", "list.x.1"]
      and narrowed == ["list.x.1"]
      and partial == ["list.x.1"]
      and fetched is not None
      and fetched.key == "list.b"
      and stored_at is not None
      and empty_refused,
      (listed, narrowed, partial, fetched),
    )

    # A timer an older version kept under one token is found, then moved by a Scheduler.
    from micro.scheduler import _move_legacy_timers

    await runtime.jetstream.publish(
      subjects.legacy_schedule("old.style"),
      json.dumps(
        {
          "key": "old.style",
          "kind": "event",
          "target": REMIND.id,
          "payload": {"text": "o"},
        }
      ).encode(),
      stream="MICRO_SCHEDULE",
      headers={
        "Nats-Schedule": f"@at {later.strftime('%Y-%m-%dT%H:%M:%S.%fZ')}",
        "Nats-Schedule-Target": subjects.due("old.style"),
      },
    )
    found_before = await timers.get("old.style")
    moved = await _move_legacy_timers(runtime)
    listed_after = [t.key for t in await timers.pending("old.")]
    check(
      "a timer stored the old way is found by key and moved to its per-part subject",
      found_before is not None
      and moved == 1
      and listed_after == ["old.style"]
      and await timers.cancel("old.style")
      and await timers.get("old.style") is None,
      (found_before, moved, listed_after),
    )
    for key in ("list.a", "list.b", "list.x.1", "other"):
      await timers.cancel(key)


async def store_scenarios() -> None:
  print("store: the behavior docs/store.rst promises")
  from micro.result import Err, Ok
  from micro.store import (
    BadQuery,
    Conflict,
    GraphEngine,
    GraphModule,
    GraphQLBody,
    Steps,
    Store,
    StoreClient,
    StoreError,
  )
  from micro.store.sqlite import SQLiteGraph

  commands = """
    type Guild @entity(key: ["id"]) {
      id: ID!
      name: String!
      prefix: String
      commands: [Command!]!
    }
    type Command @entity(key: ["guildId", "name"]) {
      guildId: ID!
      name: String!
      body: String!
      uses: Int!
      tags: [String!]!
      enabled: Boolean!
    }
    type Query {
      guild(id: ID!): Guild @from(key: {id: id})
      command(guildId: ID!, name: String!): Command @from(key: {guildId: guildId, name: name})
      allCommands(first: Int!, offset: Int!): [Command!]! @scan
    }
    type Mutation {
      addGuild(id: ID!, name: String!, prefix: String): Guild!
        @insert(key: {id: id}, set: {id: id, name: name, prefix: prefix})
      addCommand(guildId: ID!, name: String!, body: String!, tags: [String!] = []): Command!
        @insert(key: {guildId: guildId, name: name},
                set: {guildId: guildId, name: name, body: body, uses: "0", tags: tags, enabled: "TRUE"})
      attach(guildId: ID!, name: String!): Boolean
        @connect(fromType: "Guild", fromKey: {id: guildId}, toType: "Command",
                 toKey: {guildId: guildId, name: name}, field: "commands")
      detach(guildId: ID!, name: String!): Boolean
        @disconnect(fromType: "Guild", fromKey: {id: guildId}, toType: "Command",
                    toKey: {guildId: guildId, name: name}, field: "commands")
      editBody(guildId: ID!, name: String!, body: String): Command
        @update(key: {guildId: guildId, name: name}, set: {body: body})
      setEnabled(guildId: ID!, name: String!, enabled: Boolean!): Command
        @update(key: {guildId: guildId, name: name}, set: {enabled: enabled})
      bump(guildId: ID!, name: String!): Command
        @update(key: {guildId: guildId, name: name}, where: "current.enabled = TRUE",
                set: {uses: "current.uses + 1"})
      removeCommand(guildId: ID!, name: String!): Boolean
        @delete(type: "Command", key: {guildId: guildId, name: name})
    }
  """

  async def ask(
    engine: GraphEngine, query: str, variables: dict[str, Any] | None = None
  ) -> dict[str, Any]:
    return await engine.execute(GraphQLBody(query=query, variables=variables))  # type: ignore[arg-type]

  with tempfile.TemporaryDirectory() as raw:
    executor = SQLiteGraph(os.path.join(raw, "store.db"))
    await executor.start()
    engine = GraphEngine(executor)
    await engine.apply_modules([GraphModule(id="cmds", schema=commands)])
    check(
      "a module with every directive composes",
      engine.composition_error is None and engine.available,
    )

    counts = SQLiteGraph(os.path.join(raw, "upsert.db"))
    await counts.start()
    upsert_engine = GraphEngine(counts)
    await upsert_engine.apply_modules(
      [
        GraphModule(
          id="warnings",
          schema="""
            type Warning @entity(key: ["guildId", "userId"]) {
              guildId: ID!  userId: ID!  count: Int!  note: String
            }
            type Mutation {
              warn(guildId: ID!, userId: ID!, note: String): Warning!
                @upsert(key: {guildId: guildId, userId: userId}, insert: {count: "0"},
                        set: {count: "current.count + 1", note: note})
              ensure(guildId: ID!, userId: ID!): Warning!
                @upsert(key: {guildId: guildId, userId: userId}, insert: {count: "0"})
            }
            type Query {
              warning(guildId: ID!, userId: ID!): Warning
                @from(key: {guildId: guildId, userId: userId})
            }
          """,
        )
      ]
    )
    first = await ask(
      upsert_engine,
      'mutation { warn(guildId: "g", userId: "u", note: "spam") { count note } }',
    )
    second = await ask(
      upsert_engine, 'mutation { warn(guildId: "g", userId: "u") { count note } }'
    )
    kept = await ask(
      upsert_engine, 'mutation { ensure(guildId: "g", userId: "u") { count } }'
    )
    made = await ask(
      upsert_engine, 'mutation { ensure(guildId: "g", userId: "v") { count userId } }'
    )
    check(
      "@upsert creates with key + insert then applies set; existing ones are only updated"
      " (and a field may be named after a GQL keyword: count)",
      first == {"data": {"warn": {"count": 1, "note": "spam"}}}
      and second == {"data": {"warn": {"count": 2, "note": "spam"}}}
      and kept == {"data": {"ensure": {"count": 2}}}
      and made == {"data": {"ensure": {"count": 0, "userId": "v"}}},
      (first, second, kept, made),
    )
    twice = await ask(
      upsert_engine,
      'mutation { a: warn(guildId: "g", userId: "t") { count } '
      'b: warn(guildId: "g", userId: "t") { count } }',
    )
    nothing = await ask(
      upsert_engine,
      'mutation { a: ensure(guildId: "g", userId: "s") { count } '
      'b: warn(guildId: "g", userId: "s") { count } }',
    )
    check(
      "the fields of one request run in order, each reporting its own result",
      twice == {"data": {"a": {"count": 1}, "b": {"count": 2}}}
      and nothing == {"data": {"a": {"count": 0}, "b": {"count": 1}}},
      (twice, nothing),
    )

    guarded = SQLiteGraph(os.path.join(raw, "invariants.db"))
    await guarded.start()
    rules = GraphEngine(guarded)
    await rules.apply_modules(
      [
        GraphModule(
          id="rules",
          schema="""
            type Installation @entity(key: ["id"]) { id: ID!  scope: ID!  name: String!  slots: Int }
            type Guild @entity(key: ["id"]) { id: ID!  tags: [Tag!]! }
            type Tag @entity(key: ["id"]) { id: ID! }
            type Query { installation(id: ID!): Installation @from(key: {id: id}) }
            type Mutation {
              nameFree(scope: ID!, name: String!, id: ID!): Boolean
                @check(none: "MATCH (m:Installation) WHERE m.scope = $scope AND m.name = $name AND m.id <> $id",
                       message: "That name is taken in this scope.")
              slotsValid(slots: Int): Boolean
                @check(none: "FILTER $slots < 0", code: "INVALID", message: "no negative slots")
              roomForTag(guild: ID!): Boolean
                @check(none: "MATCH (g:Guild)-[:tags]->(t:Tag) WHERE g.id = $guild RETURN count(t) AS n NEXT FILTER n >= 2",
                       message: "at most 2 tags")
              add(id: ID!, scope: ID!, name: String!, slots: Int): Installation!
                @insert(key: {id: id}, set: {id: id, scope: scope, name: name, slots: slots})
              rename(id: ID!, name: String!): Installation @update(key: {id: id}, set: {name: name})
              addGuild(id: ID!): Guild! @insert(key: {id: id}, set: {id: id})
              addTag(id: ID!): Tag! @insert(key: {id: id}, set: {id: id})
              tag(guild: ID!, tag: ID!): Boolean
                @connect(fromType: "Guild", fromKey: {id: guild}, toType: "Tag",
                         toKey: {id: tag}, field: "tags")
            }
          """,
        )
      ]
    )
    outcomes = [
      await ask(rules, query)
      for query in (
        (
          'mutation { nameFree(scope: "g", name: "a", id: "1") '
          'add(id: "1", scope: "g", name: "a") { name } }'
        ),
        (
          'mutation { nameFree(scope: "g", name: "a", id: "2") '
          'add(id: "2", scope: "g", name: "a") { name } }'
        ),
        (
          'mutation { nameFree(scope: "h", name: "a", id: "3") '
          'add(id: "3", scope: "h", name: "a") { name } }'
        ),
        (
          'mutation { nameFree(scope: "g", name: "b", id: "4") '
          'add(id: "4", scope: "g", name: "b") { name } }'
        ),
        'mutation { nameFree(scope: "g", name: "a", id: "4") rename(id: "4", name: "a") { name } }',
        '{ installation(id: "4") { name } }',
        'mutation { slotsValid(slots: -1) add(id: "5", scope: "z", name: "q", slots: -1) { name } }',
        '{ installation(id: "5") { name } }',
        (
          'mutation { addGuild(id: "g") { id } a: addTag(id: "a") { id } '
          'b: addTag(id: "b") { id } c: addTag(id: "c") { id } }'
        ),
        (
          'mutation { r1: roomForTag(guild: "g") x: tag(guild: "g", tag: "a") '
          'r2: roomForTag(guild: "g") y: tag(guild: "g", tag: "b") }'
        ),
        'mutation { roomForTag(guild: "g") z: tag(guild: "g", tag: "c") }',
      )
    ]
    codes = [
      (item.get("errors") or [{}])[0].get("extensions", {}).get("code")
      for item in outcomes
    ]
    check(
      "@check passes (true) or fails its request with its code, keeping none of it",
      codes
      == [
        None,
        "CONFLICT",
        None,
        None,
        "CONFLICT",
        None,
        "INVALID",
        None,
        None,
        None,
        "CONFLICT",
      ]
      and outcomes[0]["data"]["nameFree"] is True
      and outcomes[5] == {"data": {"installation": {"name": "b"}}}
      and outcomes[7] == {"data": {"installation": None}},
      outcomes,
    )

    owned = SQLiteGraph(os.path.join(raw, "cascade.db"))
    await owned.start()
    owners = GraphEngine(owned)
    await owners.apply_modules(
      [
        GraphModule(
          id="owners",
          schema="""
            type User @entity(key: ["id"]) {
              id: ID!  bots: [Bot!]! @cascade  favorites: [Installation!]!
            }
            type Bot @entity(key: ["id"]) { id: ID!  installations: [Installation!]! @cascade }
            type Installation @entity(key: ["id"]) { id: ID!  storage: [Storage!]! @cascade }
            type Storage @entity(key: ["id"]) { id: ID! }
            type Query {
              user(id: ID!): User @from(key: {id: id})
              bot(id: ID!): Bot @from(key: {id: id})
              installation(id: ID!): Installation @from(key: {id: id})
              storage(id: ID!): Storage @from(key: {id: id})
            }
            type Mutation {
              addUser(id: ID!): User! @insert(key: {id: id}, set: {id: id})
              addBot(id: ID!): Bot! @insert(key: {id: id}, set: {id: id})
              addInstallation(id: ID!): Installation! @insert(key: {id: id}, set: {id: id})
              addStorage(id: ID!): Storage! @insert(key: {id: id}, set: {id: id})
              own(user: ID!, bot: ID!): Boolean
                @connect(fromType: "User", fromKey: {id: user}, toType: "Bot", toKey: {id: bot}, field: "bots")
              install(bot: ID!, installation: ID!): Boolean
                @connect(fromType: "Bot", fromKey: {id: bot}, toType: "Installation",
                         toKey: {id: installation}, field: "installations")
              keep(installation: ID!, storage: ID!): Boolean
                @connect(fromType: "Installation", fromKey: {id: installation}, toType: "Storage",
                         toKey: {id: storage}, field: "storage")
              favorite(user: ID!, installation: ID!): Boolean
                @connect(fromType: "User", fromKey: {id: user}, toType: "Installation",
                         toKey: {id: installation}, field: "favorites")
              deleteBot(id: ID!): Boolean @delete(type: "Bot", key: {id: id})
              deleteUser(id: ID!): Boolean @delete(type: "User", key: {id: id})
            }
          """,
        )
      ]
    )
    setup = " ".join(
      [
        *(f'{n}: addUser(id: "{n}") {{ id }}' for n in ("u1", "u2")),
        *(f'{n}: addBot(id: "{n}") {{ id }}' for n in ("b1", "b2")),
        *(f'{n}: addInstallation(id: "{n}") {{ id }}' for n in ("i1", "i2", "i3")),
        *(f'{n}: addStorage(id: "{n}") {{ id }}' for n in ("s1", "s2")),
        'o1: own(user: "u1", bot: "b1") o2: own(user: "u1", bot: "b2")',
        'n1: install(bot: "b1", installation: "i1") n2: install(bot: "b1", installation: "i2")',
        'n3: install(bot: "b2", installation: "i3")',
        'k1: keep(installation: "i1", storage: "s1") k2: keep(installation: "i3", storage: "s2")',
        'f1: favorite(user: "u2", installation: "i1")',
      ]
    )
    await ask(owners, f"mutation {{ {setup} }}")

    async def alive() -> list[str]:
      found = await ask(
        owners,
        "{ "
        + " ".join(
          f'{n}: {kind}(id: "{n}") {{ id }}'
          for kind, names in (
            ("user", ("u1", "u2")),
            ("bot", ("b1", "b2")),
            ("installation", ("i1", "i2", "i3")),
            ("storage", ("s1", "s2")),
          )
          for n in names
        )
        + " }",
      )
      return sorted(name for name, value in found["data"].items() if value)

    await ask(owners, 'mutation { deleteBot(id: "b1") }')
    after_bot = await alive()
    favorites = await ask(owners, '{ user(id: "u2") { favorites { id } } }')
    await ask(owners, 'mutation { deleteUser(id: "u1") }')
    after_user = await alive()
    try:
      await GraphEngine(owned).apply_modules(
        [
          GraphModule(
            id="loop",
            schema="""
              type A @entity(key: ["id"]) { id: ID!  bs: [B!]! @cascade }
              type B @entity(key: ["id"]) { id: ID!  as: [A!]! @cascade }
              type Query { a(id: ID!): A @from(key: {id: id}) }
            """,
          )
        ]
      )
      loop = ""
    except Exception as error:
      loop = str(error)
    check(
      "@cascade deletes what a row owns, level by level; shared rows only lose the edge;"
      " a loop is refused",
      after_bot == ["b2", "i3", "s2", "u1", "u2"]
      and favorites == {"data": {"user": {"favorites": []}}}
      and after_user == ["u2"]
      and "loops" in loop,
      (after_bot, favorites, after_user, loop),
    )

    maps = SQLiteGraph(os.path.join(raw, "maps.db"))
    await maps.start()
    map_engine = GraphEngine(maps)
    await map_engine.apply_modules(
      [
        GraphModule(
          id="maps",
          schema="""
            scalar Map
            type User @entity(key: ["id"]) {
              id: ID!
              settings: Map
              labels: Map @map(key: String, value: String)
            }
            type Query { user(id: ID!): User @from(key: {id: id}) }
            type Mutation {
              addUser(id: ID!, settings: Map): User!
                @insert(key: {id: id}, set: {id: id, settings: settings})
              put(id: ID!, patch: Map!): User
                @update(key: {id: id}, set: {settings: "current.settings + $patch"})
              label(id: ID!, patch: Map!): User
                @update(key: {id: id}, set: {labels: "current.labels + $patch"})
              drop(id: ID!, keys: [String!]!): User
                @update(key: {id: id}, set: {settings: "current.settings - $keys"})
            }
          """,
        )
      ]
    )
    nested = {"theme": "dark", "n": 3, "nested": {"a": [1, 2]}}
    await ask(
      map_engine,
      'mutation($s: Map) { addUser(id: "1", settings: $s) { id } }',
      {"s": nested},
    )
    got = await ask(map_engine, '{ user(id: "1") { settings } }')
    check(
      "a Map field holds any nested dict and returns it as it was",
      got["data"]["user"]["settings"] == nested,
      got,
    )
    await ask(
      map_engine,
      'mutation($p: Map!) { put(id: "1", patch: $p) { id } }',
      {"p": {"theme": "light", "x": 1}},
    )
    await ask(
      map_engine, 'mutation { drop(id: "1", keys: ["n", "nested", "nope"]) { id } }'
    )
    after = await ask(map_engine, '{ user(id: "1") { settings } }')
    check(
      "map + {k: v} sets one key and map - [k] removes keys, leaving the rest",
      after["data"]["user"]["settings"] == {"theme": "light", "x": 1},
      after,
    )
    from micro.store import GraphStatement

    async with maps.transaction(writes=True) as transaction:
      for text in (
        "INSERT (a:A {_micro_id: 'a'})",
        "INSERT (b:B {_micro_id: 'b'})",
        (
          "MATCH (a:A), (b:B) WHERE a._micro_id = 'a' AND b._micro_id = 'b' "
          "INSERT (a)-[:r {slot: 7, note: 'x'}]->(b)"
        ),
        "MATCH (a:A)-[e:r]->(b:B) SET e.slot = 8",
        "MATCH (a:A)-[e:r]->(b:B) SET e.note = NULL",
      ):
        await transaction.run(GraphStatement(text))
    stored = (
      sqlite3.connect(os.path.join(raw, "maps.db"))
      .execute("SELECT props FROM edges WHERE label = 'r'")
      .fetchall()
    )
    check(
      "an edge's properties are written on insert, changed by SET, and removed by NULL",
      stored == [('{"slot":8}',)],
      stored,
    )
    good = await ask(
      map_engine,
      'mutation($p: Map!) { label(id: "1", patch: $p) { labels } }',
      {"p": {"theme": "dark"}},
    )
    bad = await ask(
      map_engine,
      'mutation($p: Map!) { label(id: "1", patch: $p) { labels } }',
      {"p": {"theme": 5}},
    )
    check(
      "a typed map (@map(key: String, value: String)) accepts its types and refuses others",
      good["data"]["label"]["labels"] == {"theme": "dark"}
      and bad["data"] is None
      and "is not a String" in bad["errors"][0]["message"],
      (good, bad),
    )
    keyed = GraphEngine(maps)
    await keyed.apply_modules(
      [
        GraphModule(
          id="keyed",
          schema="""
            type Guild @entity(key: ["id"]) { id: ID!  roleAt: [RoleAt!]! }
            type RoleAt @edge(target: "role") { position: Int!  role: Role! }
            type Role @entity(key: ["id"]) { id: ID!  name: String! }
            type Query { guild(id: ID!): Guild @from(key: {id: id}) }
            type Mutation {
              addGuild(id: ID!): Guild! @insert(key: {id: id}, set: {id: id})
              addRole(id: ID!, name: String!): Role!
                @insert(key: {id: id}, set: {id: id, name: name})
              place(guild: ID!, position: Int!, role: ID!): Boolean
                @connect(fromType: "Guild", fromKey: {id: guild}, toType: "Role",
                         toKey: {id: role}, field: "roleAt", edge: {position: position})
              vacate(guild: ID!, position: Int!, role: ID!): Boolean
                @disconnect(fromType: "Guild", fromKey: {id: guild}, toType: "Role",
                            toKey: {id: role}, field: "roleAt", edge: {position: position})
            }
          """,
        )
      ]
    )
    await ask(keyed, 'mutation { addGuild(id: "g") { id } }')
    for role in ("r1", "r2"):
      await ask(keyed, f'mutation {{ addRole(id: "{role}", name: "{role}") {{ id }} }}')
    for position, role in ((1, "r1"), (2, "r2"), (3, "r1")):
      await ask(
        keyed,
        f'mutation {{ place(guild: "g", position: {position}, role: "{role}") }}',
      )
    listed = await ask(
      keyed, '{ guild(id: "g") { roleAt { position role { name } } } }'
    )
    check(
      "a keyed list reads back each key with its entity, one entity under two keys",
      listed["data"]["guild"]["roleAt"]
      == [
        {"position": 1, "role": {"name": "r1"}},
        {"position": 2, "role": {"name": "r2"}},
        {"position": 3, "role": {"name": "r1"}},
      ],
      listed,
    )
    await ask(keyed, 'mutation { vacate(guild: "g", position: 3, role: "r1") }')
    entries = sorted(
      sqlite3.connect(os.path.join(raw, "maps.db")).execute(
        "SELECT props FROM edges WHERE label LIKE 'roleAt%'"
      )
    )
    check(
      "@connect and @disconnect take edge properties: one role under two keys, one removed",
      entries == [('{"position":1}',), ('{"position":2}',)],
      entries,
    )
    await maps.close()

    await ask(engine, 'mutation { addGuild(id: "1", name: "Home") { id name prefix } }')
    dup = await ask(engine, 'mutation { addGuild(id: "1", name: "Again") { id } }')
    check(
      "inserting an existing key is a CONFLICT error",
      dup["data"] is None and dup["errors"][0]["extensions"]["code"] == "CONFLICT",
      dup,
    )
    await ask(
      engine,
      'mutation { addCommand(guildId: "1", name: "hello", body: "hi") { uses tags enabled } }',
    )
    await ask(
      engine,
      'mutation { addCommand(guildId: "1", name: "bye", body: "bye", tags: ["x"]) { name } }',
    )
    await ask(
      engine,
      'mutation { a: attach(guildId: "1", name: "hello") b: attach(guildId: "1", name: "bye") }',
    )
    await ask(engine, '{ guild(id: "1") { commands { name } } }')

    await ask(engine, 'mutation { bump(guildId: "1", name: "hello") { uses } }')
    again = await ask(engine, 'mutation { bump(guildId: "1", name: "hello") { uses } }')
    await ask(
      engine,
      'mutation { setEnabled(guildId: "1", name: "hello", enabled: false) { enabled } }',
    )
    await ask(engine, 'mutation { bump(guildId: "1", name: "hello") { uses } }')

    await ask(
      engine, 'mutation { editBody(guildId: "1", name: "hello", body: "hey") { body } }'
    )
    await ask(
      engine, 'mutation { editBody(guildId: "1", name: "hello") { body uses } }'
    )
    await ask(
      engine, 'mutation { editBody(guildId: "1", name: "hello", body: null) { body } }'
    )
    await ask(
      engine, 'mutation { editBody(guildId: "1", name: "nope", body: "x") { body } }'
    )
    missed = await ask(
      engine,
      'mutation { a: editBody(guildId: "1", name: "nope", body: "x") { body } '
      'b: editBody(guildId: "1", name: "hello", body: "after") { body } }',
    )
    check(
      "a mutation field that finds nothing does not stop the fields after it",
      missed == {"data": {"a": None, "b": {"body": "after"}}},
      missed,
    )
    await ask(engine, 'mutation { removeCommand(guildId: "1", name: "bye") }')
    await ask(engine, '{ guild(id: "1") { commands { name } } }')
    await ask(engine, 'mutation { detach(guildId: "1", name: "hello") }')
    await ask(engine, '{ guild(id: "1") { commands { name } } }')

    atomic = await ask(
      engine,
      'mutation { ok: addCommand(guildId: "1", name: "atomic", body: "a") { name } '
      'bad: addCommand(guildId: "1", name: "atomic", body: "b") { name } }',
    )
    kept = await ask(engine, '{ command(guildId: "1", name: "atomic") { name } }')
    check(
      "the steps of one mutation request are all-or-nothing",
      atomic["data"] is None and kept["data"]["command"] is None,
      (atomic, kept),
    )

    for n in range(5):
      await ask(
        engine,
        f'mutation {{ addCommand(guildId: "2", name: "c{n}", body: "b") {{ name }} }}',
      )
    page = [
      [
        c["name"]
        for c in (
          await ask(engine, f'{{ allCommands(first: 2, offset: {o}) {{ name }} }}')
        )["data"]["allCommands"]
      ]
      for o in (0, 2, 4, 6)
    ]
    flat = [name for chunk in page for name in chunk]
    again = [
      [
        c["name"]
        for c in (
          await ask(engine, f"{{ allCommands(first: 2, offset: {o}) {{ name }} }}")
        )["data"]["allCommands"]
      ]
      for o in (0, 2, 4, 6)
    ]
    check(
      "scan pages cover every entity once, in a stable order that is not the key order",
      sorted(flat) == ["c0", "c1", "c2", "c3", "c4", "hello"]
      and page == again
      and flat != sorted(flat),
      (page, again),
    )
    await ask(engine, '{ allCommands(first: 5000, offset: 0) { name } }')

    # Evolving a schema: adding is safe, and removing only hides.
    v1 = 'type Note @entity(key: ["id"]) { id: ID! text: String! } type Query { note(id: ID!): Note @from(key: {id: id}) } type Mutation { addNote(id: ID!, text: String!): Note! @insert(key: {id: id}, set: {id: id, text: text}) }'
    v2 = 'type Note @entity(key: ["id"]) { id: ID! text: String! pinned: Boolean } type Query { note(id: ID!): Note @from(key: {id: id}) }'
    v3 = 'type Note @entity(key: ["id"]) { id: ID! } type Query { note(id: ID!): Note @from(key: {id: id}) }'
    await engine.apply_modules(
      [GraphModule(id="cmds", schema=commands), GraphModule(id="notes", schema=v1)]
    )
    await ask(engine, 'mutation { addNote(id: "1", text: "kept") { id } }')
    await engine.apply_modules(
      [GraphModule(id="cmds", schema=commands), GraphModule(id="notes", schema=v2)]
    )
    await ask(engine, '{ note(id: "1") { text pinned } }')
    await engine.apply_modules(
      [GraphModule(id="cmds", schema=commands), GraphModule(id="notes", schema=v3)]
    )
    await engine.apply_modules(
      [GraphModule(id="cmds", schema=commands), GraphModule(id="notes", schema=v2)]
    )
    await ask(engine, '{ note(id: "1") { text } }')
    await executor.close()

  # The first module in docs/store.rst, taken from the page itself and run as written.
  import re

  page = (ROOT / "src/micro/docs/store.rst").read_text()
  documented = re.search(r'schema="""(.*?)"""', page, re.DOTALL)
  assert documented is not None
  with tempfile.TemporaryDirectory() as raw:
    executor = SQLiteGraph(os.path.join(raw, "docs.db"))
    await executor.start()
    engine = GraphEngine(executor)
    await engine.apply_modules(
      [GraphModule(id="myapp.commands", schema=documented.group(1))]
    )
    await ask(
      engine, 'mutation { addGuild(id: "1234", name: "Home", prefix: "!") { id } }'
    )
    await ask(
      engine,
      'mutation($g: ID!, $n: String!, $b: String!) {'
      '  c: addCommand(guildId: $g, name: $n, body: $b) { name }'
      '  a: attach(guildId: $g, name: $n)'
      '}',
      {"g": "1234", "n": "hello", "b": "Hi!"},
    )
    await ask(engine, 'mutation { used(guildId: "1234", name: "hello") { uses } }')
    await ask(engine, '{ guild(id: "1234") { name commands { name uses } } }')
    await executor.close()

  # The documented flow: a service declares the module, a Store process serves it.
  async with Stack(App()) as stack:
    module = GraphModule(
      id="smoke.tags",
      schema="""
      type Tag @entity(key: ["name"]) { name: ID! uses: Int }
      type Query { tag(name: ID!): Tag @from(key: {name: name}) }
      type Mutation {
        addTag(name: ID!, uses: Int): Tag! @insert(key: {name: name}, set: {name: name, uses: uses})
        setUses(name: ID!, uses: Int!): Tag @update(key: {name: name}, set: {uses: uses})
      }
    """,
    )
    owner = Service("tags")
    owner.uses(module)
    with tempfile.TemporaryDirectory() as raw:
      store = Store(SQLiteGraph(os.path.join(raw, "store.db")))
      await stack.runtime.add(store, owner)
      client = StoreClient(owner.client)
      deadline = time.monotonic() + 10
      result: dict[str, Any] = {}
      while time.monotonic() < deadline:
        try:
          answer = await client.execute(
            t'mutation {{ addTag(name: "py", uses: 3) {{ name uses }} }}'
          )
          if isinstance(answer, Ok):
            result = {"data": answer.value}
            break
          result = {"error": str(answer.error)}
        except Exception as error:  # the Store is still composing the module
          result = {"error": str(error)}
        await asyncio.sleep(0.2)
      check(
        "service.uses(module) + a Store process: StoreClient.execute works",
        (result.get("data") or {}).get("addTag") == {"name": "py", "uses": 3},
        result,
      )
      again = await client.execute(
        t'mutation {{ addTag(name: "py", uses: 1) {{ name }} }}'
      )
      broken = await client.execute(t"{{ noSuchField }}")
      check(
        "a refused write is a Conflict (so .ignore(Conflict) works), a broken query a BadQuery",
        isinstance(again, Err)
        and isinstance(again.error, Conflict)
        and isinstance(again.error, StoreError)
        and again.error.code == "CONFLICT"
        and again.ignore(Conflict) is None
        and isinstance(broken, Err)
        and isinstance(broken.error, BadQuery)
        and broken.error.code is None,
        (again, broken),
      )
      tricky, uses = 'py") { name } } # "', 2
      made = await client.execute(
        t"mutation {{ addTag(name: {tricky}, uses: {uses}) {{ name uses }} }}"
      )
      name = "py"
      found = await client.execute(t"{{ tag(name: {name}) {{ uses }} }}")
      try:
        await client.execute("{ tag }")  # type: ignore[arg-type]
        refused = False
      except TypeError:
        refused = True
      check(
        "a t-string query sends each value as a variable, typed by the store, injection-safe",
        made == Ok({"addTag": {"name": tricky, "uses": 2}})
        and found == Ok({"tag": {"uses": 3}})
        and refused,
        (made, found),
      )

      class TooFew(Exception):
        pass

      async def spend(name: str, cost: int) -> Steps[int, TooFew]:
        data = yield t"{{ tag(name: {name}) {{ uses }} }}"
        have = (data.get("tag") or {}).get("uses") or 0
        await asyncio.sleep(0)  # any async code between the queries
        if have < cost:
          yield Err(TooFew(have))
        yield t"mutation {{ setUses(name: {name}, uses: {have - cost}) {{ uses }} }}"
        yield Ok(have - cost)

      async def conflicting(name: str) -> Steps[None, TooFew]:
        yield t"mutation {{ setUses(name: {name}, uses: 99) {{ uses }} }}"
        yield t'mutation {{ addTag(name: "py", uses: 1) {{ name }} }}'  # a Conflict
        yield Ok(None)

      async def raising(name: str) -> Steps[None, TooFew]:
        yield t"mutation {{ setUses(name: {name}, uses: 77) {{ uses }} }}"
        raise RuntimeError("bug")
        yield Ok(None)  # pyright: ignore[reportUnreachable]

      async def calls_execute(name: str) -> Steps[None, TooFew]:
        await client.execute(t"{{ tag(name: {name}) {{ uses }} }}")
        yield Ok(None)

      async def uses_of(name: str) -> object:
        return (await client.execute(t"{{ tag(name: {name}) {{ uses }} }}")).unwrap()

      spent = await client.transaction(spend, "py", 1)
      after_spend = await uses_of("py")
      refused = await client.transaction(spend, "py", 100)
      after_refused = await uses_of("py")
      conflicted = await client.transaction(conflicting, "py")
      after_conflict = await uses_of("py")
      try:
        await client.transaction(raising, "py")
        raised = False
      except RuntimeError:
        raised = True
      after_raise = await uses_of("py")
      try:
        await client.transaction(calls_execute, "py")
        guarded = False
      except RuntimeError:
        guarded = True
      check(
        "a transaction commits on Ok and rolls back on Err, a refused query or an exception",
        spent == Ok(2)
        and after_spend == {"tag": {"uses": 2}}
        and isinstance(refused, Err)
        and isinstance(refused.error, TooFew)
        and after_refused == {"tag": {"uses": 2}}
        and isinstance(conflicted, Err)
        and isinstance(conflicted.error, Conflict)
        and after_conflict == {"tag": {"uses": 2}}
        and raised
        and after_raise == {"tag": {"uses": 2}}
        and guarded,
        (spent, after_spend, refused, after_refused, conflicted, after_conflict),
      )

      # A client that opens a transaction and vanishes: its presence goes, the store
      # rolls back, and the store serves again.
      from micro.store._service import STORE_BEGIN, TransactionStart

      ghost = await stack.runtime.register(
        kind="store-transaction", name="store", id="ghost"
      )
      begun = await owner.client.request(STORE_BEGIN, TransactionStart(id="ghost"))
      await stack.runtime.request(
        begun.subject,
        b'{"op": "execute", "body": {"query": "mutation { setUses(name: \\"py\\", uses: 55) { uses } }"}}',
        timeout=5,
      )
      await stack.runtime.unregister(ghost)
      served = await asyncio.wait_for(uses_of("py"), 30)
      check(
        "a transaction whose client is gone is rolled back and the store serves again",
        served == {"tag": {"uses": 2}},
        served,
      )


SCENARIOS: dict[str, Callable[[], Awaitable[None]]] = {
  "basics": basics,
  "sync": sync_scenarios,
  "runtime-commands": runtime_command_scenarios,
  "idle": idle_scenarios,
  "config": config_scenarios,
  "gateway-config": gateway_config_scenarios,
  "handover": handover_scenarios,
  "docs": docs_scenarios,
  "ui-limits": ui_limits_scenarios,
  "logging": logging_scenarios,
  "errors": error_hook_scenarios,
  "helpers": helper_scenarios,
  "state": state_scenarios,
  "endpoint": endpoint_scenarios,
  "custom": custom_package_scenarios,
  "cli": cli_scenarios,
  "cli-dev": cli_dev_scenarios,
  "pkg-cli": pkg_cli_scenarios,
  "pkg-merging": pkg_merging_scenarios,
  "pkg-refs": pkg_refs_scenarios,
  "pkg-environment": pkg_environment_scenarios,
  "service": service_scenarios,
  "routes": route_scenarios,
  "health": health_scenarios,
  "ui": ui_scenarios,
  "api": api_scenarios,
  "scheduler": scheduler_scenarios,
  "store": store_scenarios,
}


SCENARIO_TIMEOUT = 150
"""Seconds a scenario may take before it fails with a dump of what is waiting."""


async def main() -> int:
  chosen = chosen_scenarios()
  timings: list[tuple[str, float]] = []
  for name in chosen:
    started = time.perf_counter()
    try:
      await asyncio.wait_for(SCENARIOS[name](), SCENARIO_TIMEOUT)
    except TimeoutError as error:
      print(
        f"  scenario {name} did not finish in {SCENARIO_TIMEOUT}s; it was waiting here:"
      )
      traceback.print_exception(error, limit=-8)
      check(f"scenario {name} finishes", False)
    timings.append((name, time.perf_counter() - started))
  failed = [name for name, ok in results if not ok]
  print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
  return len(failed)


def chosen_scenarios() -> list[str]:
  wanted = sys.argv[1:]
  return [n for n in SCENARIOS if not wanted or any(item in n for item in wanted)]


def run_forked(chosen: list[str]) -> int:
  """Run every scenario at once, each in a forked copy of this process.

  Everything is imported once, here; a fork starts with it already loaded, so a
  scenario costs only what it does. Scenarios own their NATS server, ports and fake
  Discord, so they do not interact, and separate processes keep the ones that edit
  the environment from leaking into the others.
  """
  started = time.perf_counter()
  logs: dict[str, str] = {}
  running: dict[int, str] = {}
  for name in chosen:
    log_file = tempfile.NamedTemporaryFile(prefix=f"smoke-{name}-", delete=False)  # noqa: SIM115
    log_file.close()
    logs[name] = log_file.name
    pid = os.fork()
    if pid == 0:
      code = 1
      try:
        fd = os.open(log_file.name, os.O_WRONLY | os.O_TRUNC)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.environ["SMOKE_CHILD"] = "1"
        sys.argv = [sys.argv[0], name]
        code = 1 if asyncio.run(main()) else 0
      except BaseException:
        traceback.print_exc()
      finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)  # a forked child never returns into the parent's code
    running[pid] = name
  took: dict[str, float] = {}
  codes: dict[str, int] = {}
  while running:
    pid, status = os.wait()
    name = running.pop(pid)
    took[name] = time.perf_counter() - started
    codes[name] = os.waitstatus_to_exitcode(status)
  passed = failed = 0
  for name in chosen:
    out = Path(logs[name]).read_text(errors="replace")
    Path(logs[name]).unlink(missing_ok=True)
    print(out, end="")
    for line in out.splitlines():
      if line.endswith(" failed") and " passed, " in line:
        counts = line.split()
        passed += int(counts[0])
        failed += int(counts[2])
    if codes[name] and not any(" passed, " in line for line in out.splitlines()):
      print(f"  FAIL  scenario {name} crashed (exit {codes[name]})")
      failed += 1
  print(f"\n{passed} passed, {failed} failed in {time.perf_counter() - started:.0f}s")
  print(
    "slowest:",
    ", ".join(
      f"{n} {t:.1f}s" for n, t in sorted(took.items(), key=lambda i: -i[1])[:14]
    ),
  )
  return failed


if __name__ == "__main__":
  if len(chosen_scenarios()) > 1 and not os.environ.get("SMOKE_CHILD"):
    sys.exit(run_forked(chosen_scenarios()))
  sys.exit(asyncio.run(main()))

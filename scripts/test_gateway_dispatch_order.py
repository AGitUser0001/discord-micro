"""Run with uv run python scripts/test_gateway_dispatch_order.py."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import hikari

from micro.gateway._connection import HikariShard
from micro.gateway._events import ConnectionEventKind
from micro.gateway._state import ShardState


class DispatchOrder(unittest.IsolatedAsyncioTestCase):
  async def test_fresh_ready_cannot_erase_concurrent_guild_create(self) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    state = ShardState()

    class Host:
      def intents_for(self, generation):
        return hikari.Intents.GUILDS

      async def on_connection(self, session, kind):
        if kind is ConnectionEventKind.INVALIDATED:
          entered.set()
          await release.wait()
        elif kind is ConnectionEventKind.READY:
          state.clear()

      async def on_dispatch(self, session, name, payload):
        state.apply(name, payload, chunks=False)

    session = HikariShard(Host(), 1, 0, 1)
    session.connection_id = "old-session"
    ready = SimpleNamespace(
      name="READY", shard=None, payload={"guilds": [{"id": "500"}]}
    )
    guild = SimpleNamespace(
      name="GUILD_CREATE", shard=None, payload={"id": "500", "name": "test"}
    )
    first = asyncio.create_task(session._on_dispatch(ready))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(session._on_dispatch(guild))
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), 1)
    self.assertEqual(state.answer("guild", {"guild_id": "500"})["id"], "500")

  async def test_member_request_does_not_block_dispatch(self) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    host = SimpleNamespace(
      intents_for=lambda generation: hikari.Intents.GUILD_MEMBERS,
      on_connection=AsyncMock(),
      on_dispatch=AsyncMock(),
    )
    session = HikariShard(host, 1, 0, 1)

    async def request(*args, **kwargs):
      entered.set()
      await release.wait()

    shard = SimpleNamespace(request_guild_members=request)
    guild = SimpleNamespace(name="GUILD_CREATE", shard=shard, payload={"id": "500"})
    task = asyncio.create_task(session._on_dispatch(guild))
    try:
      await asyncio.wait_for(entered.wait(), 1)
      host.on_dispatch.assert_awaited_once_with(session, "GUILD_CREATE", guild.payload)
      update = SimpleNamespace(name="GUILD_UPDATE", shard=shard, payload={"id": "500"})
      await asyncio.wait_for(session._on_dispatch(update), 1)
      host.on_dispatch.assert_awaited_with(session, "GUILD_UPDATE", update.payload)
    finally:
      release.set()
      await task


if __name__ == "__main__":
  unittest.main()

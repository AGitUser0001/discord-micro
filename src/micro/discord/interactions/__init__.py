"""Interaction templates: commands, components, and modals on any service.

    from micro.discord import Commands, Context, Draft, Interaction

    service = Service("tickets")
    commands = Commands(service)

    @commands.slash("ticket", description="Open a ticket")
    async def ticket(ctx: Context, interaction: Interaction, topic: str) -> None:
      await interaction.respond(Draft(f"Opened {topic}"))

Run `InteractionRouter` (routes raw interactions) and `CommandSync` (registers
converged commands) once per deployment, with any number of replicas.
"""

from ._application import Context
from ._commands import (
  Choice,
  Command,
  CommandGroup,
  CommandOutdated,
  Mentionable,
  Option,
  validate_command_name,
  validate_menu_name,
)
from ._context import (
  TOKEN_LIFETIME,
  AlreadyResponded,
  Interaction,
  InteractionExpired,
  InteractionState,
  InvalidResponse,
  Resolved,
  ResponseType,
  Submitted,
)
from ._custom_id import CUSTOM_ID_LIMIT, CustomId
from ._endpoint import InteractionEndpoint
from ._flow import Flow, Middleware, MiddlewareError, defers
from ._pattern import PatternRoute, Route
from ._router import InteractionRouter
from ._runtime_commands import CommandsHeld, RefusedCommands, RuntimeCommands, option
from ._sync import (
  COMMANDS_REFUSED,
  COMMANDS_RETRY,
  COMMANDS_SYNCED,
  SYNC_LOCK,
  CommandsRefused,
  CommandsRetry,
  CommandsSynced,
  CommandSync,
  SyncFailed,
  sync_commands,
)
from ._templates import (
  INTERACTIONS_KEY,
  RESPONSE_DEADLINE,
  Commands,
  Components,
  ErrorHook,
  InteractionTemplate,
  Modals,
  ensure_interactions_stream,
  report_failure,
  route_consumer,
)

__all__ = (
  "COMMANDS_REFUSED",
  "COMMANDS_RETRY",
  "COMMANDS_SYNCED",
  "CUSTOM_ID_LIMIT",
  "INTERACTIONS_KEY",
  "RESPONSE_DEADLINE",
  "SYNC_LOCK",
  "TOKEN_LIFETIME",
  "AlreadyResponded",
  "Choice",
  "Command",
  "CommandGroup",
  "CommandOutdated",
  "CommandSync",
  "Commands",
  "CommandsHeld",
  "CommandsRefused",
  "CommandsRetry",
  "CommandsSynced",
  "Components",
  "Context",
  "CustomId",
  "ErrorHook",
  "Flow",
  "Interaction",
  "InteractionEndpoint",
  "InteractionExpired",
  "InteractionRouter",
  "InteractionState",
  "InteractionTemplate",
  "InvalidResponse",
  "Mentionable",
  "Middleware",
  "MiddlewareError",
  "Modals",
  "Option",
  "PatternRoute",
  "RefusedCommands",
  "Resolved",
  "ResponseType",
  "Route",
  "RuntimeCommands",
  "Submitted",
  "SyncFailed",
  "defers",
  "ensure_interactions_stream",
  "option",
  "report_failure",
  "route_consumer",
  "sync_commands",
  "validate_command_name",
  "validate_menu_name",
)

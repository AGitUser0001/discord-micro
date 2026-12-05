# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._recordstring_api_role import RecordstringAPIRole
from ._recordstring_api_user import RecordstringAPIUser
from ._recordstring_api_interaction_data_resolved_guild_member import RecordstringAPIInteractionDataResolvedGuildMember
from ._recordstring_api_interaction_data_resolved_channel import RecordstringAPIInteractionDataResolvedChannel
from ._recordstring_api_attachment import RecordstringAPIAttachment


class APIInteractionDataResolved(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    users: RecordstringAPIUser | None = None
    roles: RecordstringAPIRole | None = None
    members: RecordstringAPIInteractionDataResolvedGuildMember | None = None
    channels: RecordstringAPIInteractionDataResolvedChannel | None = None
    attachments: RecordstringAPIAttachment | None = None

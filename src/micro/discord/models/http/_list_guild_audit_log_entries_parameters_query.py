# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._audit_log_action_types import AuditLogActionTypes
from ._snowflake_type import SnowflakeType


class ListGuildAuditLogEntriesParametersQuery(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    user_id: SnowflakeType | None = None
    target_id: SnowflakeType | None = None
    action_type: AuditLogActionTypes | None = None
    before: SnowflakeType | None = None
    after: SnowflakeType | None = None
    limit: Annotated[int | None, Field(ge=1, le=100)] = None

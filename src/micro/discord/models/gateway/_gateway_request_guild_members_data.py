# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._gateway_request_guild_members_data_with_query import GatewayRequestGuildMembersDataWithQuery
from ._gateway_request_guild_members_data_with_user_ids import GatewayRequestGuildMembersDataWithUserIds


class GatewayRequestGuildMembersData(
    RootModel[
        GatewayRequestGuildMembersDataWithQuery
        | GatewayRequestGuildMembersDataWithUserIds | dict[str, Any]
    ]
):
    root: (
        Annotated[Annotated[GatewayRequestGuildMembersDataWithQuery
        | GatewayRequestGuildMembersDataWithUserIds, Field(union_mode='smart')] | dict[str, Any], Field(union_mode='left_to_right')]
    )

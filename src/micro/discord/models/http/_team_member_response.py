# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._snowflake_type import SnowflakeType
from ._team_member_roles import TeamMemberRoles
from ._team_membership_states import TeamMembershipStates
from ._user_response import UserResponse


class TeamMemberResponse(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    user: UserResponse
    team_id: SnowflakeType
    membership_state: TeamMembershipStates
    role: TeamMemberRoles
    permissions: list[str]

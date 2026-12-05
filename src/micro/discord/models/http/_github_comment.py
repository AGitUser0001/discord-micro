# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._github_user import GithubUser


class GithubComment(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    id: int
    html_url: AnyUrl
    user: GithubUser
    commit_id: Annotated[str | None, Field(max_length=152133)] = None
    body: Annotated[str, Field(max_length=152133)]

# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._application_o_auth2_install_params_response import ApplicationOAuth2InstallParamsResponse


class ApplicationIntegrationTypeConfigurationResponse(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    oauth2_install_params: ApplicationOAuth2InstallParamsResponse | None = None

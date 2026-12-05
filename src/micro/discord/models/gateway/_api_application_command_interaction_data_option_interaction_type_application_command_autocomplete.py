# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._api_application_command_interaction_data_integer_option_application_command_autocomplete import APIApplicationCommandInteractionDataIntegerOptionApplicationCommandAutocomplete
from ._api_application_command_interaction_data_number_option_application_command_autocomplete import APIApplicationCommandInteractionDataNumberOptionApplicationCommandAutocomplete
from ._api_application_command_interaction_data_string_option import APIApplicationCommandInteractionDataStringOption
from ._api_application_command_interaction_data_attachment_option import APIApplicationCommandInteractionDataAttachmentOption
from ._api_application_command_interaction_data_boolean_option import APIApplicationCommandInteractionDataBooleanOption
from ._api_application_command_interaction_data_channel_option import APIApplicationCommandInteractionDataChannelOption
from ._api_application_command_interaction_data_mentionable_option import APIApplicationCommandInteractionDataMentionableOption
from ._api_application_command_interaction_data_role_option import APIApplicationCommandInteractionDataRoleOption
from ._api_application_command_interaction_data_user_option import APIApplicationCommandInteractionDataUserOption
from ._api_application_command_interaction_data_subcommand_option_application_command_autocomplete import APIApplicationCommandInteractionDataSubcommandOptionApplicationCommandAutocomplete
from ._api_application_command_interaction_data_subcommand_group_option_application_command_autocomplete import APIApplicationCommandInteractionDataSubcommandGroupOptionApplicationCommandAutocomplete


class APIApplicationCommandInteractionDataOptionInteractionTypeApplicationCommandAutocomplete(
    RootModel[
        APIApplicationCommandInteractionDataIntegerOptionApplicationCommandAutocomplete
        | APIApplicationCommandInteractionDataNumberOptionApplicationCommandAutocomplete
        | APIApplicationCommandInteractionDataStringOption
        | APIApplicationCommandInteractionDataSubcommandGroupOptionApplicationCommandAutocomplete
        | APIApplicationCommandInteractionDataSubcommandOptionApplicationCommandAutocomplete
        | APIApplicationCommandInteractionDataAttachmentOption
        | APIApplicationCommandInteractionDataBooleanOption
        | APIApplicationCommandInteractionDataChannelOption
        | APIApplicationCommandInteractionDataMentionableOption
        | APIApplicationCommandInteractionDataRoleOption
        | APIApplicationCommandInteractionDataUserOption | dict[str, Any]
    ]
):
    root: Annotated[Annotated[APIApplicationCommandInteractionDataIntegerOptionApplicationCommandAutocomplete
        | APIApplicationCommandInteractionDataNumberOptionApplicationCommandAutocomplete
        | APIApplicationCommandInteractionDataStringOption
        | APIApplicationCommandInteractionDataSubcommandGroupOptionApplicationCommandAutocomplete
        | APIApplicationCommandInteractionDataSubcommandOptionApplicationCommandAutocomplete
        | APIApplicationCommandInteractionDataAttachmentOption
        | APIApplicationCommandInteractionDataBooleanOption
        | APIApplicationCommandInteractionDataChannelOption
        | APIApplicationCommandInteractionDataMentionableOption
        | APIApplicationCommandInteractionDataRoleOption
        | APIApplicationCommandInteractionDataUserOption, Field(discriminator='type')] | dict[str, Any], Field(union_mode='left_to_right')]

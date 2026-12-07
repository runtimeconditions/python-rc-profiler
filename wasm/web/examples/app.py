"""A small service that keeps its sessions in Redis."""

from runtimeconditions_common_integrations import KeyValue, KeyValueEngine, cache
from runtimeconditions_env_configuration import (
    KeyValueConfiguration,
    KeyValueConfigurationEnvItem,
    KeyValueConfigurationEnvItemProperty,
)

cache(
    KeyValue(engine=KeyValueEngine.REDIS),
    KeyValueConfiguration(
        env=[
            KeyValueConfigurationEnvItem(
                name="REDIS_URL",
                property=KeyValueConfigurationEnvItemProperty.URL,
                required=True,
            ),
        ],
    ),
)

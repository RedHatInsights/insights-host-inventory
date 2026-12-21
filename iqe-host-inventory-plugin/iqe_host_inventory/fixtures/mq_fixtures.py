import warnings

from iqe_host_inventory.deprecations import DEPRECATE_MQ_FIXTURES
from iqe_host_inventory.fixtures.kafka_fixtures import *  # ruff:ignore[star-import]

warnings.warn(DEPRECATE_MQ_FIXTURES, stacklevel=2)

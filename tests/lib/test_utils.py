from collections import namedtuple
from itertools import product
from tempfile import TemporaryFile
from unittest.mock import MagicMock
from unittest.mock import patch

from pytest import mark
from pytest import raises
from yaml import safe_load

from api.cache import CACHE_PREFIX
from api.cache import GENERATION_KEY_SUFFIX
from api.cache import ORG_GENERATION_KEY_SUFFIX
from api.cache import _invalidate_system_cache_redis
from api.cache import _org_generation_key
from api.cache import delete_cached_system_keys
from api.cache import get_org_cache_generation
from api.cache import get_system_cache_generation
from api.cache import get_system_cache_generations
from api.cache import invalidate_org_system_cache
from api.cache_key import make_system_cache_key
from api.system_cache_key import system_cache_key_base
from app.models import InputGroupSchema
from lib.feature_flags import FLAG_FALLBACK_VALUES
from lib.feature_flags import UNLEASH
from lib.feature_flags import get_flag_value
from lib.feature_flags import get_flag_value_and_fallback
from lib.feature_flags import init_unleash_app
from lib.feature_flags import shutdown_unleash
from tests.helpers.test_utils import SYSTEM_IDENTITY
from tests.helpers.test_utils import generate_uuid
from utils.deploy import main as deploy
from utils.payloads import build_group_payload

RESOURCE_TEMPLATES_INDEXES = {
    "insights-inventory-reaper": 0,
    "insights-host-delete": 1,
    "insights-inventory-mq-service": 2,
    "insights-inventory": 3,
}
TARGETS_INDEXES = {"prod": 0, "stage": 1}
DEPLOY_YML = """$schema: /some-schema

labels:
  some: labels

resourceTemplates:
- name: insights-inventory-reaper
  targets:
  - namespace:
      $ref: /host-inventory-prod.yml
    ref: master
    parameters:
      IMAGE_TAG: 626ae85
      REAPER_SUSPEND: 'true'
  - namespace:
      $ref: /stage-host-inventory-stage.yml
    ref: master
    parameters:
      IMAGE_TAG: 626ae85
      REAPER_SUSPEND: 'true'
- name: insights-host-delete
  parameters:
    REPLICAS: 1
  targets:
  - namespace:
      $ref: /host-inventory-prod.yml
    ref: master
    parameters:
      IMAGE_TAG: 587a4f3
  - namespace:
      $ref: /stage-host-inventory-stage.yml
    ref: master
    parameters:
      IMAGE_TAG: 587a4f3
- name: insights-inventory-mq-service
  parameters:
    REPLICAS: 1
  targets:
  - namespace:
      $ref: /host-inventory-prod.yml
    ref: master
    parameters:
      IMAGE_TAG: 626ae85
  - namespace:
      $ref: /stage-host-inventory-stage.yml
    ref: master
    parameters:
      IMAGE_TAG: 626ae85
- name: insights-inventory
  parameters:
    REPLICAS: 1
  targets:
  - namespace:
      $ref: /host-inventory-prod.yml
    ref: master
    parameters:
      IMAGE_TAG: 626ae85
  - namespace:
      $ref: /stage-host-inventory-stage.yml
    ref: master
    parameters:
      IMAGE_TAG: 626ae85
"""


Args = namedtuple("Args", ("promo_code", "targets"))
TEST_FEATURE_FLAG = "foo.bar.test-feature"


def _run_deploy(promo_code, targets, inp_):
    args = Args(promo_code, targets)

    with TemporaryFile("r+", encoding="utf-8") as inp, TemporaryFile("r+", encoding="utf-8") as outp:
        inp.write(inp_)
        inp.seek(0)

        deploy(args, inp, outp)

        outp.seek(0)
        return outp.read()


def _head(doc):
    lines = doc.split("\n")
    first_lines = lines[0:7]
    return "\n".join(first_lines)


@mark.parametrize(("args_targets"), ([], ["prod"], ["stage"], ["prod", "stage"]))
def test_deploy_image_tag_is_replaced(args_targets):
    promo_code = "abcd1234"

    expected = safe_load(DEPLOY_YML)
    resource_templates = (
        RESOURCE_TEMPLATES_INDEXES["insights-inventory-reaper"],
        RESOURCE_TEMPLATES_INDEXES["insights-inventory-mq-service"],
        RESOURCE_TEMPLATES_INDEXES["insights-inventory"],
    )
    targets = [v for k, v in TARGETS_INDEXES.items() if k in args_targets]
    for rt_i, t_i in product(resource_templates, targets):
        expected["resourceTemplates"][rt_i]["targets"][t_i]["parameters"]["IMAGE_TAG"] = promo_code

    result = _run_deploy(promo_code, args_targets, DEPLOY_YML)
    assert safe_load(result) == expected


def test_deploy_formatting_is_not_changed():
    result = _run_deploy("abcd1234", ["prod", "stage"], DEPLOY_YML)
    assert _head(result) == _head(DEPLOY_YML)


def test_group_payload_defaults():
    uuids = ["489c5a7e-3d73-40ec-a873-a5eccebdcd6a", "a17a21c6-a4c4-44ec-a42c-5499ad511df2"]
    with patch("utils.payloads.random_uuid", side_effect=uuids):
        payload = build_group_payload()
        another_payload = build_group_payload()

    assert InputGroupSchema().load(payload) == payload
    assert InputGroupSchema().load(another_payload) == another_payload
    assert payload["name"] == f"test-group-{uuids[0]}"
    assert another_payload["name"] == f"test-group-{uuids[1]}"
    assert payload["host_ids"] == []

    payload["host_ids"].append("489c5a7e-3d73-40ec-a873-a5eccebdcd6a")
    assert another_payload["host_ids"] == []


@mark.parametrize("name", ["development-group", "Production Servers_1", "a" * 255])
@mark.parametrize(
    "host_ids",
    [
        None,
        [],
        ["489c5a7e-3d73-40ec-a873-a5eccebdcd6a", "a17a21c6-a4c4-44ec-a42c-5499ad511df2"],
    ],
)
def test_group_payload_custom_values(name, host_ids):
    payload = build_group_payload(name=name, host_ids=host_ids)

    assert payload == {"name": name, "host_ids": host_ids if host_ids is not None else []}
    assert InputGroupSchema().load(payload) == payload


def test_group_payload_generated_name_with_existing_hosts():
    host_ids = ["489c5a7e-3d73-40ec-a873-a5eccebdcd6a"]

    payload = build_group_payload(host_ids=host_ids)

    assert payload["host_ids"] == host_ids
    assert InputGroupSchema().load(payload) == payload


def test_group_payload_does_not_share_host_ids():
    host_ids = ["489c5a7e-3d73-40ec-a873-a5eccebdcd6a"]
    payload = build_group_payload(host_ids=host_ids)

    payload["host_ids"].clear()
    assert host_ids == ["489c5a7e-3d73-40ec-a873-a5eccebdcd6a"]

    host_ids.append("a17a21c6-a4c4-44ec-a42c-5499ad511df2")
    assert payload["host_ids"] == []


@patch.dict(FLAG_FALLBACK_VALUES, {TEST_FEATURE_FLAG: False})
def test_feature_flag_no_fallback(_enable_unleash):
    unleash_mock = MagicMock()
    unleash_mock.is_enabled.return_value = True
    with patch.object(UNLEASH, "client", unleash_mock):
        flag_value, using_fallback = get_flag_value_and_fallback(TEST_FEATURE_FLAG, {})
        assert flag_value
        assert not using_fallback


@patch.dict(FLAG_FALLBACK_VALUES, {TEST_FEATURE_FLAG: False})
def test_feature_flag_error_fallback(_enable_unleash):
    unleash_mock = MagicMock()
    unleash_mock.is_enabled.side_effect = ConnectionError("something went wrong :<")
    with patch.object(UNLEASH, "client", unleash_mock):
        flag_value, using_fallback = get_flag_value_and_fallback(TEST_FEATURE_FLAG, {})
        assert not flag_value
        assert using_fallback


@patch.dict(FLAG_FALLBACK_VALUES, {TEST_FEATURE_FLAG: False})
def test_feature_uninitialized_fallback(_enable_unleash):
    with patch.object(UNLEASH, "client", None):
        flag_value, using_fallback = get_flag_value_and_fallback(TEST_FEATURE_FLAG, {})
        assert not flag_value
        assert using_fallback


@patch("lib.feature_flags._shutdown_registered", False)
@patch.object(UNLEASH, "client", None)
@patch("lib.feature_flags.threading._register_atexit")
@patch.object(UNLEASH, "init_app")
def test_init_unleash_app_registers_shutdown_once(init_app_mock, register_atexit_mock):
    init_unleash_app("app")
    init_unleash_app("app")

    assert init_app_mock.call_count == 2
    register_atexit_mock.assert_called_once_with(shutdown_unleash)


@patch("lib.feature_flags.threading._register_atexit")
def test_init_unleash_app_destroys_previous_client(register_atexit_mock):  # noqa: ARG001
    previous_client = MagicMock()
    new_client = MagicMock()

    def init_app(_app):
        UNLEASH.client = new_client

    with patch.object(UNLEASH, "client", previous_client), patch.object(UNLEASH, "init_app", side_effect=init_app):
        init_unleash_app("app")
        assert UNLEASH.client is new_client

    previous_client.destroy.assert_called_once()
    new_client.destroy.assert_not_called()


def test_shutdown_unleash_destroys_client():
    unleash_mock = MagicMock()
    with patch.object(UNLEASH, "client", unleash_mock):
        shutdown_unleash()
    unleash_mock.destroy.assert_called_once()


def test_shutdown_unleash_uninitialized():
    with patch.object(UNLEASH, "client", None):
        shutdown_unleash()


def test_shutdown_unleash_swallows_errors():
    unleash_mock = MagicMock()
    unleash_mock.destroy.side_effect = RuntimeError("boom")
    with patch.object(UNLEASH, "client", unleash_mock):
        shutdown_unleash()
    unleash_mock.destroy.assert_called_once()


def test_make_system_cache_key_invalid():
    insights_id = None
    org_id = "101010191"
    owner_id = "1919388393"
    with raises(Exception):  # noqa: B017
        make_system_cache_key(insights_id, org_id, owner_id)


def test_make_system_cache_key_valid():
    insights_id = "c89080c6-4ae8-444c-bbd0-470860397b4b"
    org_id = "101010191"
    owner_id = "1919388393"
    key = make_system_cache_key(insights_id, org_id, owner_id)
    assert key == f"insights_id={insights_id}_org={org_id}_user=SYSTEM-{owner_id}:g0"


def test_make_system_cache_key_with_forwarded_identity():
    insights_id = generate_uuid()
    org_id = "test"
    owner_id = SYSTEM_IDENTITY["system"]["cn"]
    forwarded_identity = generate_uuid()
    key = make_system_cache_key(insights_id, org_id, owner_id, forwarded_identity=forwarded_identity)
    assert key == (f"insights_id={insights_id}_org={org_id}_user=SYSTEM-{owner_id}:g0_subman={forwarded_identity}")


def test_make_system_cache_key_with_generation():
    insights_id = generate_uuid()
    org_id = "test"
    owner_id = "abc"
    key = make_system_cache_key(insights_id, org_id, owner_id, generation=5)
    assert key == f"insights_id={insights_id}_org={org_id}_user=SYSTEM-{owner_id}:g5"


def test_make_system_cache_key_with_generation_and_forwarded_identity():
    insights_id = generate_uuid()
    org_id = "test"
    owner_id = "abc"
    forwarded_identity = generate_uuid()
    key = make_system_cache_key(insights_id, org_id, owner_id, forwarded_identity=forwarded_identity, generation=3)
    assert key == (f"insights_id={insights_id}_org={org_id}_user=SYSTEM-{owner_id}:g3_subman={forwarded_identity}")


def test_make_system_cache_key_with_org_generation_zero():
    insights_id = generate_uuid()
    org_id = "test"
    owner_id = "abc"
    key = make_system_cache_key(insights_id, org_id, owner_id, generation=5, org_generation=0)
    assert key == f"insights_id={insights_id}_org={org_id}_user=SYSTEM-{owner_id}:g5"


def test_make_system_cache_key_with_org_generation_positive():
    insights_id = generate_uuid()
    org_id = "test"
    owner_id = "abc"
    key = make_system_cache_key(insights_id, org_id, owner_id, generation=5, org_generation=3)
    assert key == f"insights_id={insights_id}_org={org_id}_user=SYSTEM-{owner_id}:g5:o3"


def test_make_system_cache_key_with_org_generation_and_forwarded_identity():
    insights_id = generate_uuid()
    org_id = "test"
    owner_id = "abc"
    forwarded_identity = generate_uuid()
    key = make_system_cache_key(
        insights_id,
        org_id,
        owner_id,
        forwarded_identity=forwarded_identity,
        generation=3,
        org_generation=2,
    )
    assert key == (f"insights_id={insights_id}_org={org_id}_user=SYSTEM-{owner_id}:g3:o2_subman={forwarded_identity}")


@patch("api.cache._invalidate_system_cache")
def test_delete_cached_system_keys_increments_generation(invalidate_mock):
    insights_id = generate_uuid()
    org_id = "test"
    owner_id = "abc"

    delete_cached_system_keys(insights_id=insights_id, org_id=org_id, owner_id=owner_id)

    invalidate_mock.assert_called_once_with(insights_id, org_id, owner_id)


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
def test_get_system_cache_generation_returns_stored_value(redis_client_mock):
    insights_id = generate_uuid()
    org_id = "test"
    owner_id = "abc"
    redis_client_mock.get.return_value = b"7"

    assert get_system_cache_generation(insights_id, org_id, owner_id) == 7
    # Should NOT call set when key already exists
    redis_client_mock.set.assert_not_called()


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
@patch("app.common.inventory_config")
def test_get_system_cache_generation_inits_counter_when_key_missing(inventory_config_mock, redis_client_mock):
    insights_id = generate_uuid()
    org_id = "test"
    owner_id = "abc"
    redis_client_mock.get.return_value = None
    redis_client_mock.set.return_value = True
    cache_ttl = 129600
    inventory_config_mock.return_value.cache_insights_client_system_timeout_sec = cache_ttl

    assert get_system_cache_generation(insights_id, org_id, owner_id) == 0

    base_key = system_cache_key_base(insights_id, org_id, owner_id)
    expected_gen_key = f"{CACHE_PREFIX}{base_key}{GENERATION_KEY_SUFFIX}"
    redis_client_mock.set.assert_called_once_with(expected_gen_key, 0, ex=cache_ttl, nx=True)


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
@patch("app.common.inventory_config")
def test_get_system_cache_generation_rereads_on_concurrent_invalidation(inventory_config_mock, redis_client_mock):
    """When SET NX fails because a concurrent INCR created the key, re-read the actual generation."""
    insights_id = generate_uuid()
    org_id = "test"
    owner_id = "abc"
    # First GET returns None (key missing), second GET returns the value set by concurrent INCR
    redis_client_mock.get.side_effect = [None, b"1"]
    redis_client_mock.set.return_value = False  # NX failed — key was just created by INCR
    cache_ttl = 129600
    inventory_config_mock.return_value.cache_insights_client_system_timeout_sec = cache_ttl

    assert get_system_cache_generation(insights_id, org_id, owner_id) == 1


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "NullCache"})
def test_get_system_cache_generation_returns_zero_when_redis_disabled():
    assert get_system_cache_generation(generate_uuid(), "test", "abc") == 0


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("app.common.inventory_config")
@patch("api.cache.REDIS_CLIENT")
def test_invalidate_system_cache_redis_increments_generation(redis_client_mock, inventory_config_mock):
    insights_id = generate_uuid()
    org_id = "test"
    owner_id = "abc"
    base_key = system_cache_key_base(insights_id, org_id, owner_id)
    expected_gen_key = f"{CACHE_PREFIX}{base_key}{GENERATION_KEY_SUFFIX}"

    cache_ttl = 129600
    inventory_config_mock.return_value.cache_insights_client_system_timeout_sec = cache_ttl

    pipe_mock = MagicMock()
    pipe_mock.execute.return_value = [1, True]
    redis_client_mock.pipeline.return_value = pipe_mock

    _invalidate_system_cache_redis(insights_id, org_id, owner_id)

    pipe_mock.incr.assert_called_once_with(expected_gen_key)
    pipe_mock.expire.assert_called_once_with(expected_gen_key, cache_ttl)


def test_org_generation_key_format():
    assert _org_generation_key("12345") == "flask_cache_org=12345:org_gen"


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
def test_get_org_cache_generation_returns_stored_value(redis_client_mock):
    org_id = "test_org"
    redis_client_mock.get.return_value = b"4"

    assert get_org_cache_generation(org_id) == 4
    redis_client_mock.set.assert_not_called()


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
def test_get_org_cache_generation_inits_counter_when_key_missing(redis_client_mock):
    org_id = "test_org"
    redis_client_mock.get.return_value = None
    redis_client_mock.set.return_value = True

    assert get_org_cache_generation(org_id) == 0

    expected_org_gen_key = f"{CACHE_PREFIX}org={org_id}{ORG_GENERATION_KEY_SUFFIX}"
    redis_client_mock.set.assert_called_once_with(expected_org_gen_key, 0, nx=True)


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
def test_get_org_cache_generation_rereads_on_concurrent_invalidation(redis_client_mock):
    org_id = "test_org"
    redis_client_mock.get.side_effect = [None, b"2"]
    redis_client_mock.set.return_value = False

    assert get_org_cache_generation(org_id) == 2


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "NullCache"})
def test_get_org_cache_generation_returns_zero_when_redis_disabled():
    assert get_org_cache_generation("test_org") == 0


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
def test_invalidate_org_system_cache_increments_counter(redis_client_mock):
    org_id = "test_org"
    expected_org_gen_key = f"{CACHE_PREFIX}org={org_id}{ORG_GENERATION_KEY_SUFFIX}"

    invalidate_org_system_cache(org_id)

    redis_client_mock.incr.assert_called_once_with(expected_org_gen_key)
    redis_client_mock.expire.assert_not_called()


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "NullCache"})
@patch("api.cache.REDIS_CLIENT")
def test_invalidate_org_system_cache_disabled_when_not_redis(redis_client_mock):
    invalidate_org_system_cache("test_org")
    redis_client_mock.incr.assert_not_called()


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
def test_get_system_cache_generations_returns_stored_values(redis_client_mock):
    insights_id = generate_uuid()
    org_id = "test_org"
    owner_id = "abc"
    redis_client_mock.mget.return_value = [b"3", b"5"]

    sys_gen, org_gen = get_system_cache_generations(insights_id, org_id, owner_id)
    assert sys_gen == 3
    assert org_gen == 5

    base_key = system_cache_key_base(insights_id, org_id, owner_id)
    expected_sys_key = f"{CACHE_PREFIX}{base_key}{GENERATION_KEY_SUFFIX}"
    expected_org_key = f"{CACHE_PREFIX}org={org_id}{ORG_GENERATION_KEY_SUFFIX}"
    redis_client_mock.mget.assert_called_once_with([expected_sys_key, expected_org_key])
    redis_client_mock.set.assert_not_called()


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
@patch("app.common.inventory_config")
def test_get_system_cache_generations_lazy_inits_missing_keys(inventory_config_mock, redis_client_mock):
    insights_id = generate_uuid()
    org_id = "test_org"
    owner_id = "abc"
    cache_ttl = 129600
    inventory_config_mock.return_value.cache_insights_client_system_timeout_sec = cache_ttl

    redis_client_mock.mget.return_value = [None, None]
    redis_client_mock.set.return_value = True

    sys_gen, org_gen = get_system_cache_generations(insights_id, org_id, owner_id)
    assert sys_gen == 0
    assert org_gen == 0

    base_key = system_cache_key_base(insights_id, org_id, owner_id)
    expected_sys_key = f"{CACHE_PREFIX}{base_key}{GENERATION_KEY_SUFFIX}"
    expected_org_key = f"{CACHE_PREFIX}org={org_id}{ORG_GENERATION_KEY_SUFFIX}"

    assert redis_client_mock.set.call_count == 2
    redis_client_mock.set.assert_any_call(expected_sys_key, 0, ex=cache_ttl, nx=True)
    redis_client_mock.set.assert_any_call(expected_org_key, 0, nx=True)


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
@patch("app.common.inventory_config")
def test_get_system_cache_generations_rereads_on_race(inventory_config_mock, redis_client_mock):
    insights_id = generate_uuid()
    org_id = "test_org"
    owner_id = "abc"
    cache_ttl = 129600
    inventory_config_mock.return_value.cache_insights_client_system_timeout_sec = cache_ttl

    redis_client_mock.mget.return_value = [None, None]
    redis_client_mock.set.return_value = False
    redis_client_mock.get.side_effect = [b"1", b"2"]

    sys_gen, org_gen = get_system_cache_generations(insights_id, org_id, owner_id)
    assert sys_gen == 1
    assert org_gen == 2


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "NullCache"})
def test_get_system_cache_generations_returns_zeros_when_redis_disabled():
    assert get_system_cache_generations(generate_uuid(), "test_org", "abc") == (0, 0)


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
def test_get_system_cache_generations_handles_redis_error(redis_client_mock):
    redis_client_mock.mget.side_effect = Exception("Redis connection lost")
    assert get_system_cache_generations(generate_uuid(), "test_org", "abc") is None


@patch.dict(FLAG_FALLBACK_VALUES, {TEST_FEATURE_FLAG: False})
def test_get_flag_value_builds_context_from_org_id(_enable_unleash):
    """Test get_flag_value() builds orgId context from org_id parameter."""
    unleash_mock = MagicMock()
    unleash_mock.is_enabled.return_value = True
    org_id = "1234567"

    with patch.object(UNLEASH, "client", unleash_mock):
        flag_value = get_flag_value(TEST_FEATURE_FLAG, org_id)

        # Verify flag value returned
        assert flag_value is True

        # Verify Unleash was called with the org_id context
        unleash_mock.is_enabled.assert_called_once()
        call_args = unleash_mock.is_enabled.call_args
        assert call_args[1]["context"] == {"orgId": org_id}


@patch.dict(FLAG_FALLBACK_VALUES, {TEST_FEATURE_FLAG: False})
@mark.parametrize(
    ("org_id", "expected_enabled"),
    [
        ("3340851", True),  # Org with feature enabled
        ("9999999", False),  # Org with feature disabled
    ],
)
def test_get_flag_value_org_specific_targeting(_enable_unleash, org_id, expected_enabled):
    """Test get_flag_value() with org-specific targeting via orgId context."""
    unleash_mock = MagicMock()
    # Simulate Unleash's org-specific targeting behavior
    unleash_mock.is_enabled.return_value = expected_enabled

    with patch.object(UNLEASH, "client", unleash_mock):
        flag_value = get_flag_value(TEST_FEATURE_FLAG, org_id)

        # Verify correct value based on org_id
        assert flag_value == expected_enabled

        # Verify context was passed to Unleash and that we no longer use userId
        call_args = unleash_mock.is_enabled.call_args
        assert call_args is not None

        context = call_args[1]["context"]
        assert context == {"orgId": org_id}


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
def test_get_org_cache_generation_handles_redis_error(redis_client_mock):
    redis_client_mock.get.side_effect = Exception("Redis connection lost")
    assert get_org_cache_generation("test_org") is None


@patch("api.cache.CACHE_CONFIG", {"CACHE_TYPE": "RedisCache"})
@patch("api.cache.REDIS_CLIENT")
def test_invalidate_org_system_cache_handles_redis_error(redis_client_mock):
    redis_client_mock.incr.side_effect = Exception("Redis connection lost")
    # Should log exception and not raise
    invalidate_org_system_cache("test_org")


@patch("api.cache.CACHE_CONFIG", None)
def test_org_cache_functions_handle_none_cache_config():
    assert get_org_cache_generation("test_org") == 0
    assert get_system_cache_generations("test-uuid", "test_org", "owner") == (0, 0)
    invalidate_org_system_cache("test_org")

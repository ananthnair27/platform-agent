import pytest

from platform_agent.spec import SpecError, platform_from_dict, service_from_dict

GOOD = {"name": "url-shortener", "image": "url-shortener", "port": 8080}


def test_minimal_service_gets_safe_defaults():
    s = service_from_dict(GOOD)
    assert s.namespace == "url-shortener"
    assert s.tag != "latest" and s.min_replicas >= 2


@pytest.mark.parametrize("change, message", [
    ({"port": 80}, "unprivileged"),
    ({"name": "URL_Shortener"}, "DNS label"),
    ({"tag": "latest"}, "not 'latest'"),
    ({"image": "myacr.azurecr.io/app:1.0"}, "no tag"),
    ({"env": {"DB_PASSWORD": "password=hunter2"}}, "credential"),
    ({"min_replicas": 5, "max_replicas": 2}, "replicas"),
    ({"memory_limit": "1GB"}, "quantity"),
    ({"secrets": [{"key_vault_secret": "db_url!", "env": "DATABASE_URL"}]}, "Key Vault secret name"),
])
def test_invalid_service_is_rejected_with_reason(change, message):
    with pytest.raises(SpecError, match=message):
        service_from_dict({**GOOD, **change})


def test_unknown_field_is_rejected():
    with pytest.raises(SpecError, match="unknown field"):
        service_from_dict({**GOOD, "replicaz": 3})


def test_platform_validation():
    p = platform_from_dict({"prefix": "sda"})
    assert p.base == "sda-dev" and p.compact == "sdadev"
    with pytest.raises(SpecError, match="prefix"):
        platform_from_dict({"prefix": "Way-Too-Long"})
    with pytest.raises(SpecError, match="Entra object ID"):
        platform_from_dict({"prefix": "sda", "aks": {"admin_group_object_ids": ["not-a-guid"]}})

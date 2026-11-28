import json

import pytest

from scripts.import_codex_auth import update_config


def test_update_config_stores_codex_json_and_selects_codex_provider():
    config = {"BOT_TOKEN": "kept-secret", "AI_PROVIDER": "mock", "CODEX_AUTH_JSON": ""}
    auth = {"tokens": {"access_token": "private"}}

    updated = update_config(config, json.dumps(auth))

    assert updated["BOT_TOKEN"] == "kept-secret"
    assert updated["AI_PROVIDER"] == "codex"
    assert json.loads(updated["CODEX_AUTH_JSON"]) == auth


@pytest.mark.parametrize("auth_json", ["[]", "null", "not-json"])
def test_update_config_rejects_non_object_or_invalid_auth(auth_json):
    with pytest.raises(ValueError, match="JSON object"):
        update_config({}, auth_json)

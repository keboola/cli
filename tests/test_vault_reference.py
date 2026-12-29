"""A ``#`` value that is exactly one Vault reference is not a plaintext secret (#1065).

The other direction matters more: anything that is not one whole reference --
a real secret, a mixture, a config variable -- stays a plaintext secret.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from keboola_agent_cli.services._config_sink import _masked
from keboola_agent_cli.services._drift_tree import MASK_PLACEHOLDER, mask_plaintext_secrets
from keboola_agent_cli.services._encryption import (
    encrypt_secrets_in_config,
    find_plaintext_secret_keys,
)
from keboola_agent_cli.services._sync_validate import plaintext_secret_keys
from keboola_agent_cli.services.change_service import secret_paths
from keboola_agent_cli.sync.secrets import is_vault_reference, plaintext_secret_values

REFERENCE = "{{ vault.db-pass_1 }}"

PLAINTEXT = [
    "hunter2",
    "user:{{ vault.x }}",
    "{{ vault.x }}@host",
    "{{ vault.x }}{{ vault.y }}",
    "{{ vault.x }}\n",
    "\n{{ vault.x }}",
    " {{ vault.x }}",
    "{{ vault.x }} ",
    "hunter2\n{{ vault.x }}",
    "{{ vault.x }}\nhunter2",
    "{{\tvault.x }}",
    "{{{ vault.x }}}",
    "{ vault.x }",
    "{{ vault. }}",
    "{{ vault }}",
    "{{ vault.x y }}",
    "{{ vault.p4ss!w0rd }}",
    "{{ vault.hesloé }}",
    "{{ vault.a.b }}",
    "{{ vault.1x }}",
    "{{ Vault.x }}",
    "{{ xvault.x }}",
    "{{ some_variable }}",
]


@pytest.mark.parametrize("value", [REFERENCE, "{{vault.x}}", "{{   vault.X9   }}"])
def test_one_whole_reference(value: str) -> None:
    assert is_vault_reference(value)


@pytest.mark.parametrize("value", [*PLAINTEXT, "", 1, None, ["{{ vault.x }}"]])
def test_anything_else_is_not_a_reference(value: Any) -> None:
    assert not is_vault_reference(value)


@pytest.mark.parametrize("value", PLAINTEXT)
def test_anything_else_stays_a_plaintext_secret(value: str, tmp_path: Path) -> None:
    data = {"parameters": {"#p": value}}
    assert plaintext_secret_keys(data) == ["parameters.#p"]
    assert secret_paths(data) == ["parameters.#p"]
    assert find_plaintext_secret_keys(data) == ["#parameters.#p"]
    assert _masked(data) == {"parameters": {"#p": "***"}}
    path = tmp_path / "_config.yml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert plaintext_secret_values(tmp_path) == {value}
    mask_plaintext_secrets(tmp_path, tmp_path)
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["parameters"]["#p"] == MASK_PLACEHOLDER


def test_a_reference_is_never_reported_masked_or_collected(tmp_path: Path) -> None:
    data = {
        "parameters": {"#p": REFERENCE},
        "values": [{"name": "#v", "value": REFERENCE}],
    }
    assert plaintext_secret_keys(data) == []
    assert secret_paths(data) == []
    assert find_plaintext_secret_keys(data) == []
    assert _masked(data) == data
    path = tmp_path / "_config.yml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    before = path.read_bytes()
    assert plaintext_secret_values(tmp_path) == frozenset()
    assert mask_plaintext_secrets(tmp_path, tmp_path) == []
    assert path.read_bytes() == before


def test_a_reference_is_never_sent_to_the_encryption_api() -> None:
    client = MagicMock()
    client.encrypt_values.side_effect = lambda *, project_id, component_id, data: {
        k: f"KBC::ProjectSecure::{v}" for k, v in data.items()
    }
    config = {"parameters": {"#a": REFERENCE, "#b": "hunter2", "#c": f"x{REFERENCE}"}}

    encrypt_secrets_in_config(client, 258, "c", config)

    assert set(client.encrypt_values.call_args.kwargs["data"]) == {
        "#parameters.#b",
        "#parameters.#c",
    }
    assert config["parameters"]["#a"] == REFERENCE
    assert config["parameters"]["#b"].startswith("KBC::")

    client.encrypt_values.reset_mock()
    encrypt_secrets_in_config(client, 258, "c", {"parameters": {"#a": REFERENCE}})
    client.encrypt_values.assert_not_called()


def test_an_unparsable_file_masks_secrets_but_not_references(tmp_path: Path) -> None:
    (tmp_path / "_config.yml").write_text(
        'parameters:\n  "#a": "{{ vault.x }}"\n  "#b": hunter2\n broken: [\n', encoding="utf-8"
    )
    assert plaintext_secret_values(tmp_path) == {"hunter2"}

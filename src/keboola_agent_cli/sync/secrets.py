"""Encrypted value detection for Keboola configurations.

Keboola stores secrets as encrypted markers (e.g.
``KBC::ProjectSecure::...``).  This module provides helpers to detect
such values and locate them inside arbitrarily nested configuration dicts.

Detection is deliberately *inclusive*: this is a detector, not an
authorization gate.  A marker that goes unrecognised is read as plaintext
and stops being redacted from diffs, so under-inclusion is the bug and
over-inclusion is harmless.  (The fail-closed whitelist that decides which
ciphertext kbagent will *write* is a separate, deliberately narrow one --
``ENCRYPTED_PASSWORD_PREFIXES`` in ``services/data_app_service.py``.)
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

# Source of truth for the cipher families: the platform's own registry,
# keboola/keboola-operator ``internal/encryptor/wrapper/registry.go`` (mirrored
# by the wrappers in keboola/object-encryptor), plus
# https://developers.keboola.com/overview/encryption/.
#
# Every scope exists once per cloud. The AWS/KMS form carries no suffix, Azure
# Key Vault appends ``KV`` and Google KMS appends ``GKMS`` -- so one scope is
# three prefixes: ``KBC::ProjectSecure::``, ``KBC::ProjectSecureKV::``,
# ``KBC::ProjectSecureGKMS::``. Listing only the AWS forms (as this module did
# until 0.86.0) made every GCP/Azure ciphertext read as plaintext here -- see
# issue #612, and #607 for the same defect in the data-app write path.
_CIPHER_SCOPES: tuple[str, ...] = (
    "Secure",
    "ComponentSecure",
    "ConfigSecure",
    "ProjectSecure",
    "ProjectWideSecure",
    "BranchTypeSecure",
    "BranchTypeConfigSecure",
    "ProjectWideBranchTypeSecure",
)

_CIPHER_CLOUD_SUFFIXES: tuple[str, ...] = ("", "KV", "GKMS")

# Pre-2019 ciphers. Note the ``==`` terminator -- these are not ``::``-delimited
# and have no per-cloud variants.
_LEGACY_CIPHER_PREFIXES: tuple[str, ...] = (
    "KBC::Encrypted==",
    "KBC::ComponentEncrypted==",
    "KBC::ComponentProjectEncrypted==",
)

ENCRYPTED_PREFIXES: tuple[str, ...] = (
    tuple(
        f"KBC::{scope}{suffix}::" for scope in _CIPHER_SCOPES for suffix in _CIPHER_CLOUD_SUFFIXES
    )
    + _LEGACY_CIPHER_PREFIXES
)


def is_encrypted_value(value: Any) -> bool:
    """Return ``True`` if *value* is a Keboola encrypted marker string."""
    if not isinstance(value, str):
        return False
    return any(value.startswith(prefix) for prefix in ENCRYPTED_PREFIXES)


# One reference to a Vault variable and nothing else. Sources (2026-12):
# - keboola/vault ``CreateVariablePayload``: a key is ``[a-zA-Z][a-zA-Z0-9_-]*``.
# - keboola/configuration-variables-resolver ``RegexRenderer``: renders
#   ``{{\s*vault.KEY\s*}}`` in the JSON text, where a tab or a newline is an
#   escape sequence, so of all white space only a space works.
# - keboola/object-encryptor ``RegexHelper::matchesVariable``: the encryptor and
#   the decryptor leave a ``#`` value alone only when ALL of it is one placeholder.
#   "text {{ vault.x }}" is encrypted like any other text, so here too it counts
#   as plaintext.
_VAULT_REFERENCE = re.compile(r"\{\{ *vault\.[a-zA-Z][a-zA-Z0-9_-]* *\}\}")


def is_vault_reference(value: Any) -> bool:
    """Return ``True`` if *value* is exactly one ``{{ vault.KEY }}`` reference.

    Such a value names a Keboola Vault variable and holds no secret: it is
    never encrypted, masked or reported as plaintext. Deliberately strict --
    unlike :func:`is_encrypted_value`, over-inclusion here would let a real
    secret through. ``fullmatch``: not even a trailing newline is accepted.
    """
    return isinstance(value, str) and _VAULT_REFERENCE.fullmatch(value) is not None


def is_secret_key(key: str) -> bool:
    """Return ``True`` if *key* indicates an encrypted field.

    By Keboola convention, encrypted parameter keys start with ``#``.
    """
    return key.startswith("#")


def find_encrypted_paths(obj: Any, prefix: str = "") -> list[str]:
    """Walk *obj* recursively and return dot-separated paths of all encrypted values.

    Both *encrypted marker values* and *secret keys* (starting with ``#``)
    are reported.

    Examples::

        >>> find_encrypted_paths({"#token": "KBC::ProjectSecure::abc"})
        ['#token']
        >>> find_encrypted_paths({"a": {"#key": "val"}})
        ['a.#key']
    """
    paths: list[str] = []

    if isinstance(obj, dict):
        for key, value in obj.items():
            current = f"{prefix}.{key}" if prefix else key
            if is_secret_key(key) or is_encrypted_value(value):
                paths.append(current)
            else:
                paths.extend(find_encrypted_paths(value, prefix=current))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            current = f"{prefix}[{idx}]"
            paths.extend(find_encrypted_paths(item, prefix=current))

    return paths


# A plaintext value shorter than this is not masked in text: a one- or
# two-letter "secret" would mask unrelated words of a plan.
MIN_MASKED_LENGTH = 4
# `"#key": value` on one line, for a _config.yml that is not valid YAML.
_RAW_SECRET_LINE = re.compile(r"""^\s*-?\s*['"]?#[^'":]+['"]?\s*:\s*(?P<value>.+?)\s*$""")


def _plaintext_values(node: Any, under_secret: bool, found: set[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            _plaintext_values(value, under_secret or is_secret_key(str(key)), found)
    elif isinstance(node, list):
        for item in node:
            _plaintext_values(item, under_secret, found)
    elif (
        under_secret
        and node is not None
        and not is_encrypted_value(node)
        and not is_vault_reference(node)
    ):
        text = str(node)
        if len(text) >= MIN_MASKED_LENGTH:
            found.add(text)


def plaintext_secret_values(root: Path) -> frozenset[str]:
    """Every plaintext value under a ``#`` key in the ``_config.yml`` files below *root*.

    Used to mask text that leaves the machine (a pull request body, a plan
    comment): defense in depth, the renderers already print key paths only.
    A file that is not valid YAML is scanned line by line instead.
    """
    found: set[str] = set()
    for path in root.rglob("_config.yml"):
        if ".keboola" in path.relative_to(root).parts:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        try:
            _plaintext_values(yaml.safe_load(text), False, found)
        except yaml.YAMLError:
            for line in text.splitlines():
                match = _RAW_SECRET_LINE.match(line)
                value = match.group("value").strip("'\"") if match else ""
                if (
                    len(value) >= MIN_MASKED_LENGTH
                    and not is_encrypted_value(value)
                    and not is_vault_reference(value)
                ):
                    found.add(value)
    return frozenset(found)


def mask_secret_values(text: str, values: frozenset[str]) -> str:
    """*text* with every value of *values* replaced by ``***`` (longest first)."""
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, "***")
    return text

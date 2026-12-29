"""Generated boundary cases plus minimized, exclusively synthetic regression inputs."""

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from keboola_agent_cli.services import _sync_credentials as c
from keboola_agent_cli.services._encryption import collect_secrets
from keboola_agent_cli.services.change_service import secret_paths

examples = settings(max_examples=64, deadline=None, derandomize=True)
markers = st.text(alphabet="abc012XYZ", min_size=1, max_size=30).map(
    lambda s: "public-fixture-" + s
)
nested = st.lists(st.booleans(), max_size=9)
file = "main/test/_config.yml"


def wrap(data: Any, levels: list[bool]) -> Any:
    for array in levels:
        data = [data] if array else {"parent": data}
    return {"parameters": data}


@examples
@given(
    markers,
    nested,
    st.sampled_from(["password", "api_token", "privateKey", "clientSecret"]),
    st.sampled_from(["plain", "list", "map", "duplicate", "anchor", "merge", "override"]),
)
def test_planted(marker: str, levels: list[bool], key: str, shape: str) -> None:
    body: Any = {key: marker}
    if shape in ("list", "map"):
        body = {"name": key, "value": marker}
        if shape == "list":
            body = [body]
    if shape == "anchor":
        body = [body, body]
    text = yaml.safe_dump(wrap(body, levels))
    if shape == "duplicate":
        text = f"{key}: {marker}\n{key}: null\n"
    if shape in ("merge", "override"):
        text = f"parameters:\n  <<: {{{key}: {marker}}}\n"
        if shape == "override":
            text += f"  {key}: null\n"
    results = []
    for separator in ["/", "\\"]:
        assert c.tracked(Path(file.replace("/", separator)))
        for newline in ["\n", "\r\n"]:
            paths = c.paths_for(
                file.replace("/", separator), text.replace("\n", newline).encode(), set()
            )
            assert paths and marker not in str(paths)
            results.append(paths)
    assert all(r == results[0] for r in results)


@examples
@given(markers, nested, st.booleans(), st.sampled_from(["literal", "vault", "encrypted"]))
def test_encryption_contract(marker: str, levels: list[bool], row: bool, kind: str) -> None:
    value = {
        "literal": marker,
        "vault": "{{ vault.EXAMPLE }}",
        "encrypted": "KBC::Test::Synthetic",
    }[kind]
    body = wrap([{"name": "#pin", "value": value}] if row else {"#pin": value}, levels)
    collected: dict[str, str] = {}
    collect_secrets(body, "", collected)
    found = c.paths_for(file, json.dumps(body).encode(), set(), drift=True)
    assert bool(found) == bool(collected) == bool(secret_paths(body)) == (kind == "literal")
    assert marker not in str(found)


@examples
@given(
    markers,
    st.sampled_from(["py", "sql", "r", "js", "ts", "sh", "ipynb", "jl", "scala"]),
    st.sampled_from(
        ["password = '{}'", "Authorization: Bearer {}", "postgres://user:{}@example.invalid/db"]
    ),
    st.booleans(),
)
def test_code_approval_and_unchanged(
    marker: str, suffix: str, template: str, windows: bool
) -> None:
    name = "main/test/script." + suffix
    raw = (template.format(marker) + "\n").encode()
    checkout = raw.replace(b"\n", b"\r\n") if windows else raw
    digest = hashlib.sha256(raw).hexdigest()
    approved = {(name, "/code", digest)}
    assert c.paths_for(name, checkout, set()) == ["/code"]
    assert not c.paths_for(name, checkout, approved)
    assert c.paths_for(name, raw + b" ", approved)
    assert c.paths_for(name + "x", raw, approved)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        p = root / name
        p.parent.mkdir(parents=True)
        p.write_bytes(checkout)
        result = c.assess(root, "main", c.Baseline(root, {name: digest}))
        assert not result.errors and result.warnings and marker not in str(result)


@settings(max_examples=16, deadline=None, derandomize=True)
@given(st.booleans(), st.booleans(), st.integers(1, 4))
def test_generated_links(outside: bool, modified: bool, depth: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "tree"
        link = root / "main" / Path(*(["cfg"] * depth)) / "transform.py"
        link.parent.mkdir(parents=True)
        target = (Path(tmp) if outside else root) / "shared.py"
        raw = b"print(1)"
        target.write_bytes(raw)
        relative = os.path.relpath(target, link.parent)
        try:
            link.symlink_to(relative)
        except OSError:
            pytest.skip("symlink support required")
        base = c.Baseline(root, git=True)

        def blob(data: bytes) -> str:
            return hashlib.sha1(
                b"blob " + str(len(data)).encode() + b"\0" + data, usedforsecurity=False
            ).hexdigest()

        base.links[link.relative_to(root).as_posix()] = blob(os.fsencode(relative))
        base.hashes["shared.py"] = blob(raw)
        if modified:
            target.write_bytes(b"password='public-example'")
        result = c.assess(root, "main", base)
        assert bool(result.errors) == (outside or modified)
        assert "public-example" not in str(result)


@pytest.mark.parametrize(
    "text,unsafe",
    [
        ("name: '#password'\nvalue: public-example", True),
        ("parameters: {<<: {'#pin': 123}, '#pin': '{{ vault.PIN }}'}", True),
        ("items: [{name: '#pin', value: 123}]", True),
        ("x: &x {a: 1}\ny: {<<: *x, a: 2}", False),
        ("x: &x {v: public}\ny: *x", False),
        ("a: 1\na: 2", True),
        ("text: The API uses Bearer authentication.", False),
        ("path: exports/2024-12-01-customer_orders.csv", False),
        ("id: in.c-2024-01-sales_data_export.orders", False),
        ("endpoint: postgres://user:public-example@example.invalid/db", True),
        ("header: Bearer public-example", True),
        ("text: 901-55555-" + "SyntheticTestOnly" * 2, True),
        ("text: -----BEGIN PRIVATE KEY-----", True),
        ("uri: server=local;pwd=public-example", True),
        ("text: kbc_at_" + "synthetic" * 4, True),
        ("text: kbc_rt_" + "synthetic" * 4, True),
        ("row: [{name: '#pin', value: '{{ vault.PIN }}'}]", False),
    ],
)
def test_regression_corpus(text: str, unsafe: bool) -> None:
    result = c.paths_for(file, text.encode(), set(), drift=True)
    assert bool(result) == unsafe
    assert "public-example" not in str(result)


@examples
@given(markers)
def test_exact_approval_path(marker: str) -> None:
    raw = yaml.safe_dump({"password": marker}).encode()
    approval = {(file, "/password", hashlib.sha256(raw).hexdigest())}
    assert not c.paths_for(file, raw, approval)
    assert c.paths_for(file.replace("/", "\\"), raw, approval) == ["/password"]


@pytest.mark.parametrize(
    "literal",
    [
        "basic YWJjOjEyMw==",
        "Basic Zjpw",
        "https://hooks.slack.com/services/TESTA/TESTB/public-test-marker",
    ],
)
def test_http_literal(literal: str) -> None:
    raw = f'headers = {{"Authorization": "{literal}"}}'.encode()
    assert c.paths_for("main/test/job.py", raw, set(), drift=True) == ["/code"]
    assert c.paths_for(file, yaml.safe_dump({"Authorization": literal}).encode(), set()) == [
        "/Authorization"
    ]
    assert not c.paths_for(file, b"description: Basic authentication", set())


@pytest.mark.parametrize("heading", ["Basic Overview", "Basic Orders", "Basic Operations"])
def test_http_literal_prose(heading: str) -> None:
    assert not c.paths_for("main/test/job.sql", f"-- {heading}".encode(), set(), drift=True)


@pytest.mark.parametrize("route", ["triggers", "workflows"])
def test_http_literal_workflows(route: str) -> None:
    raw = f"endpoint: https://hooks.slack.com/{route}/TESTA/TESTB/public-test-marker".encode()
    assert c.paths_for(file, raw, set(), drift=True) == ["/endpoint"]


@pytest.mark.parametrize("pair", [b"fixture:p\xe4ss", b"fixture:synthetic\n"])
def test_http_literal_encoding(pair: bytes) -> None:
    import base64

    literal = "Basic " + base64.b64encode(pair).decode()
    raw = f'AUTH = "{literal}"'.encode()
    assert c.paths_for("main/test/job.py", raw, set(), drift=True) == ["/code"]
    config = yaml.safe_dump({"headers": [{"key": "Authorization", "value": literal}]}).encode()
    assert c.paths_for(file, config, set(), drift=True) == ["/headers/0/value"]

"""Unit tests for the deployed-E2E harness's --resolve pin.

The R19 lesson: from a host that is *also* on the tailnet, the system resolver
returns the tailnet address, so an unpinned request never leaves the tunnel.
`_install_resolve_override` must pin only the named HOST:PORT and leave every
other lookup untouched. These tests drive the real function and restore the
process resolver afterward so they do not leak into other tests.
"""

from __future__ import annotations

import importlib.util
import pathlib
import socket
from types import ModuleType

import pytest

_SCRIPT = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "e2e_deployed.py"


def _load_harness() -> ModuleType:
    spec = importlib.util.spec_from_file_location("e2e_deployed", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def restore_getaddrinfo():
    original = socket.getaddrinfo
    yield
    socket.getaddrinfo = original


def test_resolve_pins_the_named_host_and_port(restore_getaddrinfo):
    harness = _load_harness()
    harness._install_resolve_override("bridge.example.test:8443:203.0.113.9")

    resolved = {info[4][0] for info in socket.getaddrinfo("bridge.example.test", 8443)}
    assert resolved == {"203.0.113.9"}


def test_resolve_leaves_other_hosts_alone(restore_getaddrinfo):
    harness = _load_harness()
    harness._install_resolve_override("bridge.example.test:8443:203.0.113.9")

    # A different host must still hit the real resolver (localhost is stable).
    resolved = {info[4][0] for info in socket.getaddrinfo("localhost", 80)}
    assert "203.0.113.9" not in resolved


def test_resolve_is_scoped_to_the_port(restore_getaddrinfo):
    harness = _load_harness()
    harness._install_resolve_override("bridge.example.test:8443:203.0.113.9")

    # Same host, different port: must NOT be pinned, so it falls through to the
    # real resolver, which cannot resolve this made-up host.
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("bridge.example.test", 443)


def test_resolve_rejects_malformed_spec():
    harness = _load_harness()
    with pytest.raises(SystemExit):
        harness._install_resolve_override("not-a-spec")

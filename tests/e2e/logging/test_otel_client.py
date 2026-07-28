"""Tests for the Jaeger read-back client's query construction.

No `e2e` marker: this exercises harness plumbing (which service and tag the trace
read-back asks Jaeger for), not a product feature, so it runs without a proxy.
The trace-completeness behavior itself lives in test_otel_trace_e2e.py.

The service name is the interesting part. Jaeger's query API filters by
service.name, so if the client asks for a service the proxy under test does not
export as, every read-back returns zero traces - which reads as "the span never
arrived" rather than "we asked the wrong question". The stage cluster runs two
gateways exporting under different names into one Jaeger, so this has to follow
the deployment instead of being pinned in code.
"""

from __future__ import annotations

import importlib
import json
from types import ModuleType

import pytest
from pydantic import BaseModel

import e2e_config
import otel_client
from e2e_http import URL, Result, Success
from otel_client import CALL_ID_TAG, JaegerTracesPage, OtelReader


class _TracesQueryView(BaseModel):
    """The query fields this test asserts on.

    Re-validating the request model through this keeps the assertions typed:
    ``model_dump()`` alone hands back ``Any`` values, which the suite's
    zero-error basedpyright gate rejects.
    """

    service: str
    tags: str


class SpyGetter:
    """Records the one request OtelReader makes and returns an empty traces page.

    Injected as OtelReader's `get_fn` (dependency injection, not a monkeypatch of
    the module under test), so the assertions see exactly what would go on the
    wire without needing a Jaeger.
    """

    def __init__(self) -> None:
        self.urls: list[str] = []
        self.params: list[BaseModel] = []

    def __call__(
        self,
        url: URL,
        *,
        headers: BaseModel,
        params: BaseModel,
        response_type: type[JaegerTracesPage],
        timeout: float,
    ) -> Result[JaegerTracesPage]:
        self.urls.append(str(url))
        self.params.append(params)
        return Success(status_code=200, data=response_type.model_validate({"data": []}))


def _query(spy: SpyGetter) -> _TracesQueryView:
    return _TracesQueryView.model_validate(spy.params[0], from_attributes=True)


def _reload(module: ModuleType) -> ModuleType:
    """importlib.reload is typed as returning Any, so pin it back to ModuleType."""
    reloaded: ModuleType = importlib.reload(module)
    return reloaded


class TestOtelReaderQuery:
    def test_queries_the_configured_service_name(self) -> None:
        """The queried service comes from config, wired through to the request."""
        spy = SpyGetter()

        OtelReader(query_url="http://jaeger:16686", get_fn=spy).traces_for_call("call-abc")

        assert len(spy.params) == 1
        assert _query(spy).service == e2e_config.OTEL_SERVICE_NAME

    def test_service_name_follows_the_env_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """E2E_OTEL_SERVICE_NAME drives the queried service.

        This is the case that fails if JAEGER_SERVICE goes back to a hardcoded
        "litellm". The stage cluster's litellm-rust gateway exports as
        `litellm-rust` into the same Jaeger as the standard gateway, so without the
        override the Rust suite would query the other stack's service and read back
        nothing. The env var is read at import time, so the modules are reloaded to
        re-evaluate it (monkeypatch is on os.environ, not on the code under test).
        """
        monkeypatch.setenv("E2E_OTEL_SERVICE_NAME", "litellm-rust")
        try:
            # reload mutates the module in place, so the already-imported typed
            # references below see the new value.
            _reload(e2e_config)
            _reload(otel_client)

            assert otel_client.JAEGER_SERVICE == "litellm-rust"

            spy = SpyGetter()
            otel_client.OtelReader(
                query_url="http://jaeger:16686", get_fn=spy
            ).traces_for_call("c1")
            assert _query(spy).service == "litellm-rust"
        finally:
            monkeypatch.delenv("E2E_OTEL_SERVICE_NAME", raising=False)
            _reload(e2e_config)
            _reload(otel_client)

    def test_defaults_to_the_compose_stack_service(self) -> None:
        """With no override the default matches the docker-compose proxy's name."""
        assert e2e_config.OTEL_SERVICE_NAME == "litellm"

    def test_filters_by_the_call_id_tag(self) -> None:
        """Read-back is scoped to one request, so unrelated traffic can't satisfy it."""
        spy = SpyGetter()

        OtelReader(query_url="http://jaeger:16686", get_fn=spy).traces_for_call("call-xyz")

        assert json.loads(_query(spy).tags) == {CALL_ID_TAG: "call-xyz"}

    def test_hits_the_jaeger_traces_endpoint(self) -> None:
        """The read-back goes to the query API's /api/traces under the configured url."""
        spy = SpyGetter()

        OtelReader(query_url="http://jaeger:16686", get_fn=spy).traces_for_call("c")

        assert spy.urls == ["http://jaeger:16686/api/traces"]

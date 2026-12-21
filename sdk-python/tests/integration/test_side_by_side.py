"""A production client and a sandbox client in one process do not mix."""

import respx

from tests.conftest import BASE, fixture
from tradesmart import SANDBOX_BASE_URL, ClientConfig, TradeSmart


@respx.mock
def test_production_and_sandbox_clients_side_by_side() -> None:
    prod = respx.post(f"{BASE}/UserDetails").respond(200, json=fixture("user_details_success"))
    sand = respx.post(f"{SANDBOX_BASE_URL}/UserDetails").respond(
        200, json=fixture("user_details_success")
    )
    with (
        TradeSmart("PRODID1", access_token="production-token-1") as production,
        TradeSmart(
            "SANDID1",
            access_token="sandbox-token-1",
            config=ClientConfig(environment="sandbox"),
        ) as sandbox,
    ):
        production.profile()
        sandbox.profile()
        assert production.environment == "production"
        assert sandbox.environment == "sandbox"
    assert prod.call_count == 1 and sand.call_count == 1
    assert str(prod.calls.last.request.url).startswith(BASE)
    assert str(sand.calls.last.request.url).startswith(SANDBOX_BASE_URL)
    assert prod.calls.last.request.headers["Authorization"] == "Bearer production-token-1"
    assert sand.calls.last.request.headers["Authorization"] == "Bearer sandbox-token-1"
    assert prod.calls.last.request.content == b'jData={"uid":"PRODID1"}'
    assert sand.calls.last.request.content == b'jData={"uid":"SANDID1"}'

import json

import httpx
import pytest

from apps.incident_tui.client import IncidentAPI, ReadError, compose_origin, loopback_origin
from apps.incident_tui.fixture import fixture_id


def response(payload, status=200):
    return httpx.Response(status, stream=httpx.ByteStream(json.dumps(payload).encode()))


@pytest.mark.parametrize(
    "origin",
    [
        "https://127.0.0.1:8010",
        "http://example.test",
        "http://127.0.0.1:0",
        "http://127.0.0.1@not-local.test",
        "http://account@localhost",
        "http://localhost/incidents",
        "http://localhost/?",
        "http://localhost/#",
        "http://localhost\n:8010",
        "http://localhost:port",
    ],
)
def test_origin_only_accepts_a_plain_loopback_http_service(origin):
    with pytest.raises(ValueError):
        loopback_origin(origin)


def test_compose_port_defaults_to_published_loopback():
    assert compose_origin(None) == "http://127.0.0.1:8010"
    assert compose_origin("") == "http://127.0.0.1:8010"
    assert compose_origin("57075") == "http://127.0.0.1:57075"


@pytest.mark.parametrize("port", ["0", "99999", "127.0.0.1:8010", "８０１０"])
def test_compose_port_rejects_invalid_values(port):
    with pytest.raises(ValueError, match="SPAS_LOCAL_PORT"):
        compose_origin(port)


async def test_live_transport_only_gets_known_paths_and_tolerates_missing_audit():
    selected = fixture_id(4)
    requests = []

    def serve(request):
        requests.append(request)
        return {
            "/incidents": response([{"incident_id": selected}]),
            f"/incidents/{selected}": response({"incident_id": selected, "status": "new"}),
            f"/incidents/{selected}/audit": response({"raw_error": "secret"}, 503),
        }[request.url.path]

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        api = IncidentAPI(client, "http://localhost:8010/")
        (item,) = await api.incidents()
        detail = await api.detail(item.id)
        assert not detail.has_audit
        with pytest.raises(ReadError, match="ID"):
            await api.detail("../../process")

    assert loopback_origin("http://localhost") == "http://127.0.0.1:80"
    assert dict(requests[0].url.params) == {"limit": "100"}
    assert [(item.method, item.url.host, item.url.path, item.content) for item in requests] == [
        ("GET", "127.0.0.1", "/incidents", b""),
        ("GET", "127.0.0.1", f"/incidents/{selected}", b""),
        ("GET", "127.0.0.1", f"/incidents/{selected}/audit", b""),
    ]


async def test_redirect_is_never_followed():
    requests = []

    def serve(request):
        requests.append(request.url)
        return httpx.Response(302, headers={"Location": "http://example.test"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        with pytest.raises(ReadError, match="HTTP"):
            await IncidentAPI(client, "http://127.0.0.1:8010").incidents()
    assert len(requests) == 1 and requests[0].host == "127.0.0.1"


async def test_empty_list_is_distinct_from_malformed_response():
    responses = iter([response([]), response({"raw_error": "secret"})])
    transport = httpx.MockTransport(lambda request: next(responses))
    async with httpx.AsyncClient(transport=transport) as client:
        api = IncidentAPI(client, "http://127.0.0.1:8010")
        assert await api.incidents() == ()
        with pytest.raises(ReadError, match="формат") as error:
            await api.incidents()
    assert "secret" not in str(error.value)

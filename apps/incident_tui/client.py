"""Loopback-only transport for the incident list and selected incident."""

import asyncio
import json
from urllib.parse import urlsplit

import httpx

from .model import SchemaError, identifier, incident_detail, incident_list

DEFAULT_ORIGIN = "http://127.0.0.1:8010"
LIST_LIMIT = 100
RESPONSE_LIMIT = 4 * 1024 * 1024
TIMEOUT = 3.0


def compose_origin(port):
    if not port:
        return DEFAULT_ORIGIN
    if not (port.isascii() and port.isdecimal() and len(port) <= 5 and 1 <= int(port) <= 65535):
        raise ValueError("SPAS_LOCAL_PORT должен быть номером порта от 1 до 65535")
    return f"http://127.0.0.1:{int(port)}"


def loopback_origin(value):
    error = "Укажите HTTP-адрес 127.0.0.1 или localhost с портом СПАС"
    if any(ord(char) < 33 or ord(char) > 126 for char in value):
        raise ValueError(error)
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise ValueError(error) from None
    if (
        url.scheme != "http"
        or url.hostname not in {"127.0.0.1", "localhost"}
        or url.username is not None
        or url.password is not None
        or url.path not in ("", "/")
        or "?" in value
        or "#" in value
        or port == 0
    ):
        raise ValueError(error)
    return f"http://127.0.0.1:{port if port is not None else 80}"


class ReadError(Exception):
    """Fixed UI feedback for a failed request."""


class IncidentAPI:
    def __init__(self, client, origin):
        self.client = client
        self.origin = loopback_origin(origin)

    async def _get(self, path, *, params=None):
        data = bytearray()
        try:
            async with (
                asyncio.timeout(TIMEOUT),
                self.client.stream(
                    "GET",
                    self.origin + path,
                    params=params,
                    follow_redirects=False,
                    headers={"Accept": "application/json", "Accept-Encoding": "identity"},
                ) as response,
            ):
                if response.status_code == 404:
                    raise ReadError("Раздел API недоступен (404)")
                if response.status_code != 200:
                    raise ReadError("СПАС вернул ошибку HTTP")
                if response.headers.get("content-encoding", "identity") != "identity":
                    raise ReadError("Формат ответа API не поддерживается")
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > RESPONSE_LIMIT:
                        raise ReadError("Ответ API слишком большой")
                    data.extend(chunk)
            return json.loads(data)
        except (httpx.TimeoutException, TimeoutError):
            raise ReadError("СПАС не ответил вовремя") from None
        except httpx.HTTPError:
            raise ReadError("Нет соединения со СПАС") from None
        except (ValueError, RecursionError):
            raise ReadError("Формат ответа API не поддерживается") from None

    async def incidents(self):
        raw = await self._get("/incidents", params={"limit": LIST_LIMIT})
        try:
            return incident_list(raw)
        except SchemaError:
            raise ReadError("Список инцидентов имеет неизвестный формат") from None

    async def detail(self, selected):
        selected = identifier(selected)
        if selected is None:
            raise ReadError("Некорректный ID инцидента")
        path = f"/incidents/{selected}"
        snapshot = await self._get(path)
        try:
            audit = await self._get(path + "/audit")
        except ReadError:
            audit = None
        try:
            return incident_detail(snapshot, audit, selected)
        except SchemaError:
            raise ReadError("Карточка инцидента имеет неизвестный формат") from None

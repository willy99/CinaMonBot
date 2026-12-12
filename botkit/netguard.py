"""
Захист від SSRF: бот ходить за посиланнями користувачів, тож без перевірки будь-хто міг би змусити його
звернутися до localhost (адмінка, інші сервіси на машині), локальної мережі чи метаданих хмари
(169.254.169.254) і побачити шматок відповіді в назві/ціні «товару».

Дозволені лише http(s) і хости, ВСІ адреси яких публічні (ipaddress.is_global). Перевірка йде на кожен
запит: httpx — event hook (зокрема кожен крок редиректу), Playwright — route на кожен запит сторінки.

DNS не відповів (немає мережі, DNS лежить) — HostUnresolved: це мережевий збій, а не «внутрішня адреса»
(ForbiddenTarget вважається постійною помилкою — 20.10 через нічний обрив інтернету позиції ставали ERROR).
Такий результат не кешуємо: щойно мережа повернеться, наступна перевірка резолвить наново.

DNS rebinding (ім'я спершу резолвиться в публічну адресу, а при з'єднанні — у 127.0.0.1): перевірка в hook'у
і з'єднання резолвлять незалежно, тож hook сам по собі не захищає. Тому клієнти, що ходять за посиланнями
користувачів, мають використовувати pinned_transport(): транспорт сам резолвить хост, перевіряє КОЖНУ адресу
і з'єднується саме з перевіреною (TLS SNI і Host лишаються оригінальними). Playwright так не вміє —
для нього лишається route-перевірка плюс егрес-фаєрвол на машині.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from urllib.parse import urlparse

ALLOWED_SCHEMES = ("http", "https")
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".arpa")
_CACHE_TTL = 300.0
_cache: dict[str, tuple[float, bool]] = {}


class ForbiddenTarget(Exception):
    """URL веде на внутрішню / приватну адресу."""


class HostUnresolved(OSError):
    """DNS не відповів для хоста — мережевий збій (тимчасовий), а не заборонена адреса."""


def _ip_public(raw: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def host_is_public(host: str) -> bool:
    host = (host or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        return False
    try:
        ipaddress.ip_address(host.strip("[]"))
        return _ip_public(host.strip("[]"))
    except ValueError:
        pass
    cached = _cache.get(host)
    now = time.monotonic()
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1]
    try:
        addrs = await _resolve(host)
    except UnicodeError:
        ok = False                       # некоректне ім'я хоста — не пускаємо
    except OSError as e:                 # socket.gaierror тощо: DNS не відповів — без кешу
        raise HostUnresolved(host) from e
    else:
        ok = bool(addrs) and all(_ip_public(a) for a in addrs)
    _cache[host] = (now, ok)
    return ok


async def _resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def public_addresses(host: str) -> list[str]:
    """Свіжий резолв (без кешу) для з'єднання: усі адреси мають бути публічні, інакше ForbiddenTarget."""
    host = (host or "").strip().lower().rstrip(".").strip("[]")
    if not host or host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        raise ForbiddenTarget(host)
    try:
        ipaddress.ip_address(host)
        addrs = [host]
    except ValueError:
        try:
            addrs = await _resolve(host)
        except UnicodeError:
            raise ForbiddenTarget(host) from None
        except OSError as e:
            raise HostUnresolved(host) from e
    if not addrs or not all(_ip_public(a) for a in addrs):
        raise ForbiddenTarget(host)
    return list(dict.fromkeys(addrs))


def pinned_backend():
    """httpcore-бекенд, що з'єднується лише з щойно перевіреними публічними адресами."""
    import httpcore

    class _PinnedBackend(httpcore.AsyncNetworkBackend):
        def __init__(self) -> None:
            self._inner = httpcore.AnyIOBackend()

        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            last: Exception | None = None
            for ip in await public_addresses(host):
                try:
                    return await self._inner.connect_tcp(ip, port, timeout=timeout, local_address=local_address,
                                                         socket_options=socket_options)
                except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                    last = e
            raise last or httpcore.ConnectError(host)

        async def connect_unix_socket(self, path, timeout=None, socket_options=None):
            raise ForbiddenTarget(path)

        async def sleep(self, seconds: float) -> None:
            await self._inner.sleep(seconds)

    return _PinnedBackend()


def pinned_transport(**kwargs):
    """httpx.AsyncHTTPTransport із pinned_backend(). kwargs — як у AsyncHTTPTransport (http2, limits, verify…).
    Проксі не підтримуються: з проксі з'єднання йде до проксі, а не до цілі."""
    import httpx

    transport = httpx.AsyncHTTPTransport(**kwargs)
    transport._pool._network_backend = pinned_backend()
    return transport


async def check_url(url: str) -> None:
    try:
        parsed = urlparse(url)
    except ValueError:
        raise ForbiddenTarget(url) from None
    if parsed.scheme not in ALLOWED_SCHEMES or not await host_is_public(parsed.hostname or ""):
        raise ForbiddenTarget(url)


async def httpx_request_hook(request) -> None:
    """httpx event_hooks["request"]: викликається на кожен запит, зокрема на кожен редирект."""
    await check_url(str(request.url))


def clear_cache() -> None:
    _cache.clear()

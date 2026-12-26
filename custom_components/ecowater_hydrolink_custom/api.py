"""Hydrolink HTTP calls. Never include raw server responses in errors."""

import asyncio
from urllib.parse import quote

from aiohttp import ClientError
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from .const import BASE_URLS, headers_for_region


class Unauthorized(Exception):
    """A bearer token was rejected."""


def device_path(device_id):
    """Keep the device identifier within one URL path segment."""
    if type(device_id) not in (str, int) or str(device_id).strip() in ("", ".", ".."):
        raise UpdateFailed("Invalid device identifier")
    return "/devices/" + quote(str(device_id), safe="")


async def request(session, region, path, *, token=None, login=None, wake=False):
    """Limit redirects, retries and time spent reading the response."""
    headers = headers_for_region(region)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    attempts = 1 if login is not None else 3
    for attempt in range(attempts):
        try:
            async with asyncio.timeout(20):
                async with session.request(
                    "POST" if login is not None else "GET",
                    BASE_URLS[region] + path,
                    headers=headers,
                    json=login,
                    allow_redirects=False,
                ) as response:
                    if response.status == 401:
                        if login is not None:
                            raise ConfigEntryAuthFailed("Hydrolink login rejected")
                        raise Unauthorized
                    if not 200 <= response.status < 300:
                        raise UpdateFailed(f"Hydrolink returned HTTP {response.status}")
                    if wake:
                        return None
                    data = await response.json()
                    if not isinstance(data, dict):
                        raise UpdateFailed("Invalid Hydrolink response")
                    return data
        except (ClientError, TimeoutError, ValueError):
            if attempt + 1 == attempts:
                raise UpdateFailed("Hydrolink request failed") from None
            await asyncio.sleep(2 * (attempt + 1))


async def authenticate(session, region, username, password):
    """Obtain a token without persisting it."""
    data = await request(
        session, region, "/auth/login", login={"email": username, "password": password}
    )
    token = data.get("access_token") or data.get("token")
    if not isinstance(token, str) or not token.strip() or not token.isprintable():
        raise UpdateFailed("Missing Hydrolink token")
    return token

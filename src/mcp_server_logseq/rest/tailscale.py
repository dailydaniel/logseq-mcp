"""The few Tailscale API calls `kvali` makes, through a Tailscale OAuth client.

All optional: without an OAuth client, `kvali pair` puts no key in the link.
`kvali pair` mints a one-time, pre-approved auth key with the app's tag;
`kvali devices revoke` removes the phone's node. The OAuth client's id and
secret come from the environment (`KVALI_TS_CLIENT_ID`,
`KVALI_TS_CLIENT_SECRET`), never from config. The client needs the
`auth_keys` and `devices:core` scopes (write) and must be allowed the app's tag.

Every answer is checked, status and fields; a failure is a TailscaleError whose
message says which call failed and why, never a secret.
"""

from __future__ import annotations

import ipaddress
import os
from typing import Any, Optional
from urllib.parse import quote

import httpx

API = "https://api.tailscale.com/api/v2"
ENV_CLIENT_ID = "KVALI_TS_CLIENT_ID"
ENV_CLIENT_SECRET = "KVALI_TS_CLIENT_SECRET"
DEFAULT_TAG = "tag:kvali-app"
TIMEOUT = 15.0
# Tests put an httpx.MockTransport here: no test reaches the network.
TRANSPORT: Optional[httpx.BaseTransport] = None


class TailscaleError(Exception):
    """A Tailscale API call failed; the message says which and why."""


def normalize_ip(value: str) -> Optional[str]:
    """An IPv4/IPv6 address in its canonical form, or None if it is not one."""
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def env_half_set() -> bool:
    """Exactly one of the two OAuth variables is set: a mistake, not a choice."""
    return bool(os.getenv(ENV_CLIENT_ID, "").strip()) != bool(
        os.getenv(ENV_CLIENT_SECRET, "").strip()
    )


def from_env() -> Optional["Tailscale"]:
    """A client for the OAuth client in the environment, or None if unset."""
    client_id = os.getenv(ENV_CLIENT_ID, "").strip()
    secret = os.getenv(ENV_CLIENT_SECRET, "").strip()
    if not client_id or not secret:
        return None
    return Tailscale(client_id, secret)


def _reason(response: httpx.Response) -> str:
    """Tailscale's own words for a failed call, on one short line."""
    text = ""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        for key in ("message", "error_description", "error"):
            if isinstance(body.get(key), str) and body[key].strip():
                text = body[key]
                break
    text = " ".join((text or response.reason_phrase or "").split())
    return text[:200]


class Tailscale:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = httpx.Client(
            base_url=API, timeout=TIMEOUT, transport=transport or TRANSPORT
        )
        self._access_token: Optional[str] = None

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "Tailscale":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- plumbing -----------------------------------------------------------

    def _call(
        self, what: str, method: str, path: str, hints: dict[int, str] | None = None,
        ok: tuple[int, ...] = (200,), **kwargs: Any,
    ) -> httpx.Response:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise TailscaleError(f"{what}: cannot reach the Tailscale API ({exc})") from exc
        if response.status_code not in ok:
            message = f"{what}: Tailscale answered HTTP {response.status_code}"
            reason = _reason(response)
            if reason:
                message += f" ({reason})"
            hint = (hints or {}).get(response.status_code)
            if hint:
                message += f". {hint}"
            raise TailscaleError(message)
        return response

    @staticmethod
    def _object(what: str, response: httpx.Response) -> dict:
        try:
            body = response.json()
        except ValueError:
            raise TailscaleError(f"{what}: Tailscale's answer is not JSON") from None
        if not isinstance(body, dict):
            raise TailscaleError(f"{what}: Tailscale's answer is not a JSON object")
        return body

    def _auth(self) -> dict:
        if self._access_token is None:
            what = "getting an OAuth token"
            check = f"Check {ENV_CLIENT_ID} and {ENV_CLIENT_SECRET}"
            response = self._call(
                what, "POST", "/oauth/token",
                hints={400: check, 401: check, 403: check},
                data={"client_id": self._client_id, "client_secret": self._client_secret},
            )
            token = self._object(what, response).get("access_token")
            if not isinstance(token, str) or not token.strip():
                raise TailscaleError(f"{what}: the answer has no access_token")
            self._access_token = token.strip()
        return {"Authorization": f"Bearer {self._access_token}"}

    # -- calls --------------------------------------------------------------

    def create_auth_key(
        self, tag: str, ttl: int, description: str = "kvali pair"
    ) -> tuple[str, str]:
        """A one-time, pre-approved, non-ephemeral auth key with `tag`, valid
        `ttl` seconds. Returns (key, key id)."""
        what = "creating an auth key"
        body = {
            "capabilities": {
                "devices": {
                    "create": {
                        "reusable": False,
                        "ephemeral": False,
                        "preauthorized": True,
                        "tags": [tag],
                    }
                }
            },
            "expirySeconds": ttl,
            "description": description,
        }
        scope = (
            f"The OAuth client needs the auth_keys scope (write) and must be allowed {tag} "
            "(tagOwners in the tailnet policy)"
        )
        response = self._call(
            what, "POST", "/tailnet/-/keys", hints={400: scope, 403: scope},
            headers=self._auth(), json=body,
        )
        answer = self._object(what, response)
        key, key_id = answer.get("key"), answer.get("id")
        if not isinstance(key, str) or not key.strip():
            raise TailscaleError(f"{what}: the answer has no key")
        if not isinstance(key_id, str) or not key_id.strip():
            raise TailscaleError(f"{what}: the answer has no key id")
        return key.strip(), key_id.strip()

    def delete_auth_key(self, key_id: str) -> bool:
        """Delete an auth key; best-effort: True if Tailscale confirmed it,
        False on any failure (never raises)."""
        try:
            self._call(
                "deleting the auth key", "DELETE", f"/tailnet/-/keys/{quote(key_id, safe='')}",
                ok=(200, 204), headers=self._auth(),
            )
        except TailscaleError:
            return False
        return True

    def find_node(self, ip: str, tag: str) -> Optional[dict]:
        """The one node that has address `ip` AND tag `tag`, as {id, name};
        None if there is none. Several such nodes are an error: none is chosen."""
        what = "listing the tailnet's devices"
        wanted = normalize_ip(ip)
        if wanted is None:
            raise TailscaleError(f"{what}: {ip!r} is not an IP address")
        response = self._call(
            what, "GET", "/tailnet/-/devices",
            hints={403: "The OAuth client needs the devices:core scope"},
            headers=self._auth(),
        )
        devices = self._object(what, response).get("devices")
        if not isinstance(devices, list):
            raise TailscaleError(f"{what}: the answer has no device list")
        found = []
        for node in devices:
            if not isinstance(node, dict):
                continue
            addresses = node.get("addresses") or []
            tags = node.get("tags") or []
            if not isinstance(addresses, list) or not isinstance(tags, list):
                continue
            if tag not in tags:
                continue
            if wanted not in {normalize_ip(a) for a in addresses if isinstance(a, str)}:
                continue
            node_id = node.get("nodeId") or node.get("id")
            if not isinstance(node_id, str) or not node_id:
                raise TailscaleError(f"{what}: the node with {wanted} has no id")
            found.append({"id": node_id, "name": str(node.get("name") or node_id)})
        if len(found) > 1:
            raise TailscaleError(
                f"{what}: {len(found)} nodes have {wanted} and {tag}; removed none"
            )
        return found[0] if found else None

    def delete_node(self, node_id: str) -> None:
        self._call(
            "removing the node", "DELETE", f"/device/{quote(node_id, safe='')}",
            hints={403: "The OAuth client needs the devices:core scope (write)"},
            ok=(200, 204), headers=self._auth(),
        )

    def remove_node(self, ip: str, tag: str) -> Optional[str]:
        """Remove the node with address `ip` and tag `tag`; its name, or None
        if the tailnet has no such node. Never touches any other node."""
        node = self.find_node(ip, tag)
        if node is None:
            return None
        self.delete_node(node["id"])
        return node["name"]

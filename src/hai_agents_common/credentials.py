"""Resolve, construct, and persist Agent API credentials for the CLI."""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urljoin

from dotenv import dotenv_values, set_key, unset_key

from hai_agents import AsyncClient, Client
from hai_agents.client import API_KEY_VAR, BASE_URL_VAR, credentials_path
from hai_agents.environment import HaiAgentsEnvironment

ApiKey = str | Callable[[], str]

AGENT_VAR = "HAI_AGENT"
DEFAULT_AGENT = "h/web-surfer-flash"
CALLER_NAME_HEADER = "X-HCompany-Caller-Name"
MAX_CALLER_NAME_CHARS = 64

PORTALS = {
    HaiAgentsEnvironment.EU.value: "https://portal.api.eu.hcompany.ai",
    HaiAgentsEnvironment.US.value: "https://portal.production.hcompany.ai",
}
API_KEYS_PAGE = "https://platform.hcompany.ai/settings/api-keys"

GLOBAL_ENV_PATH = credentials_path()


def portal_base(base_url: str | None = None) -> str:
    """Portal origin used by `holo login`: the portal of the platform's region."""
    platform = (resolve_base_url(base_url) or HaiAgentsEnvironment.EU.value).rstrip("/")
    if platform not in PORTALS:
        raise RuntimeError(
            f"No portal is known for {platform}; pass `holo login --portal <url>`, the portal that issues its keys."
        )
    return PORTALS[platform]


def current_api_key(explicit: ApiKey | None = None) -> ApiKey | None:
    """Resolved API key, or None if none is configured."""
    return explicit or _lookup(API_KEY_VAR)


def resolve_api_key(explicit: ApiKey | None = None) -> ApiKey:
    """Resolved API key, or raise with guidance if none is configured."""
    key = current_api_key(explicit)
    if not key:
        raise RuntimeError(f"No API key found. Run `holo login`, set {API_KEY_VAR}, or pass --api-key.")
    return key


def resolve_base_url(explicit: str | None = None) -> str | None:
    """Resolved base URL override, or None to use the SDK default."""
    return explicit or _lookup(BASE_URL_VAR)


def make_client(api_key: ApiKey | None = None, base_url: str | None = None) -> Client:
    """Build a synchronous SDK client from resolved credentials."""
    return Client(**_client_kwargs(api_key, base_url), headers=client_headers("cli"))


def make_async_client(
    api_key: ApiKey | None = None, base_url: str | None = None, headers: dict[str, str] | None = None
) -> AsyncClient:
    """Build an asynchronous SDK client from resolved credentials."""
    return AsyncClient(**_client_kwargs(api_key, base_url), headers=headers)


def client_headers(client_type: str, caller_name: str | None = None) -> dict[str, str]:
    """Headers naming the channel a request comes through and, when known, the client driving it.

    The caller name is supplied by the editor or coding agent, so it is reduced to lowercase ``[a-z0-9._-]`` and
    capped; the header is left out when nothing remains.
    """
    caller = re.sub(r"[^a-z0-9._-]", "", (caller_name or "").lower())[:MAX_CALLER_NAME_CHARS]
    return {"X-HCompany-Client-Type": client_type, **({CALLER_NAME_HEADER: caller} if caller else {})}


def absolute_share_url(client: Client | AsyncClient, share_path: str) -> str:
    """Turn the SDK share path into a clickable absolute URL."""
    if share_path.startswith(("http://", "https://")):
        return share_path
    base = client._client_wrapper.get_base_url().rstrip("/") + "/"
    return urljoin(base, share_path.lstrip("/"))


def save_api_key(key: str) -> Path:
    """Persist the API key to the global `.env` (file 600, directory 700) and the process env."""
    return _save(API_KEY_VAR, key)


def default_agent() -> str:
    """Agent `holo run` uses without `--agent`: `HAI_AGENT`, else the fast web surfer."""
    return _lookup(AGENT_VAR) or DEFAULT_AGENT


def save_default_agent(name: str) -> Path:
    return _save(AGENT_VAR, name)


def save_base_url(url: str) -> Path:
    return _save(BASE_URL_VAR, url)


def private_config_dir() -> Path:
    """The CLI's config directory, owner-only: it holds the API key and prompt history."""
    path = GLOBAL_ENV_PATH.parent
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)  # mkdir leaves an existing directory's mode untouched, so we set it explicitly
    return path


def _save(name: str, value: str) -> Path:
    private_config_dir()
    # Create owner-only from the start
    os.close(os.open(GLOBAL_ENV_PATH, os.O_WRONLY | os.O_CREAT, 0o600))
    GLOBAL_ENV_PATH.chmod(0o600)  # tighten a file that already existed
    set_key(str(GLOBAL_ENV_PATH), name, value)
    os.environ[name] = value
    return GLOBAL_ENV_PATH


def clear_api_key() -> Path | None:
    """Remove the API key from the global `.env` and the process env. Idempotent."""
    os.environ.pop(API_KEY_VAR, None)
    if not GLOBAL_ENV_PATH.exists():
        return None
    with contextlib.suppress(KeyError):
        unset_key(str(GLOBAL_ENV_PATH), API_KEY_VAR)
    return GLOBAL_ENV_PATH


def source(explicit: ApiKey | None = None) -> str | None:
    """Where the resolved credential comes from (`argument`, `environment`, or a file path), for `holo whoami`."""
    if explicit:
        return "argument"
    if os.environ.get(API_KEY_VAR):
        return "environment"
    if _stored(API_KEY_VAR):
        return str(GLOBAL_ENV_PATH)
    return None


def stored_api_key() -> str | None:
    return _stored(API_KEY_VAR)


def _client_kwargs(api_key: ApiKey | None, base_url: str | None) -> dict[str, ApiKey | str]:
    kwargs: dict[str, ApiKey | str] = {"api_key": resolve_api_key(api_key)}
    resolved_base_url = resolve_base_url(base_url)
    if resolved_base_url:
        kwargs["base_url"] = resolved_base_url
    return kwargs


def _lookup(name: str) -> str | None:
    return os.environ.get(name) or _stored(name)


def _stored(name: str) -> str | None:
    if not GLOBAL_ENV_PATH.exists():
        return None
    return dotenv_values(GLOBAL_ENV_PATH).get(name) or None

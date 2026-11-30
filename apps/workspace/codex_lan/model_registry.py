"""Read bounded model catalogs from Codex and the signed-in ChatGPT account."""

from __future__ import annotations

import json
import base64
import binascii

import aiohttp


MAX_MODELS = 100
MAX_MODEL_PAGES = 10
CHATGPT_MODELS_URL = "https://api.openai.com/v1/models"
MAX_ACCOUNT_MODELS = 200
MAX_ACCOUNT_RESPONSE_BYTES = 1024 * 1024


def model_catalog(provider_models):
    """Return only models reported by the local Codex installation."""
    return [{**item, "availabilityVerified": True, "catalogSource": "provider"}
            for item in provider_models if isinstance(item, dict) and item.get("hidden") is not True]


def account_model_catalog(account_models, provider_models):
    """Merge account ordering with Codex capability metadata without inventing models."""
    provider = model_catalog(provider_models)
    by_identifier = {}
    for item in provider:
        for value in (item.get("id"), item.get("model")):
            if isinstance(value, str) and value:
                by_identifier[value] = item
    values = []
    for account in account_models:
        slug = account.get("slug") if isinstance(account, dict) else None
        if not isinstance(slug, str) or not slug:
            continue
        capability = by_identifier.get(slug)
        if capability:
            values.append({**capability, "displayName": account.get("display_name") or capability.get("displayName") or slug,
                           "accountListed": True, "catalogSource": "chatgpt"})
        else:
            values.append({
                "id": slug, "model": slug, "displayName": account.get("display_name") or slug,
                "description": "Listed for the signed-in ChatGPT account.", "hidden": False,
                "isDefault": False, "defaultReasoningEffort": "",
                "supportedReasoningEfforts": [], "availabilityVerified": True,
                "accountListed": True, "catalogSource": "chatgpt",
            })
    return values


class ModelRegistryError(ValueError):
    """CODEX: Reject incomplete or malformed catalogs without replacing known-good data."""


def supports_direct_model_catalog(access_token):
    """Detect SIWC tokens without treating unverified JWT claims as authorization."""
    try:
        payload = access_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        audience = claims.get("aud")
        audiences = audience if isinstance(audience, list) else [audience]
        scopes = str(claims.get("scope") or "").split()
        return "https://api.openai.com/v1" in audiences and "chatgpt.tokens.use.direct" in scopes
    except (AttributeError, IndexError, TypeError, ValueError, json.JSONDecodeError, binascii.Error):
        return False


def parse_chatgpt_model_registry(payload):
    """Validate, minimize and preserve the account catalog's server ordering."""
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list) or len(models) > MAX_ACCOUNT_MODELS * 4:
        raise ModelRegistryError("ChatGPT returned an invalid model catalog.")
    result, seen = [], set()
    for item in models:
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        slug, name = item.get("slug"), item.get("display_name")
        if (not isinstance(slug, str) or not slug or len(slug) > 200
                or not isinstance(name, str) or not name or len(name) > 200):
            raise ModelRegistryError("ChatGPT returned an invalid model catalog.")
        if slug in seen:
            continue
        seen.add(slug)
        result.append({"slug": slug, "display_name": name})
        if len(result) > MAX_ACCOUNT_MODELS:
            raise ModelRegistryError("ChatGPT returned too many visible models.")
    if not result:
        raise ModelRegistryError("ChatGPT returned no selectable models.")
    return result


async def fetch_chatgpt_model_registry(access_token, *, timeout=15):
    """Fetch the current account catalog without exposing or persisting its access token."""
    if not isinstance(access_token, str) or not access_token or len(access_token) > 16384:
        raise ModelRegistryError("ChatGPT sign-in is unavailable.")
    client_timeout = aiohttp.ClientTimeout(total=timeout, connect=min(5, timeout))
    try:
        async with aiohttp.ClientSession(timeout=client_timeout, trust_env=False) as session:
            async with session.get(
                CHATGPT_MODELS_URL,
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise ModelRegistryError("ChatGPT model refresh was rejected.")
                content_length = response.content_length
                if content_length is not None and content_length > MAX_ACCOUNT_RESPONSE_BYTES:
                    raise ModelRegistryError("ChatGPT returned an oversized model catalog.")
                body = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    body.extend(chunk)
                    if len(body) > MAX_ACCOUNT_RESPONSE_BYTES:
                        raise ModelRegistryError("ChatGPT returned an oversized model catalog.")
                raw = bytes(body)
    except ModelRegistryError:
        raise
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise ModelRegistryError("ChatGPT model refresh is temporarily unavailable.") from exc
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelRegistryError("ChatGPT returned an invalid model catalog.") from exc
    return parse_chatgpt_model_registry(payload)


async def read_model_registry(request, *, timeout=30):
    """CODEX: Preserve provider capabilities and ordering across bounded model/list pages."""
    models = []
    identifiers = set()
    cursors = set()
    cursor = None
    for _page in range(MAX_MODEL_PAGES):
        # CODEX: Retain hidden IDs internally so official fallbacks cannot bypass an explicit exclusion.
        params = {"limit": MAX_MODELS, "includeHidden": True}
        if cursor is not None:
            params["cursor"] = cursor
        response = await request("model/list", params, timeout=timeout)
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, list) or len(identifiers) + len(data) > MAX_MODELS:
            raise ModelRegistryError("Codex returned an invalid model registry.")
        for item in data:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not item["id"] or len(item["id"]) > 200
                    or item["id"] in identifiers):
                raise ModelRegistryError("Codex returned an invalid model registry.")
            identifiers.add(item["id"])
            models.append(dict(item))
        cursor = response.get("nextCursor")
        if cursor is None:
            return models
        if (not isinstance(cursor, str) or not cursor or len(cursor) > 4096
                or cursor in cursors):
            raise ModelRegistryError("Codex returned an invalid model registry cursor.")
        cursors.add(cursor)
    raise ModelRegistryError("Codex returned too many model registry pages.")

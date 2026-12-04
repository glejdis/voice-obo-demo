"""Document access that always runs with the *caller's* storage token (obtained through OBO).

The server has no data permissions of its own. What a user can list, search or read is decided by Azure RBAC on
the storage containers: this module only reports what Azure allowed and never widens it.
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Protocol

from azure.core.credentials import AccessToken as AzureAccessToken
from azure.core.exceptions import HttpResponseError
from azure.storage.blob.aio import BlobServiceClient

MAX_READ_BYTES = 200_000
SNIPPET_CHARS = 600
_STOPWORDS = frozenset(
    "the and for are was were what which who whom this that with from about into over under have has had "
    "does did can could would should please tell give show find any all our your their its not but you".split()
)
UNAVAILABLE = "Document not found, or you do not have access to it."


class AccessDenied(Exception):
    """Azure refused the user's token for this container (401/403)."""


class NotFound(Exception):
    pass


class DocumentUnavailable(Exception):
    """Uniform error: never reveals whether a document exists when the caller may not read it."""


class BlobBackend(Protocol):
    async def list_blob_names(self, token: str, container: str) -> list[str]: ...

    async def read_text(self, token: str, container: str, name: str) -> str: ...


class _BearerCredential:
    """Hands a token that was already obtained (OBO) to the Azure SDK."""

    def __init__(self, token: str) -> None:
        self._token = AzureAccessToken(token, int(time.time()) + 300)

    async def get_token(self, *scopes: str, **kwargs: object) -> AzureAccessToken:
        return self._token

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> "_BearerCredential":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


def _translate(error: HttpResponseError) -> Exception:
    if error.status_code in (401, 403):
        return AccessDenied()
    if error.status_code == 404:
        return NotFound()
    return error


class AzureBlobBackend:
    def __init__(self, account_url: str) -> None:
        self._account_url = account_url

    async def list_blob_names(self, token: str, container: str) -> list[str]:
        try:
            async with BlobServiceClient(self._account_url, credential=_BearerCredential(token)) as service:
                client = service.get_container_client(container)
                return sorted([blob.name async for blob in client.list_blobs()])
        except HttpResponseError as error:
            raise _translate(error) from error

    async def read_text(self, token: str, container: str, name: str) -> str:
        try:
            async with BlobServiceClient(self._account_url, credential=_BearerCredential(token)) as service:
                blob = service.get_blob_client(container, name)
                stream = await blob.download_blob(offset=0, length=MAX_READ_BYTES)
                return (await stream.readall()).decode("utf-8", errors="replace")
        except HttpResponseError as error:
            raise _translate(error) from error


@dataclass
class Listing:
    documents: dict[str, list[str]] = field(default_factory=dict)  # container -> blob names the user may see
    restricted_sources: int = 0
    unavailable_sources: int = 0


@dataclass
class SearchHit:
    container: str
    name: str
    score: int
    snippet: str


@dataclass
class SearchResult:
    hits: list[SearchHit] = field(default_factory=list)
    searched_sources: int = 0
    restricted_sources: int = 0
    unavailable_sources: int = 0


def search_terms(query: str) -> list[str]:
    words = re.findall(r"[a-z0-9][a-z0-9\-]+", query.lower())
    return [w for w in dict.fromkeys(words) if len(w) >= 3 and w not in _STOPWORDS]


def make_snippet(text: str, terms: list[str]) -> str:
    lowered = text.lower()
    positions = [lowered.find(t) for t in terms if lowered.find(t) >= 0]
    start = max(0, (min(positions) if positions else 0) - 120)
    return text[start : start + SNIPPET_CHARS].strip()


class DocumentService:
    def __init__(self, containers: tuple[str, ...], backend: BlobBackend) -> None:
        self._containers = containers
        self._backend = backend

    async def list_documents(self, token: str) -> Listing:
        outcomes = await asyncio.gather(*(self._list_one(token, c) for c in self._containers))
        listing = Listing()
        for container, outcome in zip(self._containers, outcomes):
            if isinstance(outcome, AccessDenied):
                listing.restricted_sources += 1
            elif isinstance(outcome, BaseException):
                listing.unavailable_sources += 1
            else:
                listing.documents[container] = outcome
        return listing

    async def search(self, token: str, query: str, max_results: int = 3) -> SearchResult:
        terms = search_terms(query)
        listing = await self.list_documents(token)
        result = SearchResult(
            searched_sources=len(listing.documents),
            restricted_sources=listing.restricted_sources,
            unavailable_sources=listing.unavailable_sources,
        )
        if not terms:
            return result

        candidates = [(c, n) for c, names in listing.documents.items() for n in names]
        texts = await asyncio.gather(*(self._backend.read_text(token, c, n) for c, n in candidates), return_exceptions=True)
        for (container, name), text in zip(candidates, texts):
            if isinstance(text, BaseException):
                result.unavailable_sources += 1
                continue
            haystack = f"{name} {text}".lower()
            score = sum(haystack.count(term) for term in terms)
            if score:
                result.hits.append(SearchHit(container, name, score, make_snippet(text, terms)))
        result.hits.sort(key=lambda hit: hit.score, reverse=True)
        del result.hits[max(1, min(max_results, 10)) :]
        return result

    async def read(self, token: str, container: str, name: str) -> str:
        if container not in self._containers:
            raise DocumentUnavailable(UNAVAILABLE)
        try:
            return await self._backend.read_text(token, container, name)
        except (AccessDenied, NotFound) as error:
            raise DocumentUnavailable(UNAVAILABLE) from error

    async def _list_one(self, token: str, container: str) -> list[str] | BaseException:
        try:
            return await self._backend.list_blob_names(token, container)
        except Exception as error:  # AccessDenied, NotFound, transient storage errors: handled by the caller
            return error

"""Pure lumora.sdk Slack DocumentRetriever @resource_type (K-02, K-03)."""

import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from lumora.sdk import (
    BearerAuth,
    DocumentRetriever,
    HttpClientPool,
    Plugin,
    ProbeResult,
    ProbeStatus,
    Ref,
    RetrievedDocument,
    resource_type,
)


class SlackRetrieverConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auth: Ref[BearerAuth]
    base_url: str = Field(default="https://slack.com/api", min_length=1)
    channel_ids: tuple[str, ...] = ()
    timeout_seconds: float = Field(default=15.0, gt=0)


class _SlackRetrieverClient:
    def __init__(
        self,
        cfg: SlackRetrieverConfig,
        auth: BearerAuth,
        http_pool: HttpClientPool,
    ) -> None:
        self._cfg = cfg
        self._auth = auth
        self._http = http_pool

    async def retrieve(
        self,
        query: str,
        *,
        limit: int = 5,
    ) -> tuple[RetrievedDocument, ...]:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        url = f"{self._cfg.base_url.rstrip('/')}/search.messages"
        headers = dict(await self._auth.headers(method="GET", url=url))
        scoped_query = query
        if self._cfg.channel_ids:
            channel_filter = " ".join(f"in:{cid}" for cid in self._cfg.channel_ids)
            scoped_query = f"{query} {channel_filter}".strip()
        resp = await self._http.request(
            "GET",
            url,
            headers=headers,
            params={"query": scoped_query, "count": str(limit)},
            timeout_seconds=self._cfg.timeout_seconds,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Slack search failed with HTTP {resp.status_code}")
        data = json.loads(resp.text())
        if not data.get("ok"):
            raise RuntimeError(f"Slack API returned error: {data.get('error', 'unknown')}")
        matches = (data.get("messages") or {}).get("matches") or ()
        docs: list[RetrievedDocument] = []
        for idx, match in enumerate(matches[:limit]):
            if not isinstance(match, dict):
                continue
            docs.append(
                RetrievedDocument(
                    id=str(match.get("ts") or f"msg-{idx}"),
                    content=str(match.get("text") or ""),
                    source=str(match.get("permalink") or ""),
                    score=float(match["score"])
                    if isinstance(match.get("score"), (int, float))
                    else None,
                    metadata={"channel": str((match.get("channel") or {}).get("name") or "")},
                )
            )
        return tuple(docs)


@resource_type(
    "retrieval.slack@1",
    provides=DocumentRetriever,
    config=SlackRetrieverConfig,
    host_ports=(HttpClientPool,),
    title="Slack Message Retriever",
)
class SlackRetrieverResource:
    """Slack message retrieval resource providing DocumentRetriever."""

    @staticmethod
    async def build(
        cfg: SlackRetrieverConfig,
        deps: Mapping[str, Any],
        *,
        http_pool: HttpClientPool,
    ) -> DocumentRetriever:
        return _SlackRetrieverClient(cfg, deps["auth"], http_pool)

    @staticmethod
    async def probe(
        cfg: SlackRetrieverConfig,
        deps: Mapping[str, Any],
        *,
        http_pool: HttpClientPool,
    ) -> ProbeResult:
        auth: BearerAuth = deps["auth"]
        url = f"{cfg.base_url.rstrip('/')}/auth.test"
        headers = dict(await auth.headers(method="POST", url=url))
        resp = await http_pool.request(
            "POST", url, headers=headers, timeout_seconds=cfg.timeout_seconds
        )
        if resp.status_code >= 400:
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"Slack auth.test returned HTTP {resp.status_code}",
            )
        data = json.loads(resp.text())
        if not data.get("ok"):
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"Slack auth.test rejected: {data.get('error', 'unknown')}",
            )
        return ProbeResult(
            status=ProbeStatus.OK,
            message="Slack workspace connection verified",
            details={"team": str(data.get("team") or "")},
        )


V4_PLUGIN = Plugin(
    key="retrieval",
    version="1.0.0",
    resources=(SlackRetrieverResource,),
)

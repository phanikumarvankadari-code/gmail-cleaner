"""Thin Gmail API wrapper: quota-aware batching, retry with exponential backoff."""
from __future__ import annotations

import random
import time

import httplib2
from googleapiclient.errors import HttpError

from .ratelimit import RateLimiter

# Gmail quota units per call
COST_LIST = 5
COST_GET = 5
COST_BATCH_MODIFY = 50
COST_MISC = 5

RETRY_STATUS = {429, 500, 502, 503, 504}
META_HEADERS = ["From", "Subject", "Date", "List-Unsubscribe", "List-Unsubscribe-Post"]
GET_FIELDS = "id,threadId,labelIds,sizeEstimate,internalDate,payload/headers"
MAX_TRIES = 7


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, HttpError):
        status = exc.resp.status
        if status in RETRY_STATUS:
            return True
        content = exc.content or b""
        return status == 403 and (b"rateLimitExceeded" in content or b"userRateLimitExceeded" in content)
    return isinstance(exc, (OSError, httplib2.HttpLib2Error))


def retry_call(fn, *, max_tries: int = MAX_TRIES, base: float = 1.0, cap: float = 64.0, sleep=time.sleep):
    for attempt in range(max_tries):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - re-raised unless retryable
            if not is_retryable(exc) or attempt == max_tries - 1:
                raise
            sleep(min(cap, base * 2 ** attempt) * (0.5 + random.random() / 2))


class GmailClient:
    def __init__(self, service, limiter: RateLimiter, sleep=time.sleep):
        self.service = service
        self.limiter = limiter
        self._sleep = sleep
        self._labels: dict[str, str] | None = None

    # -- helpers -------------------------------------------------------------
    def _call(self, request_factory, cost: float):
        def run():
            self.limiter.acquire(cost)
            return request_factory().execute()

        try:
            return retry_call(run, sleep=self._sleep)
        except HttpError as exc:
            if exc.resp.status == 429:
                self.limiter.penalize()
            raise

    @property
    def _msgs(self):
        return self.service.users().messages()

    # -- scan ----------------------------------------------------------------
    def profile_total(self) -> int | None:
        try:
            return int(self._call(lambda: self.service.users().getProfile(userId="me"), COST_MISC)["messagesTotal"])
        except Exception:  # noqa: BLE001 - only used for the progress bar
            return None

    def list_ids(self, query: str | None, page_token: str | None) -> tuple[list[str], str | None]:
        resp = self._call(
            lambda: self._msgs.list(
                userId="me", maxResults=500, pageToken=page_token, q=query,
                fields="messages/id,nextPageToken",
            ),
            COST_LIST,
        )
        return [m["id"] for m in resp.get("messages", [])], resp.get("nextPageToken")

    def fetch_metadata(self, ids: list[str]) -> tuple[dict[str, dict], set[str]]:
        """Batched messages.get. Retries only failed sub-requests. Returns (results, gone_ids)."""
        results: dict[str, dict] = {}
        gone: set[str] = set()
        pending = list(ids)
        for attempt in range(MAX_TRIES):
            if not pending:
                break
            retry: list[str] = []
            fatal: list[BaseException] = []

            def make_cb(mid):
                def cb(request_id, response, exception):
                    if exception is None:
                        results[mid] = response
                    elif isinstance(exception, HttpError) and exception.resp.status == 404:
                        gone.add(mid)
                    elif is_retryable(exception):
                        retry.append(mid)
                    else:
                        fatal.append(exception)
                return cb

            def run(pending=pending):
                retry.clear()
                self.limiter.acquire(COST_GET * len(pending))
                batch = self.service.new_batch_http_request()
                for mid in pending:
                    batch.add(
                        self._msgs.get(userId="me", id=mid, format="metadata",
                                       metadataHeaders=META_HEADERS, fields=GET_FIELDS),
                        request_id=mid, callback=make_cb(mid),
                    )
                batch.execute()

            retry_call(run, sleep=self._sleep)
            if fatal:
                raise fatal[0]
            pending = list(dict.fromkeys(retry))
            if pending:
                self.limiter.penalize()
                self._sleep(min(64.0, 2.0 ** attempt) * (0.5 + random.random() / 2))
        if pending:
            raise RuntimeError(f"{len(pending)} messages still failing after {MAX_TRIES} tries; re-run scan to resume")
        return results, gone

    # -- mutations -----------------------------------------------------------
    def batch_modify(self, ids: list[str], add: list[str], remove: list[str]) -> None:
        body = {"ids": ids, "addLabelIds": add, "removeLabelIds": remove}
        self._call(lambda: self._msgs.batchModify(userId="me", body=body), COST_BATCH_MODIFY)

    def ensure_label(self, name: str) -> str:
        if self._labels is None:
            resp = self._call(lambda: self.service.users().labels().list(userId="me"), COST_MISC)
            self._labels = {lb["name"]: lb["id"] for lb in resp.get("labels", [])}
        if name not in self._labels:
            resp = self._call(
                lambda: self.service.users().labels().create(userId="me", body={"name": name}), COST_MISC)
            self._labels[name] = resp["id"]
        return self._labels[name]

    def create_filter(self, from_addr: str, add: list[str], remove: list[str]) -> str:
        body = {"criteria": {"from": from_addr}, "action": {"addLabelIds": add, "removeLabelIds": remove}}
        resp = self._call(
            lambda: self.service.users().settings().filters().create(userId="me", body=body), COST_MISC)
        return resp["id"]

    def delete_filter(self, filter_id: str) -> None:
        self._call(
            lambda: self.service.users().settings().filters().delete(userId="me", id=filter_id), COST_MISC)

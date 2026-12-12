"""Client for the Ridgeline stock API (read-only, batch endpoint).

Reliability policy: per-request timeout, a fixed number of retries with
exponential backoff, the server's retry_after_seconds honoured up to a cap,
no retry on 4xx. When retries run out the client returns an "unavailable"
result instead of raising, so a draft is flagged rather than lost.
Standard library only (urllib), so it runs without extra dependencies.
"""
from __future__ import annotations

import json
import logging
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Optional

log = logging.getLogger("app.stock")


@dataclass
class StockReading:
    part_number: str
    warehouses: dict[str, int]
    as_of: str

    @property
    def total(self) -> int:
        return sum(int(v) for v in self.warehouses.values())


@dataclass
class StockResult:
    available: bool
    items: dict[str, StockReading] = field(default_factory=dict)
    not_found: set[str] = field(default_factory=set)
    attempts: int = 0
    retries: int = 0
    error: Optional[str] = None


class _Retryable(Exception):
    def __init__(self, reason: str, retry_after: Optional[float] = None):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


class _Fatal(Exception):
    pass


class StockClient:
    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 2,
        max_retries: int = 3,
        backoff_base_seconds: float = 0.5,
        max_retry_after_seconds: float = 5,
        batch_size: int = 50,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout_seconds
        self.max_retries = max_retries
        self.backoff_base = backoff_base_seconds
        self.max_retry_after = max_retry_after_seconds
        self.batch_size = batch_size
        self.sleep = sleep

    @classmethod
    def from_settings(cls, settings, **overrides) -> "StockClient":
        cfg = dict(settings.rules.get("stock_api", {}))
        cfg.update(overrides)
        return cls(settings.stock_api_url, **cfg)

    def get_stock(self, part_numbers: list[str]) -> StockResult:
        """Look up parts in batches. Any batch that fails makes the whole result unavailable."""
        parts = list(dict.fromkeys(part_numbers))
        result = StockResult(available=True)
        for i in range(0, len(parts), self.batch_size):
            chunk = parts[i : i + self.batch_size]
            body, attempts, error = self._get_with_retries(chunk)
            result.attempts += attempts
            result.retries += max(attempts - 1, 0)
            if body is None:
                return StockResult(False, attempts=result.attempts, retries=result.retries, error=error)
            for item in body.get("items", []):
                result.items[item["part_number"]] = StockReading(
                    item["part_number"], dict(item.get("warehouses", {})), item["as_of"]
                )
            result.not_found.update(body.get("not_found", []))
        return result

    def _get_with_retries(self, chunk: list[str]) -> tuple[Optional[dict], int, Optional[str]]:
        url = f"{self.base_url}/v1/stock?" + urllib.parse.urlencode({"part_numbers": ",".join(chunk)})
        attempts = 0
        while True:
            attempts += 1
            try:
                return self._get_once(url), attempts, None
            except _Fatal as exc:
                log.warning("Stock API request failed, not retrying: %s", exc)
                return None, attempts, str(exc)
            except _Retryable as exc:
                retry_no = attempts  # retries already done == attempts - 1; this would be retry #attempts
                if retry_no > self.max_retries:
                    log.warning("Stock API retries exhausted after %d attempts: %s", attempts, exc.reason)
                    return None, attempts, exc.reason
                wait = self.backoff_base * (2 ** (retry_no - 1))
                if exc.retry_after is not None:
                    wait = max(wait, min(float(exc.retry_after), self.max_retry_after))
                log.warning(
                    "Stock API retry %d/%d in %.1fs (%s)", retry_no, self.max_retries, wait, exc.reason
                )
                self.sleep(wait)

    def _get_once(self, url: str) -> dict:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            payload = _json_or_empty(exc)
            if exc.code >= 500:
                raise _Retryable(f"HTTP {exc.code}", payload.get("retry_after_seconds")) from None
            raise _Fatal(f"HTTP {exc.code}: {payload.get('error', exc.reason)}") from None
        except (socket.timeout, TimeoutError):
            raise _Retryable(f"timeout after {self.timeout}s") from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise _Retryable(f"timeout after {self.timeout}s") from None
            raise _Retryable(f"connection error: {exc.reason}") from None
        except (ConnectionError, json.JSONDecodeError) as exc:
            raise _Retryable(f"{type(exc).__name__}: {exc}") from None


def _json_or_empty(exc: urllib.error.HTTPError) -> dict:
    try:
        return json.loads(exc.read().decode("utf-8"))
    except Exception:
        return {}

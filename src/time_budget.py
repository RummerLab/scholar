"""
Overall time budget for the upstream requests made while answering one API request.

A ``requests`` timeout restarts with every byte read, and applies separately to connecting and
reading, so a slow drip can outlast it many times over. With a budget, the caller therefore
stops waiting on the clock instead. ``None`` in place of a budget, as the cron job uses, leaves
requests as they are.
"""

import threading
from time import monotonic
from typing import Any

import requests

# Short enough that hung Tor attempts still leave time for the SOCKS5 proxies
BUDGETED_PROXY_TIMEOUT = 10


class BudgetExceeded(requests.Timeout):
    """The request ran out of time; no further upstream requests can be made."""


def _wait(done: threading.Event, seconds: float) -> bool:
    return done.wait(seconds)


class TimeBudget:
    """Time left for one API request. Create one per request and pass it down."""

    def __init__(self, seconds: float):
        self._deadline = monotonic() + seconds

    def remaining(self) -> float:
        return self._deadline - monotonic()

    def get(self, session: Any, url: str, *, timeout: float, **kwargs: Any) -> requests.Response:
        """
        ``session.get`` that returns within ``timeout`` and the time left, however slowly the
        server answers. An abandoned request is left to finish in a daemon thread.
        """
        remaining = self.remaining()
        if remaining <= 0:
            raise BudgetExceeded(f"no time left for {url}")
        limit = min(timeout, remaining)
        done = threading.Event()
        outcome: dict[str, Any] = {}

        def run() -> None:
            try:
                outcome["response"] = session.get(url, timeout=limit, **kwargs)
            except BaseException as e:  # re-raised in the caller's thread
                outcome["error"] = e
            finally:
                done.set()

        threading.Thread(target=run, daemon=True).start()
        finished = _wait(done, limit)
        if finished and "response" in outcome:
            return outcome["response"]
        if self.remaining() <= 0:
            raise BudgetExceeded(f"ran out of time on {url}") from outcome.get("error")
        if finished:
            raise outcome["error"]
        raise requests.Timeout(f"no response within {limit:.0f}s from {url}")


def get_within(budget: TimeBudget | None, session: Any, url: str, **kwargs: Any):
    """``session.get``, held to ``budget`` when there is one."""
    if budget is None:
        return session.get(url, **kwargs)
    return budget.get(session, url, **kwargs)


def proxy_timeout(budget: TimeBudget | None) -> float:
    """Timeout for one attempt through one proxy."""
    return 30 if budget is None else BUDGETED_PROXY_TIMEOUT

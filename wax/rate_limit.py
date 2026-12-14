import math
import re
import sys
import time
from collections import deque
from email.utils import parsedate_to_datetime

WINDOW = 600
MAX_RATE_RETRIES = 3
RATE_LIMIT = re.compile(
    r"\b(?:HTTP(?: Error)?\s+429|429\s+Too Many Requests)\b"
    r"|^(?:ERROR|WARNING):.*\brate[ -]limit(?:ed| exceeded)\b",
    re.I | re.M,
)


def retry_delay(output: str) -> float | None:
    delays = []
    retry_after = re.search(r"\bretry-after:\s*([^\r\n]+)", output, re.I)
    if retry_after:
        value = retry_after[1].strip()
        if value.isdecimal():
            delays.append(int(value))
        else:
            try:
                delays.append(parsedate_to_datetime(value).timestamp() - time.time())
            except (ValueError, OverflowError):
                pass
    reset = re.search(r"\bx-ratelimit-reset:\s*(\d+)\b", output, re.I)
    if reset:
        delays.append(int(reset[1]) - time.time())
    return max(1, *delays) if delays else None


def duration(seconds: float) -> str:
    minutes, remainder = divmod(math.ceil(seconds), 60)
    return f"{minutes}m {remainder:02d}s"


def wait(seconds: float, reason: str) -> None:
    print(f"{reason}. Waiting {duration(seconds)}.", file=sys.stderr, flush=True)
    time.sleep(seconds)


class RateLimited(RuntimeError):
    def __init__(self, delay: float | None):
        super().__init__("SoundCloud returned HTTP 429")
        self.delay = delay


class DownloadBudget:
    """Count all download attempts, including failures and retries."""

    def __init__(self, limit: int = 65, window: int = WINDOW):
        self.limit = limit
        self.window = window
        self.attempts: deque[float] = deque()

    def reserve(self) -> float:
        """Record one attempt, or return the wait until a slot is available."""
        now = time.monotonic()
        while self.attempts and now - self.attempts[0] >= self.window:
            self.attempts.popleft()
        if len(self.attempts) < self.limit:
            self.attempts.append(now)
            return 0
        return self.window - (now - self.attempts[0])

    def acquire(self, pause=wait) -> None:
        while remaining := self.reserve():
            pause(remaining, "SoundCloud download budget reached")


class SoundCloudRetries:
    def __init__(self, budget: DownloadBudget | None = None, pause=wait):
        self.budget = budget
        self.pause = pause
        self.cooldown_until = 0.0

    def defer(self, seconds: float) -> None:
        self.cooldown_until = max(self.cooldown_until, time.monotonic() + seconds)

    def run(self, operation):
        for attempt in range(MAX_RATE_RETRIES + 1):
            remaining = self.cooldown_until - time.monotonic()
            if remaining > 0:
                self.pause(remaining, "SoundCloud rate limit")
            if self.budget:
                self.budget.acquire(self.pause)
            try:
                return operation()
            except RateLimited as exc:
                self.defer(exc.delay or WINDOW * 2**attempt)
                if attempt == MAX_RATE_RETRIES:
                    raise

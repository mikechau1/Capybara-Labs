"""A per-user limit on questions. Card M5-03 owns this file.

Each question costs two model calls, so one user (or a stuck script) asking in a loop can use
up the model plan for everyone. `POST /chat` takes at most CHAT_RATE_LIMIT_PER_MINUTE questions
per user in any 60 seconds; the next one gets 429 with `Retry-After` and is never planned or
searched. 0 turns the limit off.

The count is kept in memory, per API process: run one process (the default), or each one
counts on its own and a user gets the limit once per process. It starts again from zero when
the API restarts. That is enough to stop a runaway client, which is what this is for.
"""

import threading
import time
from collections import deque
from collections.abc import Callable

WINDOW_SECONDS = 60.0


class RateLimiter:
    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.per_minute = per_minute
        self._clock = clock
        self._asked: dict[str, deque[float]] = {}
        self._lock = threading.Lock()  # /chat is a plain `def`: requests run in threads

    def wait_for(self, user_id: str) -> float | None:
        """Counts a question by `user_id` and returns None, or, if they have already asked
        `per_minute` in the last minute, how many seconds until they may ask again (that
        question isn't counted)."""
        if self.per_minute <= 0:
            return None
        with self._lock:
            now = self._clock()
            asked = self._asked.setdefault(user_id, deque())
            while asked and now - asked[0] >= WINDOW_SECONDS:
                asked.popleft()
            if len(asked) >= self.per_minute:
                return WINDOW_SECONDS - (now - asked[0])
            asked.append(now)
            # Forget users whose last question has left the window, so the map doesn't grow.
            for other in [u for u, t in self._asked.items() if now - t[-1] >= WINDOW_SECONDS]:
                del self._asked[other]
            return None

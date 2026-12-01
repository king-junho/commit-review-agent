"""구독 한도 게이트 (provider 전역 상태).

상태 전이
- open    : 차단 없음 → 누구나 호출
- blocked : blocked_until 전 → 호출하지 않고 대기
- 시각 경과 후 : 시험 호출(probe) 1건만 허용. 원자적 UPDATE로 한 호출자만 점유한다.
    - 성공 또는 한도와 무관한 결과 → open으로 복귀(전체 재개)
    - 또 한도 초과 → 다시 blocked (리셋 시각을 모르면 15 → 30 → 60분 백오프)
- 인증 오류·기타 오류는 한도 상태를 바꾸지 않고 probe 점유만 푼다.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

BACKOFF_MINUTES = (15, 30, 60)
RESET_MARGIN = timedelta(minutes=1)  # 리셋 직후 바로 부르지 않도록 여유
PROBE_TTL = timedelta(minutes=20)  # 시험 호출이 죽었을 때 점유를 회수할 기한


def _fmt(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


@dataclass(frozen=True)
class Acquire:
    state: str  # open, probe, blocked, probe_busy
    until: datetime | None = None  # blocked: 회복 예정 시각, probe_busy: 점유 기한

    @property
    def allowed(self) -> bool:
        return self.state in ("open", "probe")


@dataclass(frozen=True)
class GateStatus:
    blocked_until: datetime | None
    reset_source: str | None
    consecutive_limits: int
    probe_until: datetime | None
    last_message: str | None


class QuotaGate:
    def __init__(
        self,
        conn: sqlite3.Connection,
        provider: str = "claude_code",
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.conn = conn
        self.provider = provider
        self.now = now

    def status(self) -> GateStatus:
        row = self.conn.execute(
            "SELECT * FROM provider_state WHERE provider = ?", (self.provider,)
        ).fetchone()
        if row is None:
            return GateStatus(None, None, 0, None, None)
        return GateStatus(
            _parse(row["blocked_until"]),
            row["reset_source"],
            row["consecutive_limits"],
            _parse(row["probe_until"]),
            row["last_message"],
        )

    def acquire(self) -> Acquire:
        now = self.now()
        st = self.status()
        if st.blocked_until is None:
            return Acquire("open")
        if st.blocked_until > now:
            return Acquire("blocked", st.blocked_until)
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE provider_state SET probe_until = ?, updated_at = ?
                WHERE provider = ? AND blocked_until <= ? AND (probe_until IS NULL OR probe_until <= ?)
                """,
                (_fmt(now + PROBE_TTL), _fmt(now), self.provider, _fmt(now), _fmt(now)),
            )
        if cur.rowcount == 1:
            return Acquire("probe")
        return Acquire("probe_busy", self.status().probe_until)

    def record_limit(self, message: str, reset_at: datetime | None) -> datetime:
        now = self.now()
        st = self.status()
        count = st.consecutive_limits + 1
        if reset_at is not None and reset_at > now:
            until, source = reset_at + RESET_MARGIN, "message"
        else:
            until = now + timedelta(minutes=BACKOFF_MINUTES[min(count, len(BACKOFF_MINUTES)) - 1])
            source = "backoff"
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO provider_state(provider, blocked_until, reset_source, consecutive_limits,
                                           probe_until, last_message, updated_at)
                VALUES (?, ?, ?, ?, NULL, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET blocked_until = excluded.blocked_until,
                    reset_source = excluded.reset_source, consecutive_limits = excluded.consecutive_limits,
                    probe_until = NULL, last_message = excluded.last_message, updated_at = excluded.updated_at
                """,
                (self.provider, _fmt(until), source, count, message[:1000], _fmt(now)),
            )
        return until

    def record_success(self) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM provider_state WHERE provider = ?", (self.provider,))

    def release_probe(self) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE provider_state SET probe_until = NULL WHERE provider = ?", (self.provider,)
            )


@dataclass(frozen=True)
class Guarded:
    """게이트를 거친 provider 호출 결과. value가 None이면 한도 대기."""

    value: object | None
    wait_until: datetime | None = None
    error: str | None = None


def guarded_call(gate: QuotaGate | None, fn: Callable[[], object]) -> Guarded:
    """한도 게이트를 확인하고 fn을 호출한다.

    - 차단 중이면 fn을 부르지 않는다.
    - QuotaExceededError → 상태 기록 후 대기 결과 반환
    - 그 밖의 ProviderError(인증 포함) → probe 점유만 풀고 다시 던진다
    """
    from cra.config import redact
    from cra.review.provider import ProviderError, QuotaExceededError

    if gate is not None:
        acq = gate.acquire()
        if not acq.allowed:
            return Guarded(None, acq.until)
    try:
        value = fn()
    except QuotaExceededError as e:
        msg = redact(str(e))
        until = gate.record_limit(msg, e.reset_at) if gate else None
        return Guarded(None, until, msg)
    except ProviderError:
        if gate is not None:
            gate.release_probe()
        raise
    if gate is not None:
        gate.record_success()
    return Guarded(value)

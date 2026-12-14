"""rate_limit: миллисекундный reset, честное ожидание Retry-After, cooldown.

Три дефекта:
  (a) X-RateLimit-Reset в мс (>= 1e12) считался unix-секундами — last
      улетал на тысячелетия, бакет никогда не пополнялся;
  (b) path fetch спал min(wait,30) ОДИН раз и слал запрос, не израсходовав
      токен — штраф Retry-After не соблюдался;
  (c) _bucket() пересоздавал бакет при втором спеке с другим rps на том же
      хосте, стирая активный cooldown.

Чистая логика, фейковые часы: никаких реальных sleep > 0.01 c и сети.
"""
import pytest

from redcat.collection import rate_limit


class FakeTime:
    """Фейковые часы: monotonic/time/sleep двигают логическое время."""

    def __init__(self, start=1_000.0):
        self.t = start

    def monotonic(self):
        return self.t

    def time(self):
        return self.t

    def sleep(self, sec):
        self.t += max(0.0, float(sec))


@pytest.fixture()
def clock(monkeypatch):
    ft = FakeTime(start=1_700_000_000.0)
    monkeypatch.setattr(rate_limit, "time", ft)
    return ft


def test_millisecond_reset_is_not_read_as_unix_seconds(clock):
    reset_ms = int((clock.time() + 2) * 1000)   # ~1.7e12
    got = rate_limit.parse_retry_after({"X-RateLimit-Reset": str(reset_ms)})
    assert 1.5 <= got <= 2.5, got   # ~2 секунды, а не тысячелетие


def test_ms_penalty_refills_within_seconds(clock):
    penalty = rate_limit.parse_retry_after(
        {"X-RateLimit-Reset": str(int((clock.time() + 1) * 1000))})
    b = rate_limit.TokenBucket(2.0)
    b.on_rate_limit(penalty)
    waited = rate_limit.wait_until_allowed(
        b.try_consume, clock.sleep, cap_sec=60.0, monotonic=clock.monotonic)
    assert waited <= 2.0, waited  # ~1с штрафа + 1/rate, не зависание


def test_retry_after_5_honoured_and_token_consumed(clock):
    b = rate_limit.TokenBucket(1.0)
    b.on_rate_limit(5.0)   # Retry-After: 5
    waited = rate_limit.wait_until_allowed(
        b.try_consume, clock.sleep, cap_sec=60.0, monotonic=clock.monotonic)
    assert waited >= 5.0, waited
    # токен реально израсходован: сразу повторно нельзя идти
    assert b.try_consume() > 0.0


def test_second_spec_rps_keeps_host_cooldown(clock):
    lim = rate_limit.HostRateLimiters(default_rps=0.0)
    url = "https://h.example/x"
    lim.on_rate_limit(url, 5.0, rps=1.0)   # cooldown хоста
    w = lim.try_consume(url, rps=2.0)      # другой rps, тот же хост
    assert w > 0.0, "смена rps создала новый бакет и обнулила cooldown"


def test_wait_until_allowed_respects_cap(clock):
    # бакет навсегда закрыт (гигантский штраф) — ожидание упирается в потолок
    b = rate_limit.TokenBucket(1.0)
    b.on_rate_limit(1_000_000.0)
    waited = rate_limit.wait_until_allowed(
        b.try_consume, clock.sleep, cap_sec=30.0, monotonic=clock.monotonic)
    assert waited <= 30.0, waited

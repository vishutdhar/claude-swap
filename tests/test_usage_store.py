"""Tests for the per-account usage store."""

from __future__ import annotations

import errno
import json
import os
import time
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_swap import oauth, poll_policy, usage_store
from claude_swap.usage_store import (
    BACKOFF_BASE_S,
    BACKOFF_CAP_S,
    CLAIM_TTL_S,
    RATE_LIMIT_TRUST_MAX_AGE_S,
    SERVE_TTL_S,
    STALE_OK_S,
    TRUST_MAX_AGE_S,
    FetchRecord,
    UsageEntry,
    UsageStore,
    due_candidate,
    with_sentinel,
)

IDENT = {"1": ("a@x.com", ""), "2": ("b@x.com", "org-2")}
USAGE = {"five_hour": {"pct": 25.0}, "seven_day": {"pct": 10.0}}


class FakeClock:
    def __init__(self, start: float = 1_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def store(tmp_path, clock):
    return UsageStore(tmp_path / "cache", clock=clock)


class TestSchema:
    def test_empty_when_missing(self, store):
        entries = store.entries(IDENT)
        assert entries["1"] == UsageEntry()
        assert entries["1"].decision_value() is None

    def test_versionless_legacy_snapshot_ignored(self, store):
        store.path.parent.mkdir(parents=True)
        store.path.write_text(
            json.dumps({"timestamp": 123, "data": {"1": USAGE}}), encoding="utf-8"
        )
        assert store.entries(IDENT)["1"].last_good is None

    def test_corrupt_file_ignored(self, store):
        store.path.parent.mkdir(parents=True)
        store.path.write_text("{not json", encoding="utf-8")
        assert store.entries(IDENT)["1"] == UsageEntry()

    def test_round_trip(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        raw = json.loads(store.path.read_text(encoding="utf-8"))
        assert raw["schemaVersion"] == 2
        row = raw["accounts"]["1"]
        assert row["email"] == "a@x.com"
        assert row["lastGood"] == USAGE
        assert row["fetchedAt"] == clock.now
        entry = store.entries(IDENT)["1"]
        assert entry.last_good == USAGE
        assert entry.age_s == 0.0
        assert entry.decision_value() == USAGE


class TestStaleOnError:
    def test_failure_preserves_last_good(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(60)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.last_good == USAGE
        assert entry.age_s == 60.0
        assert entry.last_error == "http-429"
        assert entry.consecutive_failures == 1
        # Still trusted for decisions while within STALE_OK_S.
        assert entry.decision_value() == USAGE

    def test_too_stale_is_unknown_for_decisions(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(STALE_OK_S + 1)
        entry = store.entries(IDENT)["1"]
        assert entry.decision_value() is None
        # ... but display still sees the measurement + its age.
        assert entry.last_good == USAGE
        assert entry.age_s == STALE_OK_S + 1

    def test_success_clears_failure_state(self, store, clock):
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        clock.advance(5)
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.consecutive_failures == 0
        assert entry.last_error is None
        assert entry.backoff_until is None
        assert entry.decision_value() == USAGE

    def test_success_with_no_windows(self, store):
        store.record({"1": FetchRecord(usage=None)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.last_error is None
        assert entry.fetched_at is not None
        assert entry.decision_value() is None


class TestExtendedTrust:
    """Deliberate staleness (failure state, scheduler cadence) stays trusted."""

    def test_in_backoff_past_stale_ok_is_still_trusted(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(STALE_OK_S)
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=480.0)}, IDENT
        )
        clock.advance(60)
        entry = store.entries(IDENT)["1"]
        assert entry.age_s > STALE_OK_S
        assert entry.in_backoff(clock.now)
        assert entry.trust_extended
        assert entry.decision_value() == USAGE

    def test_failure_state_after_backoff_expiry_is_still_trusted(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(60)
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        clock.advance(BACKOFF_BASE_S + STALE_OK_S)  # backoff long expired
        entry = store.entries(IDENT)["1"]
        assert not entry.in_backoff(clock.now)
        assert entry.decision_value() == USAGE

    def test_within_poll_plan_past_stale_ok_is_trusted(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.set_poll_plan({"1": (clock.now + 600.0, 600.0)}, IDENT)
        clock.advance(400)
        entry = store.entries(IDENT)["1"]
        assert entry.consecutive_failures == 0
        assert entry.decision_value() == USAGE
        # Once overdue, the staleness is no longer scheduler-chosen.
        clock.advance(250)
        assert store.entries(IDENT)["1"].decision_value() is None

    def test_trust_ceiling_wins_over_non_429_failure_state(self, store, clock):
        # A non-429 failure (timeout/network) past the general ceiling reads as
        # unknown: such an error is no evidence the last_good still holds, so
        # the unknown-path machinery must take back over.
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        clock.advance(TRUST_MAX_AGE_S + 1)
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.consecutive_failures == 2
        assert entry.decision_value() is None

    def _usage_resetting_at(self, clock, seconds_ahead):
        from datetime import datetime, timezone

        iso = (
            datetime.fromtimestamp(clock.now + seconds_ahead, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        return {
            "five_hour": {"pct": 25.0, "resets_at": iso},
            "seven_day": {"pct": 10.0, "resets_at": iso},
        }

    def test_429_staleness_trusted_until_window_reset(self, store, clock):
        # A usage-endpoint 429 throttles polling; it does NOT move the account's
        # real windows. Usage only rises within a window (monotone until reset),
        # so last_good is a valid lower bound — trust it up to its reset, as long
        # as that reset is within the client-side ceiling. Reset inside the
        # ceiling → trusted right up to it, past the general TRUST_MAX_AGE_S.
        reset_ahead = (TRUST_MAX_AGE_S + RATE_LIMIT_TRUST_MAX_AGE_S) / 2  # < ceiling
        usage = self._usage_resetting_at(clock, reset_ahead)
        store.record({"1": FetchRecord(usage=usage)}, IDENT)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        clock.advance(TRUST_MAX_AGE_S + 1)  # past the general ceiling...
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.trust_extended
        assert entry.decision_value() == usage  # ...but before the reset

    def test_429_staleness_expires_at_window_reset(self, store, clock):
        # Once the window has reset, usage is zeroed and last_good is obsolete —
        # it reads as unknown so the unknown-path machinery takes over. This is
        # the natural, data-driven bound (no fixed clock): trust ends exactly
        # when the measured value can no longer hold.
        usage = self._usage_resetting_at(clock, 600.0)  # resets in 10 min
        store.record({"1": FetchRecord(usage=usage)}, IDENT)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        clock.advance(601.0)  # past the window reset
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.decision_value() is None
        assert entry.last_good == usage  # display still sees it

    def test_429_staleness_without_reset_info_falls_back_to_ceiling(
        self, store, clock
    ):
        # Older stored data may carry no resets_at. Fall back to the fixed
        # rate-limit ceiling so such an entry still can't be trusted forever.
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)  # no resets_at
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        clock.advance(TRUST_MAX_AGE_S + 1)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        assert store.entries(IDENT)["1"].decision_value() == USAGE  # within
        clock.advance(RATE_LIMIT_TRUST_MAX_AGE_S)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        assert store.entries(IDENT)["1"].decision_value() is None  # past cap


class TestRateLimitTrustBounds:
    """The 429-stale trust must be bounded even with reset metadata present:
    (a) clamped to a client-side ceiling so a far-future/malformed resets_at
    can't grant indefinite trust, (b) keyed on the EARLIEST future reset (any
    relevant window reset invalidates the snapshot), and (c) robust to partial
    metadata (a window missing resets_at must not let a longer window's reset
    override the ceiling).
    """

    def _usage(self, clock, five_h_ahead, seven_d_ahead):
        from datetime import datetime, timezone

        def iso(ahead):
            if ahead is None:
                return None
            return (
                datetime.fromtimestamp(clock.now + ahead, tz=timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )

        five = {"pct": 25.0}
        if five_h_ahead is not None:
            five["resets_at"] = iso(five_h_ahead)
        seven = {"pct": 10.0}
        if seven_d_ahead is not None:
            seven["resets_at"] = iso(seven_d_ahead)
        return {"five_hour": five, "seven_day": seven}

    def test_far_future_reset_is_clamped_to_the_ceiling(self, store, clock):
        # A malformed/far-future resets_at (year 2099) must NOT grant unbounded
        # trust: the client-side ceiling caps it.
        far = 10 * 365 * 24 * 3600.0  # ~10 years
        usage = self._usage(clock, far, far)
        store.record({"1": FetchRecord(usage=usage)}, IDENT)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        clock.advance(RATE_LIMIT_TRUST_MAX_AGE_S + 1)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        # past the ceiling → no longer trusted, despite the far-future reset
        assert store.entries(IDENT)["1"].decision_value() is None

    def test_trust_keys_on_earliest_future_reset(self, store, clock):
        # 5h resets soon, 7d resets far ahead. The snapshot is invalid once the
        # SOONER window rolls over (usage zeroes there), so trust must end at the
        # earliest reset, not the latest.
        usage = self._usage(clock, 600.0, 100 * 3600.0)  # 5h: 10min, 7d: far
        store.record({"1": FetchRecord(usage=usage)}, IDENT)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        clock.advance(601.0)  # past the 5h reset, long before the 7d one
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        assert store.entries(IDENT)["1"].decision_value() is None

    def test_partial_metadata_still_bounded_by_ceiling(self, store, clock):
        # 5h has NO resets_at (a shape the server actually sends); 7d resets far
        # ahead. The missing-reset window must not let the far 7d reset grant
        # near-unbounded trust — the ceiling still applies.
        usage = self._usage(clock, None, 100 * 3600.0)
        store.record({"1": FetchRecord(usage=usage)}, IDENT)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        clock.advance(RATE_LIMIT_TRUST_MAX_AGE_S + 1)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        assert store.entries(IDENT)["1"].decision_value() is None

    def test_ceiling_wins_when_reset_is_beyond_it(self, store, clock):
        # Reset farther out than the ceiling: trusted up to the ceiling, then
        # unknown — the ceiling, not the reset, is the bound.
        usage = self._usage(
            clock, RATE_LIMIT_TRUST_MAX_AGE_S * 3, RATE_LIMIT_TRUST_MAX_AGE_S * 3
        )
        store.record({"1": FetchRecord(usage=usage)}, IDENT)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        clock.advance(RATE_LIMIT_TRUST_MAX_AGE_S - 60)  # just inside the ceiling
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        assert store.entries(IDENT)["1"].decision_value() == usage
        clock.advance(120)  # now just past the ceiling
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        assert store.entries(IDENT)["1"].decision_value() is None


class TestBackoff:
    def test_exponential_backoff(self, store, clock):
        expected = [30.0, 60.0, 120.0, 240.0, 480.0, 600.0, 600.0]
        for i, want in enumerate(expected):
            store.record({"1": FetchRecord(error="http-500")}, IDENT)
            entry = store.entries(IDENT)["1"]
            assert entry.consecutive_failures == i + 1
            assert entry.backoff_until == pytest.approx(clock.now + want)
            clock.advance(want + 1)

    def test_backoff_cap(self):
        assert usage_store._failure_backoff_s(50, None) == BACKOFF_CAP_S

    def test_huge_failure_count_does_not_overflow(self):
        # A permanently failing account increments consecutiveFailures forever;
        # past 1024 failures 2**(n-1) no longer converts to float and the old
        # code raised OverflowError before min() could cap it — killing every
        # subsequent tick (the crash also stopped the state write, so the
        # counter never moved and the loop errored forever).
        assert usage_store._failure_backoff_s(1025, None) == BACKOFF_CAP_S
        assert usage_store._failure_backoff_s(10_000, 90.0) == BACKOFF_CAP_S

    def test_record_failure_on_saturated_counter_does_not_raise(self, store, clock):
        store.path.parent.mkdir(parents=True)
        store.path.write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "accounts": {
                        "1": {
                            "email": "a@x.com",
                            "consecutiveFailures": 1024,
                            "lastError": "refresh-failed",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        store.record({"1": FetchRecord(error="refresh-failed")}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.consecutive_failures == 1025
        assert entry.backoff_until == pytest.approx(clock.now + BACKOFF_CAP_S)

    def test_retry_after_is_the_floor(self, store, clock):
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=90.0)}, IDENT
        )
        entry = store.entries(IDENT)["1"]
        # First failure computes 30s, but the server asked for 90s — honored as
        # the floor. No margin below BACKOFF_CAP_S: there our own curve already
        # governs, and adding to a short ask would overtake it.
        assert entry.backoff_until == pytest.approx(clock.now + 90.0)
        assert entry.in_backoff(clock.now + 89)
        assert not entry.in_backoff(clock.now + 91)

    def test_own_curve_may_exceed_retry_after(self):
        assert usage_store._failure_backoff_s(5, 10.0) == pytest.approx(480.0)
        assert BACKOFF_BASE_S * 2**4 == 480.0

    def test_edge_429_backoff_floors_at_edge_backoff(self, store, clock):
        # "Retry-After: 0" is the saturated-window edge: the token's rolling
        # hour is full and frees only as old requests age out, so even the
        # first backoff waits EDGE_BACKOFF_S; the exponential curve may push
        # past it, capped at BACKOFF_CAP_S.
        expected = [300.0, 300.0, 300.0, 300.0, 480.0, 600.0, 600.0]
        for i, want in enumerate(expected):
            store.record(
                {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
            )
            entry = store.entries(IDENT)["1"]
            assert entry.consecutive_failures == i + 1
            assert entry.backoff_until == pytest.approx(clock.now + want)
            clock.advance(want + 1)

    def test_a_non_429_retry_after_zero_does_not_take_the_saturated_edge(
        self, store, clock
    ):
        """I-4 (round-10 review): `retry_after_s == 0` used to return before
        the `rate_limited` arm split, so ANY error carrying `Retry-After: 0`
        (e.g. a Cloudflare 503 "retry now") took the 429-only saturated-edge
        floor (EDGE_BACKOFF_S=300s) meant for a rate-limited token's full
        rolling hour. `_classify_usage_error` (oauth.py) parses Retry-After
        for any HTTPError code, not just 429, so this is reachable. A 503
        asking to be retried immediately should fall through to the plain
        exponential curve instead, same as no Retry-After header at all.
        """
        store.record(
            {"1": FetchRecord(error="http-503", retry_after_s=0.0)}, IDENT
        )
        entry = store.entries(IDENT)["1"]
        # 30s: BACKOFF_BASE_S at failures=1, the plain curve — NOT 300s
        # (EDGE_BACKOFF_S), which is the 429-only saturated-edge floor.
        assert entry.backoff_until == pytest.approx(clock.now + 30.0)

    def test_retry_after_floor_is_capped(self):
        # A pathological Retry-After can never park an account for hours.
        assert usage_store._failure_backoff_s(1, 50000.0) == pytest.approx(
            usage_store.RETRY_AFTER_FLOOR_CAP_S
        )

    def test_hour_scale_retry_after_honored(self):
        # The usage endpoint's burst block spans its ~1h rolling window and the
        # server's Retry-After counts that down to a fixed deadline (measured;
        # probing does not re-arm it). Capping it to minutes just re-probes two
        # or three times inside a block that lasts the full window anyway —
        # wasted requests — so an hour-scale Retry-After is honored whole, plus
        # the margin, up to the safety cap.
        assert usage_store._failure_backoff_s(1, 3600.0) == pytest.approx(4500.0)
        assert usage_store.RETRY_AFTER_FLOOR_CAP_S >= 4500.0

    def test_hour_scale_margin_clears_the_measured_re_block_band(self):
        # Honoring Retry-After *exactly* puts the retry on the deadline itself,
        # where the server is not reliably ready: measured over this machine's
        # log (re-measured 2026-08-03, round 8, method in the
        # RETRY_AFTER_MARGIN_S comment), 20 of 35 block lapses re-blocked
        # within 900s of their own deadline (+2s … +887s) and each cost a
        # fresh full hour, while the next one after that is +1004s. ("20 of
        # 35", not "of 38": 3 of the 38 raw gaps are negative — not a uniform
        # mechanism (per-gap detail in the RETRY_AFTER_MARGIN_S comment) —
        # excluded from both numerator and denominator so the fraction stays
        # apples-to-apples; the prior "21 of 36"/"2 of 38" figures here
        # reproduce too, on the OTHER of two equally-valid readings — round 8
        # switched readings, it did not correct a non-reproducing figure; see
        # the RETRY_AFTER_MARGIN_S comment for which reading and why.) On the
        # hour-scale block that produced that evidence,
        # the margin must clear the whole 900s band (13s of clearance:
        # 900 - 887).
        assert usage_store._failure_backoff_s(1, 3600.0) - 3600.0 >= 900.0

    def test_a_short_accurate_block_is_not_inflated(self):
        # The re-block evidence is entirely hour-scale (40 of 41 blocks
        # opened at exactly 3600, re-measured 2026-08-03), while short blocks
        # were separately measured as accurate — Retry-After 300 meant a
        # 300s block. Inflating those on no
        # evidence is still wrong; the margin now stays off them by applying
        # only ABOVE BACKOFF_CAP_S (strictly — an ask OF exactly that is what
        # the saturated curve already waits) rather than by scaling with the ask.
        assert usage_store._failure_backoff_s(1, 300.0) == 300.0
        assert usage_store._failure_backoff_s(1, 3600.0) - 3600.0 == 900.0
        # The boundary itself, both sides. The > / >= mutation at
        # BACKOFF_CAP_S is caught by two tests: this boundary check (which is
        # why it earns its keep — a direct failure here says exactly what
        # broke) and, independently,
        # TestAdaptiveScheduler::test_consume_first_stale_target_holds_then_switches
        # — an unrelated scheduler test whose failure message says nothing
        # about backoff.
        cap = usage_store.BACKOFF_CAP_S
        assert usage_store._failure_backoff_s(1, cap) == cap
        assert usage_store._failure_backoff_s(1, cap + 1.0) == cap + 1.0 + 900.0

    def test_margin_survives_a_mid_block_observation(self):
        # The margin exists to land past a FIXED deadline, and Retry-After is a
        # countdown to it — so what the server reports depends on WHEN we ask.
        # The budget is account-scoped, so a second machine polling into a block
        # another one opened sees only the remainder: that is the normal case,
        # not an edge (34 of 75 observed 429s were mid-block, re-measured
        # 2026-08-03, round 8, method in the RETRY_AFTER_MARGIN_S comment).
        # A margin
        # computed as a FRACTION of the remainder shrinks toward zero as the
        # deadline nears — the 0.25 fraction this replaces made a 1800s
        # remainder land +450s and a 900s remainder land +225s, both inside
        # the measured +2s..+887s re-block band. An absolute margin does not
        # decay.
        for remaining in (3600.0, 1800.0, 900.0):
            overshoot = usage_store._failure_backoff_s(1, remaining) - remaining
            assert overshoot >= 900.0, (
                f"Retry-After {remaining}s lands {overshoot:.0f}s past the "
                "deadline, inside the measured re-block band"
            )

    def test_a_429_wait_is_the_deadline_plus_the_margin(self):
        """The wait comes from the server's deadline, and nothing trims it.

        An earlier revision passed a `trust_expires_in_s` and cut the ask back
        to the deadline when the 429 trust expired first, reasoning that the
        extra 900s bought blindness and no freshness. Measured, that trim can
        never salvage the trust it is named for — its precondition is
        `trust < ask` and the floor keeps `wait >= ask`, so the row is
        untrusted at release either way. Over 180 reachable reset offsets it
        fired 35 times and salvaged trust 0 times, and at every one of them
        BOTH waits released with the row unknown.

        What it did do is drop the wait onto the deadline, which is where the
        measured evidence says we re-block 10 of 19 times for a fresh hour (as
        measured when this was derived — the re-block fraction has since
        moved to 20 of 35, re-measured 2026-08-03, method corrected round 8;
        this episode model concerns the removed 429 trust-trim, out of the
        live path, and is not re-derived at the new fraction). Episode model
        on the original number, 3600 runs:

            with the trim    blind 1148s   requests 1.21
            without it       blind  550s   requests 1.00

        So the parameter is gone and the margin applies to every hour-scale
        429 wait.
        """
        for ask in (3601.0, 3600.0, 4000.0):
            wait = usage_store._failure_backoff_s(1, ask, rate_limited=True)
            expected = min(
                ask + usage_store.RETRY_AFTER_MARGIN_S,
                usage_store.RETRY_AFTER_FLOOR_CAP_S,
            )
            assert wait == expected, (
                f"ask {ask} -> wait {wait}, expected {expected}"
            )

    def test_the_cap_sits_inside_the_trust_it_relies_on(self):
        """The cap has a floor test and no ceiling; the ceiling is the invariant.

        `RETRY_AFTER_FLOOR_CAP_S`'s own comment justifies the 429-only margin
        with "a 4500s wait sits comfortably inside its own trust"
        (RATE_LIMIT_TRUST_MAX_AGE_S = 7200). Nothing asserted it. Measured on
        this tree by mutating the constant and running the full suite, the
        inequality below admits `[4500, 7200]` — 4499 fails 12, 7201 fails 5
        (re-measured 2026-08-03: this PR added four more tests that also bind
        the constant since the "1" was first measured).

        The inequality is NOT what bounds blind time. It compares two
        constants; raising the cap to 7200 satisfies it while, at an ask of
        6300s or more (where the wait itself reaches the raised cap), more
        than doubling the blind window over consecutive blocks (6300s ->
        14400s, measured). The IDENTITY assertion below is what actually
        stops that drift, and it is the reason this test still fails at
        7200. See
        `test_consecutive_blocks_go_blind_because_fetchedAt_only_moves_on_success`.

        That leaves 2700s of slack in which the constant can drift silently, so
        the arithmetic identity its comment states ("40 of 41 observed blocks
        opened at exactly 3600, and 3600 + 900 = this" — re-measured
        2026-08-03) is pinned outright below. The inequality stays as the
        invariant that explains WHY the margin is 429-only.

        The same bound neutralises `Retry-After: inf`, which reaches
        `min(inf + 900, cap)` and is finite only because of it.
        """
        assert usage_store.RETRY_AFTER_FLOOR_CAP_S == (
            3600.0 + usage_store.RETRY_AFTER_MARGIN_S
        ), (
            f"cap {usage_store.RETRY_AFTER_FLOOR_CAP_S} is no longer the "
            "measured block (3600s) plus the margin — the inequality below "
            "admits up to 7200, so nothing else would catch the drift"
        )
        assert (
            usage_store.RETRY_AFTER_FLOOR_CAP_S
            <= usage_store.RATE_LIMIT_TRUST_MAX_AGE_S
        ), (
            f"cap {usage_store.RETRY_AFTER_FLOOR_CAP_S} exceeds the 429 trust "
            f"ceiling {usage_store.RATE_LIMIT_TRUST_MAX_AGE_S}, so a single "
            "header can park a row past the moment its own data goes unknown"
        )
        # And the wait it produces stays inside that ceiling for any ask.
        for ask in (3600.0, 4500.0, 50_000.0, 86_400.0, float("inf")):
            wait = usage_store._failure_backoff_s(1, ask, rate_limited=True)
            assert wait <= usage_store.RATE_LIMIT_TRUST_MAX_AGE_S, (
                f"ask {ask} produced a {wait}s wait, past the trust ceiling"
            )

    def test_each_arm_is_bounded_by_the_ceiling_its_own_trust_uses(self):
        """A non-429 park must never outlast TRUST_MAX_AGE_S, its own ceiling.

        `entries()` reads a non-429 row unknown once `TRUST_MAX_AGE_S` (3600s)
        elapses past the last success — that is the ceiling this arm's trust
        actually uses. Before this fix, the PARK BOUND capped every ask at
        `RETRY_AFTER_FLOOR_CAP_S` (4500s) regardless of which arm produced it,
        so a non-429 ask above 3600 parked the row past its own trust: blind
        (un-pollable AND unknown) for up to 900s — a regression this PR
        introduced against upstream/main, where `RETRY_AFTER_FLOOR_CAP_S` was
        3600, identical to `TRUST_MAX_AGE_S`, so the blind window was always
        0. The 429 arm keeps `RETRY_AFTER_FLOOR_CAP_S`, correctly inside its
        own ceiling `RATE_LIMIT_TRUST_MAX_AGE_S` (7200s).
        """
        for ask in (3601.0, 4500.0, 7200.0, 86_400.0, float("inf")):
            wait = usage_store._failure_backoff_s(1, ask, rate_limited=False)
            assert wait <= usage_store.TRUST_MAX_AGE_S, (
                f"non-429 ask {ask} produced a {wait}s park, past its own "
                f"trust ceiling {usage_store.TRUST_MAX_AGE_S}s — blind for "
                f"{wait - usage_store.TRUST_MAX_AGE_S:.0f}s"
            )
        for ask in (4500.0, 7200.0, 50_000.0, 86_400.0, float("inf")):
            wait = usage_store._failure_backoff_s(1, ask, rate_limited=True)
            assert wait <= usage_store.RATE_LIMIT_TRUST_MAX_AGE_S, (
                f"429 ask {ask} produced a {wait}s park, past the 429 trust "
                f"ceiling {usage_store.RATE_LIMIT_TRUST_MAX_AGE_S}s"
            )

    def test_a_soon_resetting_window_can_end_trust_before_the_429_wait_releases(
        self, store, clock
    ):
        """The other half of the bound: `min(earliest reset, age-ceiling)`.

        `test_the_cap_sits_inside_the_trust_it_relies_on` only pins the
        age-ceiling half (RATE_LIMIT_TRUST_MAX_AGE_S = 7200) — it never gives
        `last_good` a `resets_at`, so `_earliest_reset` is always None there
        and only the ceiling can bind. Trust actually ends at
        `min(earliest reset, fetched_at + ceiling)`, and a 5h window that
        resets sooner than that ends it first.

        Retry-After 3600 -> a 429 wait released at +4500s (measured in
        `test_hour_scale_retry_after_honored`). Here the 5h window resets at
        +1800s, well before that release: the row goes untrusted while still
        in backoff (un-pollable AND unknown at once) — a blind gap that
        exists and is bounded, not the "sits comfortably inside its own
        trust" the old comment claimed.

        The reset is fixed at +1800s, not +3600s: at +3600s the reset lands
        exactly on `TRUST_MAX_AGE_S`, where this test's own branch (the 429
        trust bound, `_rate_limited_trust_ok`) and the general age-ceiling
        branch (`age_s <= TRUST_MAX_AGE_S`) give identical answers at all
        three instants this test checks — a mutation that routes 429 rows
        through the general branch (`if row.get("lastError") == "http-429"`
        -> `if False`) survives here even though it kills 8 tests elsewhere.
        +1800 makes the two branches disagree (confirmed: MUT-D reads
        `decision_value() == usage` at t0+1801 instead of `None`), so this
        test now actually depends on the 429-specific trust path it exists
        to pin.
        """
        from datetime import datetime, timezone

        def iso(ahead):
            return (
                datetime.fromtimestamp(clock.now + ahead, tz=timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )

        usage = {
            "five_hour": {"pct": 25.0, "resets_at": iso(1800.0)},
            "seven_day": {"pct": 10.0, "resets_at": iso(100 * 3600.0)},
        }
        # Schema gotcha: the window key is "pct", not "utilization" — confirm
        # the fixture actually produces relevant windows before trusting
        # anything measured against it.
        assert oauth.relevant_windows(usage, ()) != []

        store.record({"1": FetchRecord(usage=usage)}, IDENT)
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, IDENT
        )
        wait = usage_store._failure_backoff_s(1, 3600.0, rate_limited=True)
        assert wait == pytest.approx(4500.0)

        clock.advance(1799.0)  # just before the 5h reset
        entry = store.entries(IDENT)["1"]
        assert entry.in_backoff(clock.now)
        assert entry.decision_value() == usage

        clock.advance(2.0)  # just past the 5h reset, still well inside backoff
        entry = store.entries(IDENT)["1"]
        assert entry.in_backoff(clock.now)  # still can't be re-polled...
        assert entry.decision_value() is None  # ...and already unknown

        clock.advance(wait - 1801.0)  # past the wait's release
        entry = store.entries(IDENT)["1"]
        assert not entry.in_backoff(clock.now)
        assert entry.decision_value() is None

    def test_consecutive_blocks_go_blind_because_fetchedAt_only_moves_on_success(
        self, store, clock
    ):
        """The blind gap is bounded PER BLOCK, never across a chain of them.

        The 429 comment presents the un-pollable-and-unknown window as caused
        by "a window that resets before the ceiling". That is one way in. The
        age-ceiling half opens the same gap with NO early reset at all, because
        `record()` writes `fetchedAt` only when `rec.error is None`
        (usage_store.py, the success branch) — a chain of failed blocks never
        refreshes it, so trust keeps expiring against the FIRST success while
        each new block adds another full wait. Driven through the real
        `store.record()`/`store.entries()` round trip, not a hand-rolled
        stand-in, so a regression in the success-only write actually fails
        this test.

        Measured here with far-future resets only, so `_earliest_reset` can
        never bind and only the ceiling can:

            block 1  wait [    0,  4500]  trust ends 7200  blind      0s
            block 2  wait [ 4500,  9000]  trust ends 7200  blind   1800s
            block 3  wait [ 9000, 13500]  trust ends 7200  blind   4500s

        By block 3 the row is blind for the ENTIRE wait. `cap <= TRUST` says
        nothing about this: it bounds ONE wait against the ceiling, and the
        ceiling does not move.

        WHY THIS IS A TEST AND NOT A COMMENT FIX. The inequality in
        `test_the_cap_sits_inside_the_trust_it_relies_on` admits [4500, 7200],
        and at 7200 an ask of 6300s or more drives the wait itself to 7200,
        taking the same three blocks from 6300s to 14400s blind — 2.3x. What
        actually stops that drift is the IDENTITY assertion
        (`cap == 3600 + MARGIN`) in that same test, not the inequality the
        comment reasons from. Pin the consequence directly so the bound is
        argued from blind time rather than from a constant comparison that
        does not imply it.
        """
        import datetime

        def iso(t):
            return (
                datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )

        far = 10 ** 9
        last_good = {
            "five_hour": {"pct": 25.0, "resets_at": iso(far)},
            "seven_day": {"pct": 10.0, "resets_at": iso(far)},
        }
        # NON-VACUITY: with an empty window list every trust question answers
        # the same way and the test proves nothing. The schema key is `pct`,
        # not `utilization` — a probe using the wrong one returned [] here and
        # read as green.
        assert oauth.relevant_windows(last_good, ()) != []
        assert usage_store._earliest_reset(last_good) is not None

        # ONE success establishes fetchedAt; every record() after this is a
        # 429 failure, so a chain of them must never move it again.
        store.record({"1": FetchRecord(usage=last_good)}, IDENT)
        fetched_at = store.entries(IDENT)["1"].fetched_at

        blind_per_block = []
        for _ in range(3):
            store.record(
                {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, IDENT
            )
            entry = store.entries(IDENT)["1"]
            assert entry.fetched_at == fetched_at, (
                "a failed record() moved fetchedAt — the chain premise this "
                "test pins no longer holds"
            )
            assert entry.backoff_until is not None
            block_end = entry.backoff_until
            wait = block_end - clock.now

            # Ask the REAL read model at each second-boundary of this block.
            blind = 0.0
            while clock.now < block_end:
                if store.entries(IDENT)["1"].decision_value() is None:
                    blind = block_end - clock.now
                    break
                clock.advance(60.0)
            blind_per_block.append(blind)
            clock.advance(max(block_end - clock.now, 0.0))

        assert wait == pytest.approx(4500.0)
        assert blind_per_block[0] == 0.0, (
            "the first block is supposed to sit inside its trust — if this "
            "fires, the single-block claim itself is wrong"
        )
        assert blind_per_block[1] > 0.0, (
            "a second consecutive block must show the gap the comment "
            "attributes only to an early reset"
        )
        assert blind_per_block[2] == pytest.approx(wait), (
            f"by the third block the row should be blind for the whole wait; "
            f"got {blind_per_block[2]}"
        )

    def test_the_margin_never_lifts_the_floor_cap(self):
        """`RETRY_AFTER_FLOOR_CAP_S` bounds how long a server ask can park us.

        The margin is added INSIDE that cap, so a pathological header cannot
        buy itself an extra 900s on top.
        """
        huge = 86_400.0
        wait = usage_store._failure_backoff_s(1, huge, rate_limited=True)
        assert wait <= usage_store.RETRY_AFTER_FLOOR_CAP_S, (
            f"a {huge:.0f}s ask produced a {wait:.0f}s wait — the trim wrote "
            "the ask straight through the cap that bounds it"
        )

    def test_short_asks_stay_on_our_own_curve(self):
        # Below BACKOFF_CAP_S the margin deliberately does not apply: our own
        # saturated curve already waits longer than the server asked, so adding
        # to the ask would only overtake it — test_own_curve_may_exceed_retry_after
        # and test_huge_failure_count_does_not_overflow both pin that. A block
        # whose REMAINDER has fallen under the cap therefore still retries near
        # its deadline; distinguishing that from a genuine short burst block
        # needs the row's own backoff state, not the ask, and is left to the
        # caller rather than guessed at here.
        assert usage_store._failure_backoff_s(1, 90.0) == 90.0
        assert usage_store._failure_backoff_s(10_000, 90.0) == BACKOFF_CAP_S

    def test_measured_burst_block_honored_exactly(self):
        # The real burst rule (measured 2026-07-06) sends Retry-After: 300 and
        # the block is exactly that long — honored as the floor, with no margin
        # added: 300 is under BACKOFF_CAP_S, where our own curve governs.
        assert usage_store._failure_backoff_s(1, 300.0) == pytest.approx(300.0)

    def test_park_bound_blind_window_equals_age_at_failure(self, tmp_path):
        """PIN, not fix: the PARK BOUND caps the park, never the blind window.

        The PARK BOUND (`asked = min(asked, ceiling ...)`, right below this
        test's target) compares a `now`-relative duration (`asked`) against a
        `fetchedAt`-relative ceiling (`TRUST_MAX_AGE_S` /
        `RATE_LIMIT_TRUST_MAX_AGE_S`). Those only agree when the row was
        already fresh (age 0) at the moment it failed — round-7 review found
        an earlier comment here wrongly claimed this bound closed the gap in
        general ("the blind window was always 0"); it does not, on either
        arm, and this is pre-existing upstream behaviour left open
        (documented, not fixed, in this PR — see the PARK BOUND comment).

        Driven end-to-end through the real `store.record()` /
        `entries().decision_value()`, not a hand-rolled stand-in, on the
        non-429 arm where the park cap equals TRUST_MAX_AGE_S (3600)
        exactly, so the gap is the whole story rather than diluted by 429
        trust's extra slack. `age_at_fail=0` is the CONTROL: no gap.

        The non-429 rows below are also the CONTROL for the 429-arm rows
        that follow: identical harness, only `error` differs, so any drift
        here would show the probe itself moved rather than the arm under
        test. On the 429 arm (`RETRY_AFTER_FLOOR_CAP_S` 4500 vs the non-429
        arm's `TRUST_MAX_AGE_S` 3600, both bounded by
        `RATE_LIMIT_TRUST_MAX_AGE_S` 7200) the identity `blind ==
        age_at_fail` does NOT hold -- the cap and the trust ceiling are
        different constants there, so
        `blind = age_at_fail - (ceiling - park) = age_at_fail - 2700`. This
        PR raises the 429 cap 3600 -> 4500, which moves the 429 blind onset
        900s earlier (age 3600 -> 2700) and adds a flat +900s at every age
        past that, compared to upstream. See the PARK BOUND comment.
        """
        IDENT_1 = {"1": ("a@example.com", "")}

        def blind_window(age_at_fail: float, ask: float, error: str = "http-500") -> float:
            clock = FakeClock()
            store = UsageStore(
                tmp_path / f"cache-{error}-{age_at_fail}-{ask}", clock=clock
            )
            store.record({"1": FetchRecord(usage={"five_hour": {"pct": 1.0}})}, IDENT_1)
            clock.advance(age_at_fail)
            store.record(
                {"1": FetchRecord(error=error, retry_after_s=ask)}, IDENT_1
            )
            park_end = store.entries(IDENT_1)["1"].backoff_until
            assert park_end is not None
            blind_start = None
            t = clock.now
            while t < park_end:
                clock.now = t
                entry = store.entries(IDENT_1)["1"]
                if entry.in_backoff(clock.now) and entry.decision_value() is None:
                    blind_start = t
                    break
                t += 1.0
            clock.now = park_end
            return 0.0 if blind_start is None else park_end - blind_start

        # (age_at_fail, ask, expected blind window) -- non-429 arm, also the
        # CONTROL for the 429-arm cases below.
        cases = [
            (0.0, 5000.0, 0.0),  # CONTROL: fresh at failure, no gap
            (1.0, 5000.0, 1.0),
            (120.0, 5000.0, 120.0),
            (300.0, 5000.0, 300.0),
            (1800.0, 5000.0, 1800.0),
            (3599.0, 5000.0, 3599.0),
            (300.0, 4000.0, 300.0),
            (300.0, 3600.0, 300.0),
            (300.0, 600.0, 0.0),  # park itself (600) is short: never blind
        ]
        for age_at_fail, ask, expected in cases:
            blind = blind_window(age_at_fail, ask)
            assert blind == pytest.approx(expected, abs=2.0), (
                f"age@fail={age_at_fail:.0f} ask={ask:.0f}: blind window "
                f"{blind:.0f}s, expected {expected:.0f}s"
            )

        # 429 ARM (rate_limited) -- `blind = age_at_fail - 2700`, clamped to
        # [0, park]. `ask=5000` (not 3600) is deliberate: at ask=3600 the
        # margin-adjusted ask (4500) already sits exactly on
        # RETRY_AFTER_FLOOR_CAP_S, so the row would read the same whether the
        # cap were 4500 or 7200 -- an ask above 3600 is needed for the cap to
        # actually bind and for mutation M5 (cap -> 7200) to move this test.
        rate_limited_cases = [
            (0.0, 5000.0, 0.0),  # CONTROL: fresh at failure, no gap
            (2701.0, 5000.0, 1.0),
            (3600.0, 5000.0, 900.0),
            (5000.0, 5000.0, 2300.0),
        ]
        for age_at_fail, ask, expected in rate_limited_cases:
            blind = blind_window(age_at_fail, ask, error="http-429")
            assert blind == pytest.approx(expected, abs=2.0), (
                f"[429 arm] age@fail={age_at_fail:.0f} ask={ask:.0f}: blind "
                f"window {blind:.0f}s, expected {expected:.0f}s"
            )


class TestIdentityGuard:
    def test_slot_reuse_hides_old_usage(self, store):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        rebound = {"1": ("new@x.com", "")}
        assert store.entries(rebound)["1"] == UsageEntry()

    def test_same_email_different_org_is_a_different_account(self, store):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        rebound = {"1": ("a@x.com", "org-9")}
        assert store.entries(rebound)["1"] == UsageEntry()

    def test_write_replaces_mismatched_row(self, store):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        rebound = {"1": ("new@x.com", "")}
        store.record({"1": FetchRecord(error="timeout")}, rebound)
        entry = store.entries(rebound)["1"]
        assert entry.last_good is None  # old account's data did not survive
        assert entry.consecutive_failures == 1

    def test_untouched_slots_survive_subset_writes(self, store):
        store.record(
            {"1": FetchRecord(usage=USAGE), "2": FetchRecord(usage=USAGE)}, IDENT
        )
        store.record({"1": FetchRecord(error="timeout")}, {"1": IDENT["1"]})
        assert store.entries(IDENT)["2"].last_good == USAGE


class TestClaims:
    def test_claim_marks_in_flight(self, store, clock):
        claims = store.claim(["1"], IDENT)
        entry = store.entries(IDENT)["1"]
        assert set(claims) == {"1"}
        assert entry.claimed(clock.now)
        clock.advance(CLAIM_TTL_S + 1)
        assert not store.entries(IDENT)["1"].claimed(clock.now)

    def test_legacy_last_attempt_claim_is_honored_during_schema_overlap(
        self, store, clock
    ):
        store.claim(["1"], IDENT)
        raw = json.loads(store.path.read_text())
        row = raw["accounts"]["1"]
        row.pop("claimId")
        row.pop("claimUntil")
        store.path.write_text(json.dumps(raw))

        assert store.entries(IDENT)["1"].claimed(clock.now)
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        clock.advance(11)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_claim_does_not_touch_measurement(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(100)
        store.claim(["1"], IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.last_good == USAGE
        assert entry.age_s == 100.0

    def test_live_claim_outlasts_urgent_poll_interval(self, store, clock):
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        assert set(claims) == {"1"}
        clock.advance(61)
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}

    def test_record_releases_long_claim_immediately(self, store, clock):
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        assert store.entries(IDENT)["1"].claimed(clock.now)
        assert store.record({"1": FetchRecord(usage=USAGE)}, IDENT, claims) == {"1"}
        assert not store.entries(IDENT)["1"].claimed(clock.now)

    def test_failure_releases_claim(self, store, clock):
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        assert store.record({"1": FetchRecord(error="timeout")}, IDENT, claims) == {
            "1"
        }
        entry = store.entries(IDENT)["1"]
        assert not entry.claimed(clock.now)
        assert entry.last_error == "timeout"

    def test_sentinel_releases_claim_without_persisting_state(self, store, clock):
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        claimed_at = store.entries(IDENT)["1"].last_attempt_at
        clock.advance(1)
        assert store.record(
            {"1": FetchRecord(sentinel="token expired")}, IDENT, claims
        ) == {"1"}
        entry = store.entries(IDENT)["1"]
        assert not entry.claimed(clock.now)
        assert entry.last_attempt_at == claimed_at
        assert entry.sentinel is None
        assert entry.last_good is None

    def test_expired_writer_cannot_clear_or_overwrite_new_lease(self, store, clock):
        first = store.reserve(["1"], IDENT, respect_plans=True)
        clock.advance(CLAIM_TTL_S + 1)
        second = store.reserve(["1"], IDENT, respect_plans=True)
        assert first["1"] != second["1"]

        assert store.record(
            {"1": FetchRecord(error="timeout")}, IDENT, first
        ) == set()
        entry = store.entries(IDENT)["1"]
        assert entry.claimed(clock.now)
        assert entry.last_error is None

        assert store.record(
            {"1": FetchRecord(usage=USAGE)}, IDENT, second
        ) == {"1"}
        assert store.entries(IDENT)["1"].last_good == USAGE

    def test_stale_writer_cannot_replace_a_rebound_identity(self, store, clock):
        stale_claim = store.reserve(["1"], IDENT, respect_plans=True)
        rebound = {"1": ("new@x.com", "org-new")}
        assert set(store.reserve(["1"], rebound, respect_plans=True)) == {"1"}

        assert store.record(
            {"1": FetchRecord(usage=USAGE)}, IDENT, stale_claim
        ) == set()
        entry = store.entries(rebound)["1"]
        assert entry.claimed(clock.now)
        assert entry.last_good is None

    def test_partial_records_can_reuse_their_explicit_claims(self, store):
        claims = store.reserve(["1", "2"], IDENT, respect_plans=True)
        assert store.record({"1": FetchRecord(usage=USAGE)}, IDENT, claims) == {
            "1"
        }
        assert store.entries(IDENT)["2"].claimed(store.clock())

        assert store.record({"2": FetchRecord(usage=USAGE)}, IDENT, claims) == {
            "2"
        }
        entries = store.entries(IDENT)
        assert entries["1"].last_good == USAGE
        assert entries["2"].last_good == USAGE

    def test_mixed_record_accepts_only_the_current_claim(self, store, clock):
        first = store.reserve(["1", "2"], IDENT, respect_plans=True)
        clock.advance(CLAIM_TTL_S + 1)
        second = store.reserve(["1"], IDENT, respect_plans=True)
        assert first["1"] != second["1"]

        outcomes = {
            "1": FetchRecord(error="timeout"),
            "2": FetchRecord(usage=USAGE),
        }
        assert store.record(outcomes, IDENT, first) == {"2"}
        entries = store.entries(IDENT)
        assert entries["1"].last_error is None
        assert entries["1"].claimed(clock.now)
        assert entries["2"].last_good == USAGE

    def test_unfenced_record_cannot_overwrite_a_live_claim(self, store, clock):
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        assert store.record({"1": FetchRecord(error="timeout")}, IDENT) == set()
        entry = store.entries(IDENT)["1"]
        assert entry.claimed(clock.now)
        assert entry.last_error is None
        assert store.record({"1": FetchRecord(usage=USAGE)}, IDENT, claims) == {
            "1"
        }

    def test_unfenced_record_accepts_after_a_claim_expires(self, store, clock):
        store.reserve(["1"], IDENT, respect_plans=True)
        clock.advance(CLAIM_TTL_S + 1)
        assert store.record({"1": FetchRecord(usage=USAGE)}, IDENT) == {"1"}
        entry = store.entries(IDENT)["1"]
        assert entry.last_good == USAGE
        assert not entry.claimed(clock.now)

    def test_credential_refresh_revokes_an_old_fetch_claim(self, store, clock):
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        store.clear_dead_token(["1"], IDENT)
        assert store.record(
            {"1": FetchRecord(error="invalid_grant")}, IDENT, claims
        ) == set()
        entry = store.entries(IDENT)["1"]
        assert not entry.claimed(clock.now)
        assert not entry.token_dead()
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_success_commits_its_new_plan_without_a_duplicate_window(
        self, store, clock
    ):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.set_poll_plan({"1": (clock.now + 60.0, 60.0)}, IDENT)
        clock.advance(61)
        claims = store.reserve(["1"], IDENT, respect_plans=False)
        assert set(claims) == {"1"}

        next_poll = clock.now + 300.0
        store.record(
            {"1": FetchRecord(usage=USAGE)},
            IDENT,
            claims,
            {"1": (next_poll, 300.0)},
        )
        entry = store.entries(IDENT)["1"]
        assert entry.next_poll_at == next_poll
        assert entry.poll_interval_s == 300.0
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}


class TestSentinels:
    def test_sentinel_record_is_a_store_noop(self, store):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.record({"1": FetchRecord(sentinel="token expired")}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.sentinel is None  # never persisted
        assert entry.last_good == USAGE

    def test_refused_credential_stamp_rides_a_sentinel(self, store):
        """The one thing a sentinel persists: which access token a live
        session's fetch was refused with. Kept across plain sentinels,
        cleared by a success."""
        store.record(
            {"1": FetchRecord(sentinel="token expired", rejected_fp="sha256-at:abc")},
            IDENT,
        )
        assert store.entries(IDENT)["1"].rejected_fingerprint == "sha256-at:abc"
        store.record({"1": FetchRecord(sentinel="token expired")}, IDENT)
        assert store.entries(IDENT)["1"].rejected_fingerprint == "sha256-at:abc"
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        assert store.entries(IDENT)["1"].rejected_fingerprint is None

    def test_overlay_wins_decisions_but_not_display(self, store):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        entry = with_sentinel(store.entries(IDENT)["1"], "token expired")
        assert entry.decision_value() == "token expired"
        assert entry.last_good == USAGE  # display can still show last-seen

    def test_with_sentinel_none_is_identity(self):
        entry = UsageEntry(last_good=USAGE)
        assert with_sentinel(entry, None) is entry


class TestFreshness:
    def test_fresh_within_serve_ttl(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.fresh(clock.now)
        assert entry.fresh(clock.now + SERVE_TTL_S)
        assert not entry.fresh(clock.now + SERVE_TTL_S + 1)


class TestPollPlan:
    def test_set_and_read_poll_plan(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.set_poll_plan({"1": (clock.now + 120.0, 120.0)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.next_poll_at == clock.now + 120.0
        assert entry.poll_interval_s == 120.0
        assert entry.last_good == USAGE  # untouched

    def test_poll_plan_clear(self, store, clock):
        store.set_poll_plan({"1": (clock.now + 120.0, 120.0)}, IDENT)
        store.set_poll_plan({"1": (None, None)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.next_poll_at is None
        assert entry.poll_interval_s is None


class TestDueCandidate:
    """The auto engine's one-alternate-per-tick candidate pick."""

    NOW = 1_000_000.0

    def test_missing_entry_is_most_due(self):
        entries = {"3": UsageEntry(fetched_at=self.NOW - 60, age_s=60.0)}
        assert due_candidate(["2", "3"], entries, self.NOW) == "2"

    def test_never_fetched_beats_fetched(self):
        entries = {
            "2": UsageEntry(fetched_at=self.NOW - 999, age_s=999.0),
            "3": UsageEntry(),  # row exists but never fetched
        }
        assert due_candidate(["2", "3"], entries, self.NOW) == "3"

    def test_stalest_fetched_wins(self):
        entries = {
            "2": UsageEntry(fetched_at=self.NOW - 60, age_s=60.0),
            "3": UsageEntry(fetched_at=self.NOW - 300, age_s=300.0),
        }
        assert due_candidate(["2", "3"], entries, self.NOW) == "3"

    def test_sentinel_accounts_skipped(self):
        entries = {"2": UsageEntry(sentinel="api-key")}
        assert due_candidate(["2"], entries, self.NOW) is None

    def test_backoff_skipped_until_it_expires(self):
        entries = {"2": UsageEntry(backoff_until=self.NOW + 10)}
        assert due_candidate(["2"], entries, self.NOW) is None
        assert due_candidate(["2"], entries, self.NOW + 11) == "2"

    def test_future_next_poll_at_skipped(self):
        entries = {
            "2": UsageEntry(fetched_at=self.NOW - 300, next_poll_at=self.NOW + 60),
            "3": UsageEntry(fetched_at=self.NOW - 60),
        }
        # "2" is stalest but not yet due per auto's learned plan → "3" wins.
        assert due_candidate(["2", "3"], entries, self.NOW) == "3"

    def test_reset_parked_exhausted_plan_is_due_for_repair(self):
        exhausted = {"seven_day": {"pct": 100.0}}
        entries = {
            "2": UsageEntry(
                last_good=exhausted,
                fetched_at=self.NOW - 400,
                age_s=400.0,
                next_poll_at=self.NOW + 86_400,
                poll_interval_s=300.0,
            )
        }
        assert due_candidate(["2"], entries, self.NOW) == "2"

    def test_bounded_exhausted_plan_is_not_due_early(self):
        exhausted = {"seven_day": {"pct": 100.0}}
        entries = {
            "2": UsageEntry(
                last_good=exhausted,
                fetched_at=self.NOW - 400,
                age_s=400.0,
                next_poll_at=self.NOW + 600,
                poll_interval_s=600.0,
            )
        }
        assert due_candidate(["2"], entries, self.NOW) is None

    def test_parked_plan_is_repaired_after_scoped_model_is_deselected(self):
        entries = {
            "2": UsageEntry(
                last_good={
                    "five_hour": {"pct": 10.0},
                    "seven_day": {"pct": 10.0},
                    "scoped": [{"name": "Fable", "pct": 100.0}],
                },
                fetched_at=self.NOW - 400,
                age_s=400.0,
                next_poll_at=self.NOW + 86_400,
                poll_interval_s=300.0,
            )
        }
        # due_candidate has no current scoped-model selection: repair keys on
        # the impossible deadline shape rather than stale policy semantics.
        assert due_candidate(["2"], entries, self.NOW) == "2"

    def test_attempted_but_unmeasured_slot_yields_to_an_older_due_row(self):
        """A fetch-path sentinel (a live session's expired or refused
        credential) records no measurement, plan or backoff. Keyed on
        fetchedAt alone it stayed the stalest due row every tick and the
        other alternates were never polled; the pick keys on the attempt
        stamp reserve() writes, so a no-op pick rotates to the back."""
        entries = {
            "2": UsageEntry(fetched_at=self.NOW - 400, last_attempt_at=self.NOW - 400),
            "3": UsageEntry(last_attempt_at=self.NOW - 60),  # picked last tick, no data
        }
        assert due_candidate(["2", "3"], entries, self.NOW) == "2"
        # ...and comes back around once nothing was touched more recently,
        # so a rotated credential is noticed on the next idle tick.
        entries["2"] = UsageEntry(fetched_at=self.NOW - 30, last_attempt_at=self.NOW - 30)
        assert due_candidate(["2", "3"], entries, self.NOW) == "3"

    def test_adopted_reading_counts_as_a_touch(self):
        """``UsageStore.adopt`` moves fetchedAt without an attempt: the later
        of the two stamps is the touch, so a freshly adopted row is not the
        least recent."""
        entries = {
            "2": UsageEntry(fetched_at=self.NOW - 30, last_attempt_at=self.NOW - 900),
            "3": UsageEntry(fetched_at=self.NOW - 600, last_attempt_at=self.NOW - 600),
        }
        assert due_candidate(["2", "3"], entries, self.NOW) == "3"

    def test_none_when_no_candidates(self):
        assert due_candidate([], {}, self.NOW) is None


class TestDeadTokenQuarantine:
    """invalid_grant strikes → token_dead → quarantined from fetching."""

    def test_invalid_grant_advances_strikes(self, store):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        assert store.entries(IDENT)["1"].auth_dead_strikes == 1
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        assert store.entries(IDENT)["1"].auth_dead_strikes == 2

    def test_transient_error_does_not_advance_or_reset(self, store):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)  # transient
        # 429 must neither bump nor clear the dead-token tally.
        assert store.entries(IDENT)["1"].auth_dead_strikes == 1

    def test_success_resets_strikes(self, store):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        assert store.entries(IDENT)["1"].auth_dead_strikes == 0

    def test_token_dead_at_threshold(self, store):
        assert not store.entries(IDENT)["1"].token_dead()  # no strikes yet
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        # A single server-confirmed invalid_grant is definitive.
        assert store.entries(IDENT)["1"].token_dead()

    def test_transient_error_alone_never_marks_dead(self, store):
        for _ in range(5):
            store.record({"1": FetchRecord(error="http-429")}, IDENT)
        assert not store.entries(IDENT)["1"].token_dead()

    def test_due_candidate_skips_dead_token(self, store, clock):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        clock.advance(10_000)  # past any backoff
        entries = store.entries(IDENT)
        assert entries["1"].token_dead()
        # A dead token is never nominated as the alternate to poll.
        assert due_candidate(["1"], entries, clock.now) is None

    def test_clear_dead_token_lifts_quarantine(self, store):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        assert store.entries(IDENT)["1"].token_dead()
        store.clear_dead_token(["1"], IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.auth_dead_strikes == 0
        assert not entry.token_dead()
        assert entry.last_error is None
        assert entry.backoff_until is None

    OUTCOME = {"1": FetchRecord(error="http-429", retry_after_s=900.0)}

    def _struck_and_leased(self, store, clock) -> dict[str, str]:
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        clock.advance(TRUST_MAX_AGE_S)
        return store.reserve(["1"], IDENT, respect_plans=False, struck_ok={"1"})

    def test_a_lease_holders_clear_keeps_its_lease(self, store, clock):
        claims = self._struck_and_leased(store, clock)
        assert store.clear_dead_token(["1"], IDENT, claims=claims) == {"1"}
        assert not store.entries(IDENT)["1"].token_dead()
        # Its outcome lands, and the backoff is the row's own.
        assert store.record(self.OUTCOME, IDENT, claims) == {"1"}
        entry = store.entries(IDENT)["1"]
        assert entry.last_error == "http-429"
        assert entry.consecutive_failures == 1
        assert entry.backoff_until >= clock.now + 900

    def test_a_collector_without_the_lease_leaves_a_leased_row_alone(
        self, store, clock
    ):
        claims = self._struck_and_leased(store, clock)
        assert store.clear_dead_token(["1"], IDENT, claims={}) == set()
        assert store.clear_dead_token(["1"], IDENT, claims={"1": "not-mine"}) == set()
        assert store.entries(IDENT)["1"].token_dead()
        assert store.record(self.OUTCOME, IDENT, claims) == {"1"}
        # The lease ended with that record: now the stale strike may go.
        assert store.clear_dead_token(["1"], IDENT, claims={}) == {"1"}
        assert not store.entries(IDENT)["1"].token_dead()

    def test_a_collector_arriving_after_the_strike_is_gone_clears_nothing(
        self, store, clock
    ):
        claims = self._struck_and_leased(store, clock)
        store.clear_dead_token(["1"], IDENT, claims=claims)
        store.record(self.OUTCOME, IDENT, claims)
        deadline = store.entries(IDENT)["1"].backoff_until
        # A collector that saw the strike before all of that takes the lock
        # only now: the lease has ended, and the 429's deadline is on the row.
        assert store.clear_dead_token(["1"], IDENT, claims={}) == set()
        entry = store.entries(IDENT)["1"]
        assert entry.last_error == "http-429"
        assert entry.backoff_until == deadline

    def test_a_lease_nobody_finished_stops_holding_the_row_when_it_expires(
        self, store, clock
    ):
        self._struck_and_leased(store, clock)
        clock.advance(CLAIM_TTL_S + 1)
        assert store.clear_dead_token(["1"], IDENT, claims={}) == {"1"}

    def test_a_clear_without_claims_takes_the_lease_with_it(self, store, clock):
        claims = self._struck_and_leased(store, clock)
        assert store.clear_dead_token(["1"], IDENT) == {"1"}
        assert store.record(self.OUTCOME, IDENT, claims) == set()


class TestReserve:
    """Atomic fetch reservation: eligibility re-checked under the lock."""

    def _stale(self, store, clock, num="1"):
        store.record({num: FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(SERVE_TTL_S + CLAIM_TTL_S + 1)

    def test_reserve_wins_and_stamps(self, store):
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}
        # The stamp is the claim: an immediate second reservation loses —
        # this is the double-fetch race the old read-then-claim flow allowed.
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}

    def test_fresh_entry_not_won(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(CLAIM_TTL_S + 1)  # claim expired, entry still fresh
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}

    def test_respect_plans_waits_for_next_poll(self, store, clock):
        self._stale(store, clock)
        store.set_poll_plan({"1": (clock.now + 300.0, 300.0)}, IDENT)
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        clock.advance(301)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_overslept_repair_rechecks_current_plan_under_lock(self, store, clock):
        self._stale(store, clock)
        store.set_poll_plan({"1": (clock.now + 86_400.0, 300.0)}, IDENT)
        claims = store.reserve(
            ["1"], IDENT, respect_plans=True, repair_overslept=True
        )
        assert set(claims) == {"1"}

        # A concurrent winner can replace the obsolete plan before this
        # collector reserves again. The locked predicate sees that valid plan
        # and does not let repair mode bypass it.
        assert store.record(
            {"1": FetchRecord(usage=USAGE)},
            IDENT,
            claims,
            {"1": (clock.now + 300.0, 300.0)},
        ) == {"1"}
        clock.advance(SERVE_TTL_S + 1)
        store.set_poll_plan({"1": (clock.now + 300.0, 300.0)}, IDENT)
        assert store.reserve(
            ["1"], IDENT, respect_plans=False, repair_overslept=True
        ) == {}

    def test_scheduler_beats_the_ttl_when_due(self, store, clock):
        # Urgent cadence: a due plan wins even inside the serve TTL for the
        # scheduler; on-demand callers still respect freshness.
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.set_poll_plan({"1": (clock.now + 60.0, 60.0)}, IDENT)
        clock.advance(61)
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert set(store.reserve(["1"], IDENT, respect_plans=False)) == {"1"}

    def test_scheduler_may_fetch_a_not_due_stale_entry(self, store, clock):
        # Escalation semantics: an explicit set bypasses a future nextPollAt
        # when the entry has gone stale.
        self._stale(store, clock)
        store.set_poll_plan({"1": (clock.now + 600.0, 600.0)}, IDENT)
        assert set(store.reserve(["1"], IDENT, respect_plans=False)) == {"1"}

    def test_backoff_blocks_both_modes(self, store, clock):
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        clock.advance(BACKOFF_BASE_S - 1)  # completed claim gone, backoff still on
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}

    def test_dead_token_never_won(self, store, clock):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        clock.advance(TRUST_MAX_AGE_S)  # backoff long gone; quarantine stays
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}

    def test_struck_ok_lifts_the_dead_token_gate_for_the_named_slot_only(
        self, store, clock
    ):
        store.record(
            {
                "1": FetchRecord(error="invalid_grant"),
                "2": FetchRecord(error="invalid_grant"),
            },
            IDENT,
        )
        clock.advance(TRUST_MAX_AGE_S)
        won = store.reserve(["1", "2"], IDENT, respect_plans=True, struck_ok={"1"})
        assert set(won) == {"1"}
        # Winning the claim clears nothing: the outcome decides the strike.
        assert store.entries(IDENT)["1"].token_dead()

    def test_struck_ok_still_waits_out_backoff_and_a_live_claim(self, store, clock):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        clock.advance(BACKOFF_BASE_S - 1)
        assert store.reserve(["1"], IDENT, respect_plans=False, struck_ok={"1"}) == {}
        clock.advance(2)
        assert set(
            store.reserve(["1"], IDENT, respect_plans=False, struck_ok={"1"})
        ) == {"1"}
        # A second collector meets the first one's lease.
        assert store.reserve(["1"], IDENT, respect_plans=False, struck_ok={"1"}) == {}

    def test_unknown_row_and_identity_mismatch_win(self, store, clock):
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}
        # Slot reused by a different account: the old row is invisible and
        # replaced, so the new identity is fetch-eligible immediately.
        store.record({"2": FetchRecord(usage=USAGE)}, IDENT)
        other = {"2": ("new@x.com", "org-9")}
        assert set(store.reserve(["2"], other, respect_plans=True)) == {"2"}


class TestResetRowIsDueAtOnce:
    """A row with no reading for its identity (what the store holds after a
    slot's row is lost or replaced, and what the quarantine-lifting write of
    a credential change then leaves) is due on the very next pass of every
    read path: there is no cadence to wait out. The guards still apply."""

    def _reset_row(self, store):
        store.clear_dead_token(["1"], IDENT)  # the write a credential change makes
        entry = store.entries(IDENT)["1"]
        # premise: no reading, no plan, nothing holding it back
        assert (entry.fetched_at, entry.last_good, entry.next_poll_at) == (None, None, None)
        assert (entry.backoff_until, entry.auth_dead_strikes) == (None, 0)

    def test_the_display_pass_wins_it_at_once(self, store):
        # The exact call the menu bar's display refresh and `cswap list` make.
        self._reset_row(store)
        assert set(
            store.reserve(["1"], IDENT, respect_plans=True, repair_overslept=True)
        ) == {"1"}

    @pytest.mark.parametrize("repair_overslept", [True, False])
    def test_the_scheduler_wins_it_at_once(self, store, repair_overslept):
        # The auto engine's baseline nomination (scheduled) and escalation.
        self._reset_row(store)
        assert set(
            store.reserve(
                ["1"], IDENT, respect_plans=False, repair_overslept=repair_overslept
            )
        ) == {"1"}

    def test_due_candidate_nominates_it_first(self, store, clock):
        # Slot 2 is measured and poll-due; the slot with no reading still
        # goes first, so the engine's one alternate poll spends itself here.
        store.record({"2": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(poll_policy.EXHAUSTED_INTERVAL_S * 2)
        self._reset_row(store)
        assert due_candidate(["2", "1"], store.entries(IDENT), clock.now) == "1"

    def test_it_still_waits_out_a_failure_backoff(self, store, clock):
        self._reset_row(store)
        claims = store.reserve(["1"], IDENT, respect_plans=True, repair_overslept=True)
        store.record({"1": FetchRecord(error="timeout")}, IDENT, claims)
        assert store.reserve(["1"], IDENT, respect_plans=True, repair_overslept=True) == {}
        assert due_candidate(["1"], store.entries(IDENT), clock.now) is None
        clock.advance(BACKOFF_BASE_S + 1)
        assert set(
            store.reserve(["1"], IDENT, respect_plans=True, repair_overslept=True)
        ) == {"1"}

    def test_it_is_still_quarantined_by_a_dead_grant(self, store, clock):
        self._reset_row(store)
        claims = store.reserve(["1"], IDENT, respect_plans=True, repair_overslept=True)
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT, claims)
        clock.advance(TRUST_MAX_AGE_S)  # any backoff long gone
        assert store.reserve(["1"], IDENT, respect_plans=True, repair_overslept=True) == {}


class TestReserveFresh:
    """``cswap list --fresh``: re-measure now, past the serve TTL and the poll
    plan, but never past the guards that protect the account or the request
    budget. A quarantined token, a failure backoff, and another collector's
    live claim still refuse the slot; a token that 429'd recently follows the
    normal rule, so the post-429 cadence floor is not re-spent."""

    def _reserve(self, store, *, fresh: bool):
        # The exact call the list path makes (respect_plans + overslept repair).
        return store.reserve(
            ["1"], IDENT, respect_plans=True, repair_overslept=True, fresh=fresh
        )

    @staticmethod
    def _poll(store, clock, interval=600.0, floor=False):
        """A successful poll as the collector records it: always with a plan,
        and with the floor field (the plan's end when the planner applied
        the post-429 floor, null otherwise). Returns the plan's end."""
        end = clock.now + interval
        store.record(
            {"1": FetchRecord(usage=USAGE)},
            IDENT,
            plans={"1": (end, interval)},
            post_429_floors={"1"} if floor else (),
        )
        return end

    @staticmethod
    def _as_written_before_floors(store):
        """Strip the floor field: the row exactly as the previous version,
        which planned identically but never recorded floors, left it."""
        table = json.loads(store.path.read_text())
        del table["accounts"]["1"]["post429FloorUntil"]
        store.path.write_text(json.dumps(table))

    @staticmethod
    def _raw_row(store):
        return json.loads(store.path.read_text())["accounts"]["1"]

    def test_fresh_wins_inside_the_serve_ttl(self, store, clock):
        self._poll(store, clock)
        clock.advance(SERVE_TTL_S / 2)
        assert self._reserve(store, fresh=False) == {}
        assert set(self._reserve(store, fresh=True)) == {"1"}

    def test_fresh_wins_ahead_of_a_future_poll_plan(self, store, clock):
        self._poll(store, clock, interval=poll_policy.CANDIDATE_MAX_INTERVAL_S)
        clock.advance(SERVE_TTL_S + 1)  # stale, but the plan is not due
        assert self._reserve(store, fresh=False) == {}
        assert set(self._reserve(store, fresh=True)) == {"1"}

    def test_fresh_stamps_a_claim_like_any_reservation(self, store, clock):
        # The lease is what keeps a concurrent collector (the daemon, a second
        # --fresh) off the slot while this fetch is in flight.
        self._poll(store, clock)
        assert set(self._reserve(store, fresh=True)) == {"1"}
        assert self._reserve(store, fresh=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}

    # The guard tests below start from a row this version has polled (floor
    # field present and null) and keep it free of any recent 429, so the
    # fresh bypass WOULD fire if it were reached. A row recorded into an
    # empty store has no floor field, falls to the plain rules, and cannot
    # tell whether a guard sits above or below the bypass.

    def _assert_bypass_reachable(self, store, clock):
        row = self._raw_row(store)
        assert "post429FloorUntil" in row and row["post429FloorUntil"] is None
        assert not store.entries(IDENT)["1"].recent_429(clock.now)

    @pytest.mark.parametrize("error", sorted(usage_store.PERMANENT_AUTH_ERRORS))
    def test_fresh_never_wins_a_dead_token(self, store, clock, error):
        self._poll(store, clock)
        store.record({"1": FetchRecord(error=error)}, IDENT)
        clock.advance(TRUST_MAX_AGE_S)  # backoff long gone; quarantine stays
        self._assert_bypass_reachable(store, clock)
        assert self._reserve(store, fresh=True) == {}

    def test_fresh_waits_out_a_429_backoff(self, store, clock):
        # A live 429 is also recent, so here the bypass is unreachable either
        # way; the backoff guard's place is pinned by the timeout test below.
        self._poll(store, clock)
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, IDENT
        )
        clock.advance(3600.0)  # the server's deadline; the margin still holds
        assert self._reserve(store, fresh=True) == {}

    def test_fresh_waits_out_a_saturated_edge_429(self, store, clock):
        self._poll(store, clock)
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        clock.advance(usage_store.EDGE_BACKOFF_S - 1)
        assert self._reserve(store, fresh=True) == {}

    def test_fresh_waits_out_any_failure_backoff(self, store, clock):
        self._poll(store, clock)
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        clock.advance(BACKOFF_BASE_S - 1)
        self._assert_bypass_reachable(store, clock)
        assert self._reserve(store, fresh=True) == {}
        clock.advance(2)  # the backoff lifts; still inside the serve TTL
        assert set(self._reserve(store, fresh=True)) == {"1"}

    def test_fresh_skips_a_live_claim_until_it_ages_out(self, store, clock):
        self._poll(store, clock)
        assert set(self._reserve(store, fresh=True)) == {"1"}  # another --fresh
        clock.advance(CLAIM_TTL_S - 1)
        self._assert_bypass_reachable(store, clock)
        assert self._reserve(store, fresh=True) == {}
        clock.advance(2)  # a crashed claimer's lease has aged out
        assert set(self._reserve(store, fresh=True)) == {"1"}

    def _recovered_from_429(self, store, clock):
        """A Retry-After: 0 block that lifted, then its first success, planned
        on the post-429 floor (what the collector writes in that case)."""
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        clock.advance(store.entries(IDENT)["1"].backoff_until - clock.now)
        self._poll(
            store, clock, interval=poll_policy.POST_429_MIN_INTERVAL_S, floor=True
        )

    def test_fresh_keeps_the_post_429_cadence(self, store, clock):
        self._recovered_from_429(store, clock)
        assert store.entries(IDENT)["1"].recent_429(clock.now)  # premise
        clock.advance(1)  # inside the serve TTL
        assert self._reserve(store, fresh=True) == {}
        clock.advance(SERVE_TTL_S)  # stale, the post-429 plan not yet due
        assert self._reserve(store, fresh=True) == {}
        clock.advance(poll_policy.POST_429_MIN_INTERVAL_S)  # plan due
        assert set(self._reserve(store, fresh=True)) == {"1"}

    def test_recency_alone_holds_fresh_when_no_floor_is_pending(
        self, store, clock
    ):
        # The last poll was planned without a floor (field null), then a 429
        # landed on a later fetch. Once its backoff lifts only recency stands
        # between --fresh and a budget that just saturated.
        plan_end = self._poll(store, clock)
        clock.advance(10)
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        clock.advance(store.entries(IDENT)["1"].backoff_until - clock.now)
        assert self._raw_row(store)["post429FloorUntil"] is None  # premise
        assert store.entries(IDENT)["1"].recent_429(clock.now)  # premise
        assert self._reserve(store, fresh=False) == {}  # plan still pending
        assert self._reserve(store, fresh=True) == {}
        clock.advance(plan_end - clock.now)  # the plan comes due
        assert set(self._reserve(store, fresh=True)) == {"1"}

    def test_fresh_resumes_once_the_429_is_no_longer_recent(self, store, clock):
        self._recovered_from_429(store, clock)
        clock.advance(usage_store.RECENT_429_WINDOW_S)
        self._poll(store, clock)
        assert not store.entries(IDENT)["1"].recent_429(clock.now)  # premise
        assert self._reserve(store, fresh=False) == {}
        assert set(self._reserve(store, fresh=True)) == {"1"}

    def test_fresh_reads_recency_like_the_planner(self, store, clock):
        # The locked predicate and UsageEntry.recent_429 are one rule: an old
        # 429 whose only live backoff is an unrelated timeout's is NOT recent,
        # so the timeout's lifted backoff must not hold --fresh to the plan.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        clock.advance(400)
        self._poll(store, clock, interval=1e6)
        clock.advance(usage_store.RECENT_429_WINDOW_S + 5000)
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        entry = store.entries(IDENT)["1"]
        clock.advance(entry.backoff_until - clock.now)  # the timeout just lifted
        entry = store.entries(IDENT)["1"]
        # Premises: the timeout's backoff is the live one, the planner reads
        # no recent 429, and the plain rule refuses (the plan is not due).
        assert entry.last_error == "timeout" and entry.backoff_until == clock.now
        assert not entry.recent_429(clock.now)
        assert self._reserve(store, fresh=False) == {}
        assert set(self._reserve(store, fresh=True)) == {"1"}

    def _recovered_from_an_hour_block(self, store, clock):
        """A Retry-After: 3600 block, then its first success, planned on the
        post-429 floor. The block outlasts the 429's own recency window and
        the success clears lastError/backoffUntil, so only the floor plan is
        left protecting the budget. Returns the floor's end."""
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, IDENT
        )
        clock.advance(store.entries(IDENT)["1"].backoff_until - clock.now)
        floor_end = self._poll(
            store, clock, interval=poll_policy.POST_429_MIN_INTERVAL_S, floor=True
        )
        # Premise: recency alone no longer protects this row.
        assert not store.entries(IDENT)["1"].recent_429(clock.now)
        return floor_end

    def test_fresh_honours_the_post_429_floor_after_an_hour_block(
        self, store, clock
    ):
        floor_end = self._recovered_from_an_hour_block(store, clock)
        clock.advance(1)
        assert self._reserve(store, fresh=True) == {}
        clock.advance(SERVE_TTL_S)  # stale, the floor still pending
        assert self._reserve(store, fresh=True) == {}
        clock.advance(floor_end - clock.now)  # the floor ends
        assert set(self._reserve(store, fresh=True)) == {"1"}

    def test_a_non_floor_plan_ends_the_floor_early(self, store, clock):
        # A success planned without the floor (an escalation fetch once the
        # 429 is no longer recent) replaces the protective plan, so --fresh
        # is free again even though the old floor's end is still ahead.
        floor_end = self._recovered_from_an_hour_block(store, clock)
        clock.advance(SERVE_TTL_S + 1)
        self._poll(store, clock)
        clock.advance(1)
        assert clock.now < floor_end  # premise: the old floor would still hold
        assert self._reserve(store, fresh=False) == {}
        assert set(self._reserve(store, fresh=True)) == {"1"}

    def test_a_plan_free_success_keeps_the_floor(self, store, clock):
        # A success that installs no plan leaves the floor plan in force.
        self._recovered_from_an_hour_block(store, clock)
        clock.advance(1)
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(1)
        assert self._reserve(store, fresh=True) == {}

    def test_a_row_planned_before_floors_were_recorded_keeps_the_plain_rules(
        self, store, clock
    ):
        # The previous version recovered from an hour block and installed the
        # floor plan, but recorded no floor field. Whether the pending plan
        # is protective is unknown, so --fresh must treat it as plain list.
        floor_end = self._recovered_from_an_hour_block(store, clock)
        self._as_written_before_floors(store)
        assert "post429FloorUntil" not in self._raw_row(store)  # premise
        clock.advance(1)
        assert self._reserve(store, fresh=True) == {}
        clock.advance(SERVE_TTL_S)  # stale, the old plan still pending
        assert self._reserve(store, fresh=False) == {}
        assert self._reserve(store, fresh=True) == {}
        clock.advance(floor_end - clock.now)  # plain rules: the plan is due
        assert set(self._reserve(store, fresh=True)) == {"1"}

    def test_one_poll_by_this_version_settles_an_old_row(self, store, clock):
        # The first success under this version writes the field (null: no
        # floor), and from then on --fresh re-measures inside the serve TTL.
        floor_end = self._recovered_from_an_hour_block(store, clock)
        self._as_written_before_floors(store)
        clock.advance(floor_end - clock.now)
        self._poll(store, clock)
        assert self._raw_row(store)["post429FloorUntil"] is None  # premise
        clock.advance(1)
        assert self._reserve(store, fresh=False) == {}
        assert set(self._reserve(store, fresh=True)) == {"1"}

    def test_a_plan_free_success_leaves_an_old_row_unknown(self, store, clock):
        # A success that installs no plan says nothing about the stored plan,
        # so it must not mark an old row's plan as floor-free.
        self._recovered_from_an_hour_block(store, clock)
        self._as_written_before_floors(store)
        clock.advance(1)
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        assert "post429FloorUntil" not in self._raw_row(store)
        clock.advance(1)
        assert self._reserve(store, fresh=True) == {}

    def test_an_unreadable_floor_field_is_as_unknown_as_a_missing_one(
        self, store, clock
    ):
        self._poll(store, clock)
        table = json.loads(store.path.read_text())
        table["accounts"]["1"]["post429FloorUntil"] = "garbled"
        store.path.write_text(json.dumps(table))
        clock.advance(1)
        assert self._reserve(store, fresh=True) == {}

    def test_fresh_defaults_off(self, store, clock):
        # Every existing caller omits the keyword: the default must be the
        # plain serve rule, never the bypass.
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert store.reserve(
            ["1"], IDENT, respect_plans=True, repair_overslept=True
        ) == {}


class TestLast429Marker:
    def test_last_429_survives_recovery(self, store, clock):
        # The planner needs "was there a 429 recently?" even after a
        # successful fetch cleared the failure fields.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        t429 = clock.now
        clock.advance(400)
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.consecutive_failures == 0
        assert entry.last_429_at == pytest.approx(t429)

    def test_non_429_failures_leave_the_marker_alone(self, store, clock):
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        assert store.entries(IDENT)["1"].last_429_at is None


class TestRecent429AcrossHonoredBlock:
    """The AIMD floor/growth keys on "did this token 429 recently?". A 429 with
    an hour-scale Retry-After is honored as one backoff spanning the whole
    block, so there is exactly one stamp and no attempts until it lifts. The
    "recent" test must still be True at the first post-block success — otherwise
    the very cap raise that stops mid-window re-probing also silently disables
    the AIMD growth and the POST_429 floor, and N machines never converge.
    """

    def _recent_429(self, entry: UsageEntry, now: float) -> bool:
        # Mirror the scheduler's gate (switcher._persist_poll_plans). Extracted
        # onto the entry so it can be exercised through the store, which is the
        # only place the last429At/backoff timing interaction is real.
        return entry.recent_429(now)

    def test_recent_429_true_at_first_success_after_hour_block(
        self, store, clock
    ):
        # 429 with a full-hour Retry-After: honored as a single 3600s backoff.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, IDENT
        )
        before = store.entries(IDENT)["1"]
        # The next attempt can only run once the backoff lifts — advance to the
        # earliest eligible moment, exactly what the engine does.
        clock.advance(before.backoff_until - clock.now)
        # First post-block success is being processed: the pre-fetch snapshot
        # must still count as "recently 429'd" so the plan keeps the floor.
        assert self._recent_429(before, clock.now) is True

    def test_recent_429_false_once_window_truly_elapsed(self, store, clock):
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, IDENT
        )
        before = store.entries(IDENT)["1"]
        # Well past both the backoff and the recency window that follows it.
        # Derived from the honored backoff rather than hardcoded: the window is
        # anchored on when the backoff LIFTS, so it moves with the margin.
        clock.advance(
            (before.backoff_until - clock.now) + usage_store.RECENT_429_WINDOW_S + 1
        )
        assert self._recent_429(before, clock.now) is False

    def test_short_retry_after_recency_still_expires_normally(self, store, clock):
        # A short (Retry-After: 0) block anchors on its (short) 429 backoff and
        # so recency still elapses within a bounded window of the block — the
        # hour-scale anchoring must not leave a short block "recent" forever.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        before = store.entries(IDENT)["1"]
        clock.advance(before.backoff_until - clock.now)  # EDGE_BACKOFF_S later
        assert self._recent_429(before, clock.now) is True  # just lifted
        clock.advance(usage_store.RECENT_429_WINDOW_S)  # a full window on
        assert self._recent_429(before, clock.now) is False

    def test_unrelated_timeout_does_not_re_arm_recency(self, store, clock):
        # Regression: the backoff anchor must fire only while the LIVE backoff is
        # a 429 backoff. A token that 429'd long ago (window fully elapsed) then
        # hits an unrelated timeout gets a fresh backoffUntil but keeps its old
        # last429At; recency must stay False (the timeout is not a 429), or the
        # post-429 floor/urgent-suppression would spuriously re-engage.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        clock.advance(400)
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)  # recover
        clock.advance(usage_store.RECENT_429_WINDOW_S + 5000)  # 429 long gone
        assert self._recent_429(store.entries(IDENT)["1"], clock.now) is False
        store.record({"1": FetchRecord(error="timeout")}, IDENT)  # unrelated
        before = store.entries(IDENT)["1"]
        assert before.last_error == "timeout"
        assert before.last_429_at is not None  # stamp survives, but…
        clock.advance(before.backoff_until - clock.now)  # at the timeout's expiry
        assert self._recent_429(before, clock.now) is False  # …not re-armed


class TestHourScale429FloorEngagesThroughStore:
    """End-to-end through the store: a 429 with an hour-scale Retry-After, then
    the first post-block success, must still yield a post-429-floored plan. This
    is the integration the unit tests (which pass recent_429 directly) can't
    catch — it exercises the last429At/backoff-timing/recent_429 chain the
    scheduler actually runs (switcher._persist_poll_plans).
    """

    def _plan_after_first_success(self, store, clock, legacy_recency: bool):
        from claude_swap import poll_policy

        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, IDENT
        )
        before = store.entries(IDENT)["1"]
        clock.advance(before.backoff_until - clock.now)  # earliest eligible
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        after = store.entries(IDENT)["1"]
        if legacy_recency:
            recent = (
                before.last_429_at is not None
                and (clock.now - before.last_429_at)
                < poll_policy.RECENT_429_WINDOW_S
            )
        else:
            recent = before.recent_429(clock.now)
        nxt, interval = poll_policy.plan_after_fetch(
            prev_interval_s=before.poll_interval_s,
            prev_usage=before.last_good,
            new_usage=after.last_good,
            is_active=False,
            threshold=90.0,
            models=(),
            recent_429=recent,
            now=clock.now,
            rng=lambda: 0.5,
        )
        return recent, interval

    def test_floor_engages_at_first_post_block_success(self, store, clock):
        from claude_swap import poll_policy

        recent, interval = self._plan_after_first_success(
            store, clock, legacy_recency=False
        )
        assert recent is True
        assert interval >= poll_policy.POST_429_MIN_INTERVAL_S

    def test_legacy_recency_would_drop_the_floor(self, store, clock):
        # Documents the regression the fix closes: with the old inline recency
        # (measured from the 429 stamp), the first post-block success sees
        # recent_429=False and the POST_429 floor never engages.
        from claude_swap import poll_policy

        recent, interval = self._plan_after_first_success(
            store, clock, legacy_recency=True
        )
        assert recent is False
        assert interval < poll_policy.POST_429_MIN_INTERVAL_S

    def test_repeated_429_episodes_converge_to_the_wide_ceiling(
        self, store, clock
    ):
        # The real convergence dynamic, driven end-to-end through the store:
        # each 429 episode (429 → honored backoff → first post-block success)
        # contributes one AIMD growth step, and successive episodes push the
        # persisted interval up to POST_429_MAX_INTERVAL_S. This is what lets N
        # machines sharing a token back off far enough to fit the budget — and
        # it only works because recent_429 is True at each episode's first
        # success (the fix). Uses short (60s) blocks so the episodes are quick;
        # the growth is independent of the block length.
        from claude_swap import poll_policy

        intervals = []
        for _ in range(6):
            store.record(
                {"1": FetchRecord(error="http-429", retry_after_s=60.0)}, IDENT
            )
            before = store.entries(IDENT)["1"]
            clock.advance(before.backoff_until - clock.now)
            store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
            after = store.entries(IDENT)["1"]
            nxt, interval = poll_policy.plan_after_fetch(
                prev_interval_s=before.poll_interval_s,
                prev_usage=before.last_good,
                new_usage=after.last_good,
                is_active=False,
                threshold=90.0,
                models=(),
                recent_429=before.recent_429(clock.now),
                now=clock.now,
                rng=lambda: 0.5,
            )
            store.set_poll_plan({"1": (nxt, interval)}, IDENT)
            intervals.append(interval)
            clock.advance(10)  # brief gap before the next episode

        assert intervals == sorted(intervals)  # monotonic growth
        assert intervals[-1] == poll_policy.POST_429_MAX_INTERVAL_S  # converged
        # and it climbed strictly while below the ceiling (real AIMD, not a jump)
        assert intervals[0] < intervals[2] < poll_policy.POST_429_MAX_INTERVAL_S


class TestClaimTrustBridge:
    def test_in_flight_claim_keeps_decision_trust(self, store, clock):
        # Reservation loser scenario: the entry is poll-due and past
        # STALE_OK_S, another process just won reserve() and is fetching.
        # The loser must keep trusting last-good for the claim window instead
        # of reading unknown (and e.g. counting an unhealthy tick).
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.set_poll_plan({"1": (clock.now + 400.0, 400.0)}, IDENT)
        clock.advance(401)  # poll-due, age > STALE_OK_S
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}
        entry = store.entries(IDENT)["1"]
        assert entry.trust_extended
        assert entry.decision_value() == USAGE
        clock.advance(CLAIM_TTL_S)  # claim expired, no result recorded
        assert store.entries(IDENT)["1"].decision_value() is None


class TestFingerprintBoundStrikes:
    """M3: a dead-token strike binds to the refresh-token fingerprint of the
    POSTed bytes. token_dead() holds only while the stored credential still
    fingerprints to the struck generation — any credential-writing path
    (add, import, switch persist, gate CAS) heals the strike automatically."""

    def _store(self, tmp_path):
        from claude_swap.usage_store import UsageStore
        return UsageStore(tmp_path / "usage.json")

    def _record_invalid_grant(self, store, num="1", fp="fp-dead"):
        from claude_swap.usage_store import FetchRecord
        identities = {num: ("a@example.com", "")}
        claims = store.reserve([num], identities, respect_plans=False)
        store.record(
            {num: FetchRecord(error="invalid_grant", struck_fp=fp)},
            identities, claims,
        )

    def test_strike_stamps_fingerprint(self, tmp_path):
        store = self._store(tmp_path)
        self._record_invalid_grant(store, fp="fp-A")
        entry = store.entries({"1": ("a@example.com", "")}, [])["1"]
        assert entry.auth_dead_strikes == 1
        assert entry.token_dead(stored_fp="fp-A") is True

    def test_strike_unbinds_on_fingerprint_mismatch(self, tmp_path):
        """The stored credential was replaced (new lineage) — the old strike
        no longer condemns the slot."""
        store = self._store(tmp_path)
        self._record_invalid_grant(store, fp="fp-A")
        entry = store.entries({"1": ("a@example.com", "")}, [])["1"]
        assert entry.token_dead(stored_fp="fp-B") is False

    def test_strike_without_fp_binds_unconditionally(self, tmp_path):
        """Legacy rows (no struck fingerprint recorded) keep today's
        behavior: dead until strikes reset."""
        store = self._store(tmp_path)
        self._record_invalid_grant(store, fp=None)
        entry = store.entries({"1": ("a@example.com", "")}, [])["1"]
        assert entry.token_dead(stored_fp="fp-anything") is True


class TestStruckFingerprintHygiene:
    """A new strike must never inherit a stale struckFingerprint from an
    earlier, already-healed strike: a legacy writer (struck_fp=None) binds
    unconditionally, and clearing a quarantine drops the fingerprint too."""

    def test_legacy_strike_overwrites_stale_fingerprint(self, store):
        ident = {"1": ("a@b.c", "")}
        store.record(
            {"1": FetchRecord(error="invalid_grant", struck_fp="sha256:old")},
            ident,
        )
        store.clear_dead_token(["1"], ident)
        # legacy writer strikes without a fingerprint
        store.record({"1": FetchRecord(error="invalid_grant")}, ident)
        entry = store.entries(ident)["1"]
        assert entry.struck_fingerprint is None
        # unconditional binding: differs-from-old-fp must NOT heal it
        assert entry.token_dead(stored_fp="sha256:new")

    def test_a_legacy_restrike_overwrites_a_live_stale_fingerprint(self, store):
        """The same promise, with nothing else nulling the field first.

        `test_legacy_strike_overwrites_stale_fingerprint` calls
        `clear_dead_token` between the two strikes, which already sets
        `struckFingerprint` to None — so a conditional write and an
        unconditional one agree, and the guard mutates green.

        Here the row keeps its old fingerprint right up to the legacy strike.
        A conditional write leaves "sha256:old" in place, and the strike then
        binds to a generation the legacy writer never POSTed: a credential
        matching "sha256:old" would be condemned on someone else's evidence,
        and the one actually struck would read as healed.
        """
        ident = {"1": ("a@b.c", "")}
        store.record(
            {"1": FetchRecord(error="invalid_grant", struck_fp="sha256:old")},
            ident,
        )
        assert store.entries(ident)["1"].struck_fingerprint == "sha256:old"
        # A legacy writer strikes with no fingerprint, on a LIVE row.
        store.record({"1": FetchRecord(error="invalid_grant")}, ident)
        entry = store.entries(ident)["1"]
        assert entry.struck_fingerprint is None, (
            "a legacy strike must bind unconditionally, not inherit the "
            "fingerprint of an earlier, differently-bound strike"
        )
        assert entry.token_dead(stored_fp="sha256:new")

    def test_clear_dead_token_drops_fingerprint(self, store):
        ident = {"1": ("a@b.c", "")}
        store.record(
            {"1": FetchRecord(error="invalid_grant", struck_fp="sha256:old")},
            ident,
        )
        store.clear_dead_token(["1"], ident)
        assert store.entries(ident)["1"].struck_fingerprint is None


# ---- limit resets beside the windows -------------------------------------------------

def _cedar_with(left=1, ends_at="2099-01-01T00:00:00+00:00", **grant):
    g = {"label": "Free limit reset", "resets_total": max(left, 1), "resets_left": left,
         "ends_at": ends_at, "paused": False, "usable_now": True}
    g.update(grant)
    return {"eligible": True, "ineligible_reason": None, "grants": [g]}


NO_GRANT = {"eligible": False, "ineligible_reason": "no_grant", "grants": []}


# Each test slot's stored account uuid: the key its resets pacing lives under.
UUIDS = {"1": "acct-1", "2": "acct-2"}


def _attested(cedar):
    """An answered read the server attested (the profile probe named an account)."""
    return oauth.LimitResetsRead(cedar, "acct-1", "")


def _stamps(store) -> dict:
    """The per-account resets try stamps (times), as stored in their own file."""
    return store.attempts.read()


def _stamp_of(store, num="1"):
    return _stamps(store).get(UUIDS[num])


def _resets_pass(store, num, read, usage=USAGE, every=3600.0):
    """One fetch of ``num`` as the collector makes it: the usage lease, the
    resets read reserved (and so stamped) right before it is sent, then the
    record of what it answered."""
    claim = store.claim([num], IDENT)[num]
    assert store.reserve_limit_resets(num, IDENT[num], claim, every, account_uuid=UUIDS[num])
    store.record({num: FetchRecord(usage=usage, limit_resets=read)}, IDENT, claims={num: claim})


class TestLimitResetsRecord:
    """``record`` keeps the resets entry under ``lastGood`` with its own time."""

    def _row(self, store, num="1"):
        return json.loads(store.path.read_text(encoding="utf-8"))["accounts"][num]

    def test_a_read_with_a_grant_is_stored_beside_the_windows(self, store, clock):
        _resets_pass(store, "1", _attested(_cedar_with()))
        row = self._row(store)
        entry = row["lastGood"]["limit_resets"]
        assert entry["grants"][0]["left"] == 1 and entry["fetched_at"] == clock.now
        assert (entry["account_uuid"], entry["org_uuid"]) == ("acct-1", "")  # the attested ids
        assert {k: v for k, v in row["lastGood"].items() if k != "limit_resets"} == USAGE
        assert _stamp_of(store) == clock.now
        assert store.entries(IDENT)["1"].last_good["limit_resets"] == entry

    def test_later_usage_reads_without_a_resets_read_carry_the_entry(self, store, clock):
        _resets_pass(store, "1", _attested(_cedar_with()))
        first = self._row(store)["lastGood"]["limit_resets"]
        clock.advance(400)
        newer = {"five_hour": {"pct": 30.0}, "seven_day": {"pct": 11.0}}
        store.record({"1": FetchRecord(usage=newer)}, IDENT)
        row = self._row(store)
        assert row["lastGood"]["five_hour"]["pct"] == 30.0  # the windows moved on
        assert row["lastGood"]["limit_resets"] == first  # the entry, and its own time, did not
        assert _stamp_of(store) == clock.now - 400

    def test_an_adopted_reading_carries_the_entry_like_a_local_read(self, store, clock):
        # import-usage hands over another machine's windows, never a resets
        # entry (list --json does not export one): the slot's own entry and
        # its time stay, as they do across a local usage read.
        _resets_pass(store, "1", _attested(_cedar_with()))
        first = self._row(store)["lastGood"]["limit_resets"]
        clock.advance(400)
        newer = {"five_hour": {"pct": 30.0}, "seven_day": {"pct": 11.0}}
        assert store.adopt({"1": (newer, 0.0)}, IDENT) == {"1"}
        row = self._row(store)
        assert row["lastGood"]["five_hour"]["pct"] == 30.0  # the adopted windows landed
        assert row["lastGood"]["limit_resets"] == first
        assert {k: v for k, v in row["lastGood"].items() if k != "limit_resets"} == newer

    def test_an_adopted_reading_for_another_account_inherits_no_entry(self, store, clock):
        _resets_pass(store, "1", _attested(_cedar_with()))
        clock.advance(400)
        other = {"1": ("someone-else@x.com", "")}
        store.adopt({"1": (USAGE, 0.0)}, other)
        assert "limit_resets" not in self._row(store)["lastGood"]

    def test_a_failed_resets_read_keeps_the_old_entry_and_notes_the_try(self, store, clock):
        _resets_pass(store, "1", _attested(_cedar_with()))
        first = self._row(store)["lastGood"]["limit_resets"]
        clock.advance(4000)
        _resets_pass(store, "1", oauth.LimitResetsRead(None))
        row = self._row(store)
        assert row["lastGood"]["limit_resets"] == first
        assert _stamp_of(store) == clock.now  # paced from the try, not the success
        entry = store.entries(IDENT)["1"]
        assert entry.consecutive_failures == 0 and entry.last_error is None  # the usage read stands

    def test_a_no_grant_answer_removes_the_entry(self, store, clock):
        _resets_pass(store, "1", _attested(_cedar_with()))
        clock.advance(4000)
        _resets_pass(store, "1", _attested(NO_GRANT))
        row = self._row(store)
        assert "limit_resets" not in row["lastGood"]
        assert row["lastGood"] == USAGE
        assert _stamp_of(store) == clock.now

    def test_a_no_grant_account_keeps_a_plain_last_good(self, store, clock):
        _resets_pass(store, "1", _attested(NO_GRANT))
        row = self._row(store)
        assert row["lastGood"] == USAGE  # no key at all for the three accounts without a grant
        assert _stamp_of(store) == clock.now

    def test_the_entry_survives_a_usage_429_like_the_windows(self, store, clock):
        _resets_pass(store, "1", _attested(_cedar_with()))
        before, stamp = self._row(store), _stamp_of(store)
        clock.advance(120)
        store.record({"1": FetchRecord(error="http-429", retry_after_s=30.0)}, IDENT)
        after = self._row(store)
        assert after["lastGood"] == before["lastGood"]
        assert _stamp_of(store) == stamp
        assert after["lastError"] == "http-429"

    def test_a_success_without_windows_drops_the_entry_with_last_good(self, store, clock):
        _resets_pass(store, "1", _attested(_cedar_with()))
        store.record({"1": FetchRecord(usage=None)}, IDENT)
        assert self._row(store)["lastGood"] is None  # never a dict of resets alone

    def test_a_new_account_in_the_slot_inherits_nothing(self, store, clock):
        _resets_pass(store, "1", _attested(_cedar_with()))
        other = {"1": ("someone@else.com", "")}
        store.record({"1": FetchRecord(usage=USAGE)}, other)
        row = self._row(store)
        assert row["email"] == "someone@else.com"
        assert "limit_resets" not in row["lastGood"]
        # The try stamp is the previous account's, kept under its uuid; the
        # new account's interval starts with its own first read.
        assert set(_stamps(store)) == {"acct-1"}

    def test_the_entry_is_parsed_with_the_store_clock(self, store, clock):
        # The fake clock stands at 1_000_000 s. A grant ending a second later
        # is live by it (and long over by the wall clock); one that ended a
        # second earlier is not.
        live = _cedar_with(ends_at="1970-01-12T13:46:41+00:00")  # 1_000_001 s
        _resets_pass(store, "1", _attested(live))
        assert self._row(store)["lastGood"]["limit_resets"]["grants"][0]["left"] == 1
        ended = _cedar_with(ends_at="1970-01-12T13:46:39+00:00")  # 999_999 s
        _resets_pass(store, "2", _attested(ended))
        assert "limit_resets" not in self._row(store, "2")["lastGood"]


class TestLimitResetsDue:
    """Which claimed slots get the rare resets read this pass."""

    def _seed(self, store, read=None, num="1"):
        if read is None:
            store.record({num: FetchRecord(usage=USAGE)}, IDENT)
        else:
            _resets_pass(store, num, read)

    def test_a_slot_never_read_is_due(self, store):
        assert store.limit_resets_due({"1": "acct-1", "2": "acct-2"}, usage_store.LIMIT_RESETS_EVERY_S) == {"1", "2"}
        self._seed(store)  # a usage read without a resets read
        assert store.limit_resets_due({"1": "acct-1"}, usage_store.LIMIT_RESETS_EVERY_S) == {"1"}

    def test_paced_hourly_from_the_last_try(self, store, clock):
        self._seed(store, _attested(NO_GRANT))
        every = usage_store.LIMIT_RESETS_EVERY_S
        assert every == 3600.0
        clock.advance(every - 1)
        assert store.limit_resets_due({"1": "acct-1"}, every) == set()
        clock.advance(1)
        assert store.limit_resets_due({"1": "acct-1"}, every) == {"1"}

    def test_a_failed_try_paces_like_a_success(self, store, clock):
        self._seed(store, oauth.LimitResetsRead(None))
        clock.advance(60)
        assert store.limit_resets_due({"1": "acct-1"}, usage_store.LIMIT_RESETS_EVERY_S) == set()

    def test_the_manual_pace_is_ten_minutes(self, store, clock):
        self._seed(store, _attested(_cedar_with()))
        manual = usage_store.LIMIT_RESETS_MANUAL_EVERY_S
        assert manual == 600.0
        clock.advance(manual - 1)
        assert store.limit_resets_due({"1": "acct-1"}, manual) == set()
        clock.advance(1)
        assert store.limit_resets_due({"1": "acct-1"}, manual) == {"1"}
        assert store.limit_resets_due({"1": "acct-1"}, usage_store.LIMIT_RESETS_EVERY_S) == set()

    def test_the_entry_time_never_paces(self, store, clock):
        # Only the reservation's own stamp paces: an entry, however recent,
        # with no try stamp beside it is due.
        self._seed(store, _attested(_cedar_with()))
        store.attempts.path.write_text(json.dumps({"attempts": {}}), encoding="utf-8")
        clock.advance(60)
        assert store.limit_resets_due({"1": "acct-1"}, usage_store.LIMIT_RESETS_EVERY_S) == {"1"}

    def test_future_entry_failed_refresh_is_paced_from_new_reservation(self, store, clock):
        # The clock is put back two hours after a good read: the entry and the
        # stamp are now dated ahead. The stamp is dropped (a wrong clock's), so
        # the next fetch reserves a read; it fails and carries the entry, still
        # dated ahead, forward. The fetches after it are paced from the new
        # reservation, not kept due by the entry's time.
        every = usage_store.LIMIT_RESETS_EVERY_S
        self._seed(store, _attested(_cedar_with()))
        clock.advance(-7200)
        assert store.limit_resets_due({"1": "acct-1"}, every) == {"1"}
        _resets_pass(store, "1", oauth.LimitResetsRead(None))
        row = json.loads(store.path.read_text())["accounts"]["1"]
        assert row["lastGood"]["limit_resets"]["fetched_at"] > clock.now + 7000  # still ahead
        for _ in range(3):
            clock.advance(60)
            claim = store.claim(["1"], IDENT)["1"]
            assert store.limit_resets_due({"1": "acct-1"}, every) == set()
            assert store.reserve_limit_resets("1", IDENT["1"], claim, every, account_uuid=UUIDS["1"]) is None
        clock.advance(every)
        assert store.limit_resets_due({"1": "acct-1"}, every) == {"1"}

    def test_a_stamp_a_little_ahead_counts_as_just_made(self, store, clock):
        # Within the slack the other clocks allow (codex_usage.dated_ahead),
        # a stamp ahead of the clock is a try just made, not a wrong clock's.
        self._seed(store, _attested(NO_GRANT))
        clock.advance(-200)
        assert store.limit_resets_due({"1": "acct-1"}, usage_store.LIMIT_RESETS_EVERY_S) == set()

    def test_a_stamp_dated_ahead_of_the_clock_is_due(self, store, clock):
        self._seed(store, _attested(NO_GRANT))
        clock.advance(-7200)  # the clock was put back two hours
        assert store.limit_resets_due({"1": "acct-1"}, usage_store.LIMIT_RESETS_EVERY_S) == {"1"}

    @pytest.mark.parametrize("stamp", ["soon", None, True, float("nan")])
    def test_an_unreadable_stamp_is_due(self, store, clock, stamp):
        self._seed(store)
        store.attempts.path.parent.mkdir(parents=True, exist_ok=True)
        store.attempts.path.write_text(json.dumps({"attempts": {"acct-1": stamp}}), encoding="utf-8")
        assert store.limit_resets_due({"1": "acct-1"}, usage_store.LIMIT_RESETS_EVERY_S) == {"1"}

    def test_failed_old_shape_migration_honors_resets_attempt_interval(self, store, clock):
        # An entry in the older, summed shape (written before each grant was
        # kept) is replaced at the next read, which waits out the interval
        # from the last try like any other: a failing read that carries the
        # old entry forward must not let every fetch try again.
        self._seed(store, _attested(_cedar_with()))
        table = json.loads(store.path.read_text(encoding="utf-8"))
        table["accounts"]["1"]["lastGood"]["limit_resets"] = {
            "left": 1, "total": 1, "ends_at": "2099-01-01T00:00:00+00:00", "fetched_at": clock.now,
        }
        store.path.write_text(json.dumps(table), encoding="utf-8")
        every = usage_store.LIMIT_RESETS_EVERY_S
        clock.advance(60)
        assert store.limit_resets_due({"1": "acct-1"}, every) == set()
        clock.advance(every)
        _resets_pass(store, "1", oauth.LimitResetsRead(None))  # the migrating read fails
        assert "grants" not in json.loads(store.path.read_text())["accounts"]["1"]["lastGood"]["limit_resets"]
        for _ in range(3):  # the next fetches, a minute apart, under one lease
            clock.advance(60)
            claim = store.claim(["1"], IDENT)["1"]
            assert store.limit_resets_due({"1": "acct-1"}, every) == set()
            assert store.reserve_limit_resets("1", IDENT["1"], claim, every, account_uuid=UUIDS["1"]) is None
        clock.advance(every)
        assert store.limit_resets_due({"1": "acct-1"}, every) == {"1"}

    def test_another_account_in_the_slot_has_its_own_interval(self, store, clock):
        self._seed(store, _attested(NO_GRANT))
        every = usage_store.LIMIT_RESETS_EVERY_S
        assert store.limit_resets_due({"1": "acct-9"}, every) == {"1"}
        # ... and the same account under a new slot identity keeps its own.
        assert store.limit_resets_due({"1": "acct-1"}, every) == set()


class TestLimitResetsReservation:
    """The resets try is stamped under the lock right before the request is
    sent, fenced by the usage lease, so a read that is made always paces the
    next one: whatever happens to its record afterwards."""

    EVERY = 3600.0

    def _lease(self, store, num="1"):
        return store.reserve([num], IDENT, respect_plans=False)[num]

    def _stamp(self, store, num="1"):
        return _stamp_of(store, num)

    def test_a_reservation_stamps_the_try_before_any_request(self, store, clock):
        claim = self._lease(store)
        assert store.reserve_limit_resets("1", IDENT["1"], claim, self.EVERY, account_uuid=UUIDS["1"]) is not None
        assert self._stamp(store) == clock.now
        # The same pass asking again (a retry inside the fetch) is refused.
        assert store.reserve_limit_resets("1", IDENT["1"], claim, self.EVERY, account_uuid=UUIDS["1"]) is None

    def test_resets_attempt_survives_collector_loss_and_lease_expiry(self, store, clock):
        # Collector A wins the usage lease and the resets reservation, sends
        # the request, and is killed before it records anything.
        claim_a = self._lease(store)
        assert store.reserve_limit_resets("1", IDENT["1"], claim_a, self.EVERY, account_uuid=UUIDS["1"]) is not None
        clock.advance(usage_store.CLAIM_TTL_S + 1)  # A's lease runs out
        claim_b = self._lease(store)  # collector B takes the slot over
        assert claim_b != claim_a
        assert store.reserve_limit_resets("1", IDENT["1"], claim_b, self.EVERY, account_uuid=UUIDS["1"]) is None
        clock.advance(self.EVERY)
        claim_c = self._lease(store)
        assert store.reserve_limit_resets("1", IDENT["1"], claim_c, self.EVERY, account_uuid=UUIDS["1"]) is not None

    def test_no_reservation_without_the_usage_lease(self, store, clock):
        claim = self._lease(store)
        assert store.reserve_limit_resets("1", IDENT["1"], "someone-elses", self.EVERY, account_uuid=UUIDS["1"]) is None
        assert store.reserve_limit_resets("1", ("other@x.com", ""), claim, self.EVERY, account_uuid=UUIDS["1"]) is None
        assert store.reserve_limit_resets("2", IDENT["2"], claim, self.EVERY, account_uuid=UUIDS["2"]) is None  # no row, no lease
        assert self._stamp(store) is None

    def test_a_lock_that_cannot_be_had_refuses_the_read(self, store, clock, monkeypatch):
        from claude_swap.exceptions import LockError

        claim = self._lease(store)

        def busy():
            raise LockError("held")

        monkeypatch.setattr(store, "_lock", busy)
        assert store.reserve_limit_resets("1", IDENT["1"], claim, self.EVERY, account_uuid=UUIDS["1"]) is None

    def test_recording_an_answer_no_account_was_named_for_does_not_stamp(self, store, clock):
        # The record fills in the result; it stamps only an account the
        # server named (see TestLimitResetsStampsPerAccount), never on its own.
        store.record({"1": FetchRecord(usage=USAGE, limit_resets=oauth.LimitResetsRead(_cedar_with()))}, IDENT)
        assert _stamps(store) == {}



class TestUnattestedLimitResets:
    def test_an_answer_no_account_was_attested_for_is_not_kept(self, store, clock):
        # The profile probe failed (no account named): the answer is kept no
        # more than a failed read, the previous entry stays and the try stands.
        _resets_pass(store, "1", _attested(_cedar_with()))
        before = json.loads(store.path.read_text())["accounts"]["1"]
        clock.advance(4000)
        _resets_pass(store, "1", oauth.LimitResetsRead(_cedar_with(left=5)))
        after = json.loads(store.path.read_text())["accounts"]["1"]
        assert after["lastGood"]["limit_resets"] == before["lastGood"]["limit_resets"]
        assert _stamp_of(store) == clock.now
        clock.advance(4000)
        _resets_pass(store, "1", oauth.LimitResetsRead(NO_GRANT))  # nor an unattested "no grant"
        assert json.loads(store.path.read_text())["accounts"]["1"]["lastGood"]["limit_resets"]



class TestLimitResetsAttemptsFile:
    """The try stamps live in their own file, keyed by account uuid: nothing
    that rewrites usage.json can touch them, and nothing in them can break a
    usage read."""

    EVERY = 3600.0

    def test_the_file_sits_beside_usage_json_with_its_own_lock(self, store, clock):
        _resets_pass(store, "1", _attested(_cedar_with()))
        assert store.attempts.path == store.path.parent / "limit_resets_attempts.json"
        stored = json.loads(store.attempts.path.read_text())["attempts"]
        assert list(stored) == ["acct-1"] and stored["acct-1"]["t"] == clock.now
        assert re.fullmatch(r"[0-9a-f]{32}", stored["acct-1"]["id"])  # the reservation's own token
        assert "limitResetsAttempts" not in json.loads(store.path.read_text())
        assert all("limitResetsAttemptAt" not in row for row in json.loads(store.path.read_text())["accounts"].values())

    def test_usage_json_rewrite_cannot_erase_resets_attempts(self, store, clock):
        # A writer that knows only schemaVersion and accounts (an older build's
        # store) rewrites usage.json in full.
        _resets_pass(store, "1", _attested(_cedar_with()))
        table = json.loads(store.path.read_text())
        store.path.write_text(json.dumps({"schemaVersion": table["schemaVersion"], "accounts": table["accounts"]}))
        clock.advance(1)
        assert store.limit_resets_due({"1": "acct-1"}, self.EVERY) == set()
        claim = store.claim(["1"], IDENT)["1"]
        assert store.reserve_limit_resets("1", IDENT["1"], claim, self.EVERY, account_uuid="acct-1") is None

    def test_renew_heal_preserves_resets_attempts(self, store, clock):
        # cswap-renew's heal writes back a usage.json of schemaVersion and the
        # accounts it healed, nothing else.
        _resets_pass(store, "1", _attested(_cedar_with()))
        healed = {"schemaVersion": 2, "accounts": {"1": {"email": "a@x.com", "organizationUuid": "",
                                                         "authDeadStrikes": 0, "lastError": None}}}
        store.path.write_text(json.dumps(healed, indent=2))
        clock.advance(1)
        assert _stamps(store) == {"acct-1": clock.now - 1}
        assert store.limit_resets_due({"1": "acct-1"}, self.EVERY) == set()

    def test_oversized_attempt_integer_does_not_break_usage_reads(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        huge = "1" + "0" * 400  # valid JSON, too large for a float
        store.attempts.path.write_text(
            '{"attempts": {"acct-1": %s, "acct-2": "junk", "": 5, "acct-3": %r, "acct-4": true}}'
            % (huge, clock.now)
        )
        assert store.attempts.read() == {"acct-3": clock.now}  # the rest dropped, nothing raised
        assert store.entries(IDENT)["1"].last_good == USAGE
        store.claim(["2"], IDENT)
        store.clear_dead_token(["1"], IDENT)
        assert store.limit_resets_due({"1": "acct-1", "3": "acct-3"}, self.EVERY) == {"1"}

    @pytest.mark.parametrize("text", ["", "{not json", "[]", '{"attempts": []}', '{"attempts": {"a": NaN}}'])
    def test_an_unreadable_file_reads_as_no_stamps(self, store, clock, text):
        store.attempts.path.parent.mkdir(parents=True, exist_ok=True)
        store.attempts.path.write_text(text)
        assert store.attempts.read() == {}
        assert store.limit_resets_due({"1": "acct-1"}, self.EVERY) == {"1"}

    def test_the_stamp_survives_the_rows_replacement(self, store, clock):
        _resets_pass(store, "1", _attested(_cedar_with()))
        moved = {"1": ("a@x.com", "org-new")}  # the slot's identity changes: the row is replaced
        store.record({"1": FetchRecord(usage=USAGE)}, moved)
        clock.advance(60)
        assert store.limit_resets_due({"1": "acct-1"}, self.EVERY) == set()
        claim = store.claim(["1"], moved)["1"]
        assert store.reserve_limit_resets("1", moved["1"], claim, self.EVERY, account_uuid="acct-1") is None

    def test_stamps_older_than_a_week_are_dropped_on_write(self, store, clock):
        _resets_pass(store, "1", _attested(_cedar_with()))
        clock.advance(usage_store.LIMIT_RESETS_ATTEMPTS_KEEP_S - 10)
        _resets_pass(store, "2", oauth.LimitResetsRead(None))
        assert set(_stamps(store)) == {"acct-1", "acct-2"}  # a week old: still kept
        clock.advance(20)
        assert store.attempts.reserve("acct-3", self.EVERY)
        assert set(_stamps(store)) == {"acct-2", "acct-3"}

    def test_a_lock_that_cannot_be_had_refuses_the_reservation(self, store, clock, monkeypatch):
        from claude_swap.exceptions import LockError

        class Busy:
            def __init__(self, *_a, **_k):
                pass

            def __enter__(self):
                raise LockError("held")

            def __exit__(self, *_a):
                return False

        monkeypatch.setattr(usage_store, "FileLock", Busy)
        assert store.attempts.reserve("acct-1", self.EVERY) is None
        assert _stamps(store) == {}

    def test_a_slot_without_a_stored_uuid_is_never_due(self, store, clock):
        assert store.limit_resets_due({"1": ""}, self.EVERY) == set()
        claim = store.claim(["1"], IDENT)["1"]
        assert store.reserve_limit_resets("1", IDENT["1"], claim, self.EVERY, account_uuid="") is None


class TestLimitResetsReservationTokens:
    """Each stamp carries the token of the reservation that wrote it."""

    EVERY = 3600.0

    def test_a_reservation_owns_its_stamp_until_a_newer_one_takes_it(self, store, clock):
        first = store.attempts.reserve("acct-1", self.EVERY)
        assert first and store.attempts.holds("acct-1", first)
        clock.advance(self.EVERY)
        second = store.attempts.reserve("acct-1", self.EVERY)
        assert second and second != first
        assert not store.attempts.holds("acct-1", first)
        assert store.attempts.holds("acct-1", second)
        assert not store.attempts.holds("acct-1", None) and not store.attempts.holds("acct-9", second)

    def test_a_bare_number_entry_paces_but_is_never_owned(self, store, clock):
        store.attempts.path.parent.mkdir(parents=True, exist_ok=True)
        store.attempts.path.write_text(json.dumps({"attempts": {"acct-1": clock.now}}))
        assert store.attempts.read() == {"acct-1": clock.now}
        assert store.attempts.reserve("acct-1", self.EVERY) is None  # still paced by it
        assert not store.attempts.holds("acct-1", "anything")

    def test_the_slot_gate_admits_its_own_account_only_while_it_holds_the_stamp(self, store, clock):
        claim = store.claim(["1"], IDENT)["1"]
        gate = usage_store.SlotResetsGate(store, "1", IDENT["1"], claim, self.EVERY, "acct-1")
        assert not gate.admit("acct-1")  # nothing reserved yet
        assert gate.reserve()
        assert gate.admit("acct-1")
        clock.advance(self.EVERY)
        assert store.attempts.reserve("acct-1", self.EVERY)  # a newer collector's reservation
        assert not gate.admit("acct-1")

    def test_the_slot_gate_reserves_another_account_it_is_handed(self, store, clock):
        claim = store.claim(["1"], IDENT)["1"]
        gate = usage_store.SlotResetsGate(store, "1", IDENT["1"], claim, self.EVERY, "acct-1")
        assert gate.reserve()
        assert gate.admit("acct-x")  # due: reserved and stamped
        assert "acct-x" in store.attempts.read()
        other = usage_store.SlotResetsGate(store, "2", IDENT["2"], store.claim(["2"], IDENT)["2"], self.EVERY, "acct-2")
        assert other.reserve()
        assert not other.admit("acct-x")  # already read this interval


class TestLimitResetsTrimRoster:
    """The trim spares every account in the roster."""

    EVERY = 3600.0
    WEEK = usage_store.LIMIT_RESETS_ATTEMPTS_KEEP_S

    def _store(self, tmp_path, clock, roster):
        return UsageStore(tmp_path / "rostered", clock=clock, roster=roster)

    def test_only_departed_accounts_older_than_a_week_are_dropped(self, tmp_path, clock):
        store = self._store(tmp_path, clock, lambda: {"acct-1"})
        assert store.attempts.reserve("acct-1", self.EVERY)  # in the roster
        assert store.attempts.reserve("acct-old", self.EVERY)  # left, and will age out
        clock.advance(self.WEEK - 60)
        assert store.attempts.reserve("acct-new", self.EVERY)  # left recently
        clock.advance(120)
        assert store.attempts.reserve("acct-2", self.EVERY)  # a write, a week and a minute on
        assert set(store.attempts.read()) == {"acct-1", "acct-new", "acct-2"}

    @pytest.mark.parametrize("roster", [lambda: None, lambda: (_ for _ in ()).throw(OSError("torn"))],
                             ids=["unreadable", "raises"])
    def test_an_unreadable_roster_drops_nothing(self, tmp_path, clock, roster):
        store = self._store(tmp_path, clock, roster)
        assert store.attempts.reserve("acct-1", self.EVERY)
        clock.advance(self.WEEK * 3)
        assert store.attempts.reserve("acct-2", self.EVERY)
        assert set(store.attempts.read()) == {"acct-1", "acct-2"}

    def test_the_switcher_hands_its_roster_to_the_trim(self, temp_home, sample_sequence_data):
        from claude_swap.switcher import ClaudeAccountSwitcher

        s = ClaudeAccountSwitcher()
        s._setup_directories()
        sample_sequence_data["accounts"]["2"]["uuid"] = ""  # a token-only slot has no uuid to keep
        s._write_json(s.sequence_file, sample_sequence_data)
        assert s._usage_store.attempts._roster_now() == {"uuid-1"}
        s.sequence_file.write_text("{torn")
        assert s._usage_store.attempts._roster_now() is None


class TestLimitResetsAttemptsConcurrency:
    def test_concurrent_attempts_writers_preserve_all_accounts(self, tmp_path):
        import threading

        store = UsageStore(tmp_path / "cache")  # the real clock and the real file
        accounts = [f"acct-{i}" for i in range(12)]
        start = threading.Barrier(len(accounts))
        tokens = {}

        def reserve(account):
            start.wait()
            tokens[account] = store.attempts.reserve(account, 3600.0)

        threads = [threading.Thread(target=reserve, args=(a,)) for a in accounts]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert all(tokens[a] for a in accounts)  # every writer got its turn
        assert set(store.attempts.read()) == set(accounts)  # and no write lost another's
        assert all(store.attempts.holds(a, tokens[a]) for a in accounts)


_RESERVE_IN_A_PROCESS = """
import json, os, sys, time
from pathlib import Path
from claude_swap.usage_store import UsageStore
cache, here, accounts = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3].split(",")
store = UsageStore(cache)
(here / f"ready-{os.getpid()}").write_text("")
deadline = time.monotonic() + 20
while not (here / "go").exists() and time.monotonic() < deadline:
    time.sleep(0.001)
print(json.dumps({a: store.attempts.reserve(a, 3600.0) for a in accounts}))
"""


class TestLimitResetsAttemptsAcrossReadersAndProcesses:
    def test_holds_during_atomic_replace_sees_complete_entry(self, tmp_path):
        import threading

        store = UsageStore(tmp_path / "cache")  # the real clock and the real file
        attempts = store.attempts
        token = attempts.reserve("acct-1", 3600.0)
        now = time.time()
        # Two complete versions of a large file, both holding acct-1's
        # reservation, written over each other as fast as they go.
        small = {"acct-1": (now, token), **{f"acct-{i}": (now, f"{i:032x}") for i in range(2, 50)}}
        large = {"acct-1": (now, token), **{f"acct-{i}": (now, f"{i:032x}") for i in range(2, 900)}}
        attempts._write(small, time.time())  # the reader starts on one of the two
        both = {len(small), len(large)}
        stop = threading.Event()
        written = 0  # the writes that are finished

        # Windows refuses a read during a replace. 5 ms of rest outlasts the
        # reader's first retry delays (2 and 4 ms), so a retry finds the file at rest.
        rest = 0 if os.name == "posix" else 0.005

        def writer():
            nonlocal written
            while not stop.is_set():
                for version in (large, small):
                    attempts._write(version, time.time())
                    written += 1
                    if rest:
                        stop.wait(rest)

        thread = threading.Thread(target=writer)
        holds, sizes = [], set()

        def read():
            holds.append(attempts.holds("acct-1", token))
            sizes.add(len(attempts.read()))

        thread.start()
        try:
            for _ in range(600):
                read()
            # A live thread is no proof of a replace, and a fast reader can be
            # here before the first one. So it reads on until the writer has
            # finished two more and both versions have been read.
            enough, deadline = written + 2, time.monotonic() + 30
            while (written < enough or not both <= sizes) and thread.is_alive() and time.monotonic() < deadline:
                read()
            assert thread.is_alive() and written >= enough and both <= sizes, (
                f"the file was not replaced while it was read: {written} writes finished "
                f"({enough} needed), writer alive: {thread.is_alive()}, "
                f"sizes read: {sorted(sizes)} (both of {sorted(both)} needed)"
            )
        finally:
            stop.set()
            thread.join(10)
        assert all(holds)  # never a torn or empty file ...
        assert sizes == both  # ... only the old version or the new one

    @staticmethod
    def _refuse_the_next_read(monkeypatch) -> list[Path]:
        """Windows refuses for a moment to open a file another process is just
        renaming onto: the next read meets that, the ones after it do not.
        Returns the path of every read from here on."""
        refused = PermissionError(errno.EACCES, "Permission denied")
        refused.winerror = None  # what a refused open carries there: errno only
        real_read, reads = Path.read_text, []

        def read_text(path, *args, **kwargs):
            reads.append(path)
            if len(reads) == 1:
                raise refused
            return real_read(path, *args, **kwargs)

        # Windows for the read alone: the lock below it stays this system's.
        monkeypatch.setattr("claude_swap.fsutil.sys", SimpleNamespace(platform="win32"))
        monkeypatch.setattr(Path, "read_text", read_text)
        return reads

    @staticmethod
    def _assert_read_past_the_refusal(reads, path):
        """The refused read was ``path``'s and was tried again. How often is
        not fixed: on a real Windows a scanner can refuse the next one too."""
        assert len(reads) >= 2 and set(reads) == {path}, reads

    def test_holds_waits_out_a_replace_under_way_on_windows(self, tmp_path, monkeypatch):
        # A refused read is not an empty file: the stamp is still ours.
        attempts = UsageStore(tmp_path / "cache").attempts
        token = attempts.reserve("acct-1", 3600.0)
        reads = self._refuse_the_next_read(monkeypatch)
        assert attempts.holds("acct-1", token) is True
        self._assert_read_past_the_refusal(reads, attempts.path)

    def test_reserve_keeps_the_other_stamps_past_a_refused_read_on_windows(self, store, clock, monkeypatch):
        # reserve writes back what it read: a refused read taken for an empty
        # file would write every other account's stamp away. The stamp's time
        # says when the account is due again, so it stays as it was too.
        attempts = store.attempts
        first = attempts.reserve("acct-1", 3600.0)
        stamp = attempts.read()["acct-1"]
        clock.advance(60)
        reads = self._refuse_the_next_read(monkeypatch)
        second = attempts.reserve("acct-2", 3600.0)
        during = list(reads)
        assert attempts.read() == {"acct-1": stamp, "acct-2": stamp + 60}
        assert attempts.holds("acct-1", first)
        assert attempts.holds("acct-2", second)
        self._assert_read_past_the_refusal(during, attempts.path)

    def test_multiprocess_same_account_reservation_has_one_winner(self, tmp_path):
        import subprocess
        import sys

        cache = tmp_path / "cache"
        script = tmp_path / "reserve_in_a_process.py"
        script.write_text(_RESERVE_IN_A_PROCESS)
        accounts = [f"acct-{i}" for i in range(50)]
        procs = [
            subprocess.Popen(
                [sys.executable, str(script), str(cache), str(tmp_path), ",".join(accounts)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for _ in range(2)
        ]
        deadline = time.monotonic() + 30
        while len(list(tmp_path.glob("ready-*"))) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        (tmp_path / "go").write_text("")  # both start reserving at once
        results = []
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            assert proc.returncode == 0, err
            results.append(json.loads(out))
        stored = json.loads((cache / "limit_resets_attempts.json").read_text())["attempts"]
        for account in accounts:
            winners = [r[account] for r in results if r[account]]
            assert len(winners) == 1, (account, results[0][account], results[1][account])
            assert stored[account]["id"] == winners[0]  # the file holds the winner's token


class TestAdopt:
    """Readings another machine took for the same account (``import-usage``)."""

    def test_reading_is_backdated_by_its_age(self, store, clock):
        assert store.adopt({"1": (USAGE, 40.0)}, IDENT) == {"1"}
        entry = store.entries(IDENT)["1"]
        assert entry.last_good == USAGE
        assert entry.fetched_at == clock.now - 40.0
        assert entry.age_s == 40.0

    def test_never_downgrades_a_newer_local_reading(self, store, clock):
        local = {"five_hour": {"pct": 60.0}}
        store.record({"1": FetchRecord(usage=local)}, IDENT)
        clock.advance(10)
        # Measured 30s ago elsewhere: older than this machine's own fetch.
        assert store.adopt({"1": (USAGE, 30.0)}, IDENT) == set()
        assert store.entries(IDENT)["1"].last_good == local

    def test_fetch_state_is_left_alone(self, store, clock):
        # Failures, backoff and the 429 marker describe this machine's own
        # requests; a reading from elsewhere is no evidence about them.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        before = store.entries(IDENT)["1"]
        store.adopt({"1": (USAGE, 0.0)}, IDENT)
        after = store.entries(IDENT)["1"]
        assert after.last_good == USAGE
        assert after.consecutive_failures == before.consecutive_failures == 1
        assert after.last_error == "http-429"
        assert after.backoff_until == before.backoff_until
        assert after.last_429_at == before.last_429_at

    def test_hold_keeps_every_mode_off_until_it_lapses(self, store, clock):
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=600.0)
        clock.advance(SERVE_TTL_S + 1)  # stale: every mode would fetch now
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}
        assert store.reserve(
            ["1"], IDENT, respect_plans=False, repair_overslept=True
        ) == {}
        clock.advance(600.0)  # nobody renewed it
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_held_reading_stays_decision_trusted(self, store, clock):
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=900.0)
        clock.advance(STALE_OK_S + 1)
        entry = store.entries(IDENT)["1"]
        assert entry.held(clock.now)
        assert entry.decision_value() == USAGE
        clock.advance(900.0)
        assert store.entries(IDENT)["1"].decision_value() is None

    def test_hold_never_outlives_the_trust_ceiling(self, store, clock):
        # A reading already 3000s old may be trusted for 600s more, so a 3600s
        # hold is cut to that: a slot never sits unfetched on data too old to
        # act on.
        store.adopt({"1": (USAGE, 3000.0)}, IDENT, hold_s=3600.0)
        entry = store.entries(IDENT)["1"]
        assert entry.held_until == pytest.approx(entry.fetched_at + TRUST_MAX_AGE_S)
        clock.advance(TRUST_MAX_AGE_S - 3000.0)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_latest_hold_wins(self, store, clock):
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=900.0)
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=60.0)
        assert store.entries(IDENT)["1"].held_until == clock.now + 60.0

    @staticmethod
    def _rejected_reading(
        clock, deadline_in: float, retry_after_s: float | None = 3600.0
    ) -> dict:
        """A setup-token header-probe reading refused for quota (see
        ``oauth.request_usage_via_probe``), its ``resets_at`` stamp
        ``deadline_in`` seconds from this clock's now. With a Retry-After
        that stamp is the server's deadline; without one it is the quota
        reset copied from the unified headers."""
        from datetime import datetime, timezone

        resets_at = datetime.fromtimestamp(
            clock.now + deadline_in, tz=timezone.utc
        ).isoformat()
        return {
            **USAGE,
            "rejected": {"retry_after_s": retry_after_s, "resets_at": resets_at},
            "source": oauth.USAGE_SOURCE_HEADERS,
        }

    def test_rejection_deadline_carries_over_as_backoff(self, store, clock):
        """A refused probe's deadline binds every machine: an adopted
        reading's absolute ``resets_at`` becomes this store's backoff, so no
        collector probes before it ends. The Retry-After (3600s) was
        relative to the other machine's fetch, so it is not re-added."""
        reading = self._rejected_reading(clock, 1800.0)
        assert store.adopt({"1": (reading, 1800.0)}, IDENT) == {"1"}
        entry = store.entries(IDENT)["1"]
        assert entry.backoff_until == pytest.approx(clock.now + 1800.0)
        assert entry.last_error is None and entry.consecutive_failures == 0
        clock.advance(SERVE_TTL_S + 1)  # stale: every mode would fetch now
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        clock.advance(1800.0)
        assert set(store.reserve(["1"], IDENT, respect_plans=False)) == {"1"}

    def test_rejection_without_retry_after_installs_no_backoff(self, store, clock):
        """No Retry-After means ``resets_at`` is the quota reset, not a
        deadline: like the local path (``record``), adoption leaves the row
        on bounded polling so an early quota grant is still observed."""
        reading = self._rejected_reading(clock, 1800.0, retry_after_s=None)
        assert store.adopt({"1": (reading, 0.0)}, IDENT) == {"1"}
        assert store.entries(IDENT)["1"].backoff_until is None
        # The same reading recorded locally installs none either.
        store.record({"2": FetchRecord(usage=reading)}, IDENT)
        assert store.entries(IDENT)["2"].backoff_until is None

    def test_past_or_unadopted_rejection_leaves_backoff_alone(self, store, clock):
        # A deadline already behind us is no reason to wait.
        store.adopt({"1": (self._rejected_reading(clock, -10.0), 0.0)}, IDENT)
        assert store.entries(IDENT)["1"].backoff_until is None
        # A reading older than this machine's own is not adopted, deadline
        # included.
        store.record({"2": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(10)
        assert store.adopt({"2": (self._rejected_reading(clock, 1800.0), 30.0)}, IDENT) == set()
        assert store.entries(IDENT)["2"].backoff_until is None

    def test_rejection_deadline_never_shortens_and_is_capped(self, store, clock):
        # This machine's own 429 already parks the row past the deadline.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=4000.0)}, IDENT
        )
        parked = store.entries(IDENT)["1"].backoff_until
        assert parked > clock.now + 1800.0
        store.adopt({"1": (self._rejected_reading(clock, 1800.0), 0.0)}, IDENT)
        assert store.entries(IDENT)["1"].backoff_until == parked
        # An absurd deadline is bounded like a 429's ask.
        store.adopt({"2": (self._rejected_reading(clock, 10 * 86400.0), 0.0)}, IDENT)
        assert store.entries(IDENT)["2"].backoff_until == pytest.approx(
            clock.now + usage_store.RETRY_AFTER_FLOOR_CAP_S
        )

    def _usage_resetting_in(self, clock, five_hour_s, scoped_s=None):
        from datetime import datetime, timezone

        def iso(ahead):
            return (
                datetime.fromtimestamp(clock.now + ahead, tz=timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )

        usage = {
            "five_hour": {"pct": 25.0, "resets_at": iso(five_hour_s)},
            "seven_day": {"pct": 10.0, "resets_at": iso(86_400.0)},
        }
        if scoped_s is not None:
            usage["scoped"] = [{"name": "Fable", "pct": 5.0, "resets_at": iso(scoped_s)}]
        return usage

    def test_hold_stops_at_the_readings_earliest_reset(self, store, clock):
        # Once a window rolls over, the held reading no longer describes it:
        # the hold must not keep this machine from reading the new window.
        usage = self._usage_resetting_in(clock, 300.0)
        store.adopt({"1": (usage, 0.0)}, IDENT, hold_s=900.0)
        assert store.entries(IDENT)["1"].held_until == pytest.approx(clock.now + 300.0)
        clock.advance(300.0)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_a_scoped_windows_reset_caps_the_hold_too(self, store, clock):
        # A scoped window counts whichever models this machine watches.
        usage = self._usage_resetting_in(clock, 3000.0, scoped_s=120.0)
        store.adopt({"1": (usage, 0.0)}, IDENT, hold_s=900.0)
        assert store.entries(IDENT)["1"].held_until == pytest.approx(clock.now + 120.0)

    def test_the_cap_comes_from_the_reading_kept(self, store, clock):
        # This machine's own reading is newer, so it is the one kept, and its
        # reset is the one the hold must not outrun.
        store.record({"1": FetchRecord(usage=self._usage_resetting_in(clock, 120.0))}, IDENT)
        imported = self._usage_resetting_in(clock, 3000.0)
        assert store.adopt({"1": (imported, 30.0)}, IDENT, hold_s=900.0) == set()
        assert store.entries(IDENT)["1"].held_until == pytest.approx(clock.now + 120.0)

    def test_a_reading_from_before_a_reset_is_not_held(self, store, clock):
        usage = self._usage_resetting_in(clock, -60.0)
        assert store.adopt({"1": (usage, 600.0)}, IDENT, hold_s=900.0) == {"1"}
        assert store.entries(IDENT)["1"].held_until is None

    def test_zero_hold_lifts_an_existing_hold(self, store, clock):
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=900.0)
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=0.0)
        assert store.entries(IDENT)["1"].held_until is None
        clock.advance(SERVE_TTL_S + 1)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_no_hold_leaves_an_existing_hold_alone(self, store, clock):
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=900.0)
        store.adopt({"1": (USAGE, 0.0)}, IDENT)
        assert store.entries(IDENT)["1"].held_until == clock.now + 900.0

    def test_due_candidate_skips_a_held_slot(self, store, clock):
        store.adopt({"1": (USAGE, 0.0), "2": (USAGE, 0.0)}, IDENT, hold_s=600.0)
        plan = (clock.now + 60.0, 60.0)
        store.set_poll_plan({"1": plan, "2": plan}, IDENT)
        clock.advance(61)  # both plans due
        assert due_candidate(["1", "2"], store.entries(IDENT), clock.now) is None

    def test_a_claimed_fetch_still_records(self, store, clock):
        # A local collector already won the fetch when the reading arrives:
        # its lease is untouched, and its own newer result lands normally.
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        store.adopt({"1": (USAGE, 5.0)}, IDENT, hold_s=600.0)
        local = {"five_hour": {"pct": 61.0}}
        assert store.record({"1": FetchRecord(usage=local)}, IDENT, claims) == {"1"}
        assert store.entries(IDENT)["1"].last_good == local

    def test_row_of_another_account_is_replaced(self, store):
        store.record({"2": FetchRecord(usage=USAGE)}, {"2": ("old@x.com", "")})
        store.adopt({"2": (USAGE, 0.0)}, IDENT)
        row = json.loads(store.path.read_text(encoding="utf-8"))["accounts"]["2"]
        assert (row["email"], row["organizationUuid"]) == IDENT["2"]


class TestFreshBesideStruckOk:
    """``fresh`` (``cswap list --fresh``) and upstream's ``struck_ok`` meet in
    ``reserve``: the dead-token guard runs first, and ``fresh`` lifts only
    "not due yet" (the serve TTL and the poll plan)."""

    def _struck_inside_the_ttl(self, store, clock):
        """Slot 1 read just now, its next poll far ahead, and struck dead."""
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT, plans={"1": (clock.now + 600.0, 600.0)})
        table = json.loads(store.path.read_text())
        table["accounts"]["1"]["authDeadStrikes"] = usage_store.AUTH_DEAD_STRIKES
        store.path.write_text(json.dumps(table))
        clock.advance(1)

    def test_fresh_never_re_measures_a_struck_row_upstream_holds_back(self, store, clock):
        self._struck_inside_the_ttl(store, clock)
        assert store.reserve(["1"], IDENT, respect_plans=True, fresh=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False, fresh=True) == {}

    def test_fresh_lifts_not_due_yet_for_a_slot_named_struck_ok(self, store, clock):
        self._struck_inside_the_ttl(store, clock)
        # Named struck_ok, it is still not due inside the TTL ...
        assert store.reserve(["1"], IDENT, respect_plans=True, struck_ok={"1"}) == {}
        # ... until a forced re-measure asks for it now.
        won = store.reserve(["1"], IDENT, respect_plans=True, fresh=True, struck_ok={"1"})
        assert set(won) == {"1"}

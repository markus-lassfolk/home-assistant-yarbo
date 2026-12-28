"""Tests for YarboDataCoordinator background task error handling.

Regression tests for GlitchTip #34: RuntimeError: Event loop is closed.
Verifies that background tasks (_telemetry_loop, _heartbeat_watchdog,
_diagnostic_polling_loop) exit gracefully when the asyncio event loop is
closed during HA shutdown, rather than propagating an unhandled exception.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.community_yarbo.const import (
    DEFAULT_TELEMETRY_THROTTLE,
    OPT_TELEMETRY_THROTTLE,
)
from custom_components.community_yarbo.coordinator import YarboDataCoordinator


async def _loop_closed_gen() -> AsyncGenerator[Any, None]:
    """Async generator that immediately raises RuntimeError: Event loop is closed."""
    raise RuntimeError("Event loop is closed")
    yield  # pragma: no cover -- makes this function an async generator


async def _other_runtime_error_gen() -> AsyncGenerator[Any, None]:
    """Async generator that raises an unrelated RuntimeError immediately."""
    raise RuntimeError("Some other runtime error")
    yield  # pragma: no cover -- makes this function an async generator


def _make_coordinator_for_tasks() -> YarboDataCoordinator:
    """Build a minimal coordinator for background-task tests.

    Uses object.__new__ to bypass __init__ and manually injects the
    minimum state that the background task methods require.
    """
    with patch(
        "custom_components.community_yarbo.coordinator.DataUpdateCoordinator.__init__",
        return_value=None,
    ):
        coord = object.__new__(YarboDataCoordinator)
        entry = MagicMock()
        entry.entry_id = "test_entry_id"
        entry.options = {OPT_TELEMETRY_THROTTLE: DEFAULT_TELEMETRY_THROTTLE}
        entry.data = {"robot_name": "TestBot", "broker_host": "192.0.2.1"}
        coord._entry = entry  # type: ignore[attr-defined]
        coord._throttle_interval = DEFAULT_TELEMETRY_THROTTLE  # type: ignore[attr-defined]
        coord._last_update = 0.0  # type: ignore[attr-defined]
        coord._last_seen = None  # type: ignore[attr-defined]
        coord._issue_active = False  # type: ignore[attr-defined]
        coord._controller_lost_active = False  # type: ignore[attr-defined]
        coord._plan_summaries = []  # type: ignore[attr-defined]
        coord._plan_by_id = {}  # type: ignore[attr-defined]
        coord._last_plan_fetch_attempt = 0.0  # type: ignore[attr-defined]
        coord._plan_fetch_retry_cooldown_sec = 120.0  # type: ignore[attr-defined]
        coord._recorder = MagicMock()  # type: ignore[attr-defined]
        coord._recorder.enabled = False  # type: ignore[attr-defined]
        coord._online_timer_cancel = None  # type: ignore[attr-defined]
        coord._update_count = 0  # type: ignore[attr-defined]
        coord._diagnostic_lock = asyncio.Semaphore(1)  # type: ignore[attr-defined]

        # Mock hass
        hass = MagicMock()
        hass.async_add_executor_job = AsyncMock()
        hass.async_create_task = MagicMock()
        coord.hass = hass  # type: ignore[attr-defined]

        # Mock client
        client = MagicMock()
        coord.client = client  # type: ignore[attr-defined]

        coord.last_update_success = True  # type: ignore[attr-defined]
        coord.data = None  # type: ignore[attr-defined]

    return coord  # type: ignore[return-value]


class TestTelemetryLoopEventLoopClosed:
    """GlitchTip #34: _telemetry_loop stops gracefully when event loop closes."""

    async def test_telemetry_loop_exits_on_event_loop_closed(self) -> None:
        """_telemetry_loop must return (not raise) when RuntimeError: Event loop is closed."""
        coord = _make_coordinator_for_tasks()
        coord.client.watch_telemetry = MagicMock(side_effect=lambda: _loop_closed_gen())

        # Should return without raising — not propagate the RuntimeError
        await asyncio.wait_for(coord._telemetry_loop(), timeout=2.0)

    async def test_telemetry_loop_retries_on_other_runtime_errors(self) -> None:
        """_telemetry_loop must keep retrying on RuntimeErrors unrelated to loop closure."""
        coord = _make_coordinator_for_tasks()
        coord.client.watch_telemetry = MagicMock(side_effect=lambda: _other_runtime_error_gen())

        # Should not return immediately — task keeps retrying (sleeping) for other RuntimeErrors
        task = asyncio.create_task(coord._telemetry_loop())
        try:
            # Give it a moment to process the exception and enter the retry sleep
            await asyncio.sleep(0.05)
            # Task should still be running (sleeping in retry), not completed
            assert not task.done(), (
                "Task should be retrying, not exiting, for non-loop-closed RuntimeErrors"
            )
        finally:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


class TestTelemetryLoopStreamEnds:
    """_telemetry_loop must yield when the stream ends while MQTT is disconnected."""

    async def test_telemetry_loop_does_not_spin_when_stream_ends(self) -> None:
        """A stream that ends at once must not starve the event loop."""
        coord = _make_coordinator_for_tasks()
        calls = 0

        async def _ended_gen() -> AsyncGenerator[Any, None]:
            nonlocal calls
            calls += 1
            if calls > 100:
                # A spinning loop never yields, so a timeout could not stop it.
                raise asyncio.CancelledError
            return
            yield  # pragma: no cover -- makes this function an async generator

        coord.client.watch_telemetry = MagicMock(side_effect=lambda: _ended_gen())

        task = asyncio.create_task(coord._telemetry_loop())
        try:
            await asyncio.sleep(0.05)
            assert calls == 1, f"Stream restarted {calls} times without a pause"
            assert not task.done()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_telemetry_loop_restarts_stream_after_pause(self) -> None:
        """Telemetry must resume once MQTT is connected again."""
        coord = _make_coordinator_for_tasks()
        coord.async_set_updated_data = MagicMock()  # type: ignore[method-assign]
        coord._logged_high_listeners = True
        connected = False
        telemetry = MagicMock()

        async def _gen() -> AsyncGenerator[Any, None]:
            if connected:
                yield telemetry
                await asyncio.Event().wait()

        coord.client.watch_telemetry = MagicMock(side_effect=lambda: _gen())

        with (
            patch(
                "custom_components.community_yarbo.coordinator."
                "TELEMETRY_STREAM_RESTART_DELAY_SECONDS",
                0.01,
            ),
            patch("custom_components.community_yarbo.coordinator.async_call_later"),
        ):
            task = asyncio.create_task(coord._telemetry_loop())
            try:
                await asyncio.sleep(0.05)
                coord.async_set_updated_data.assert_not_called()
                connected = True
                await asyncio.sleep(0.1)
                coord.async_set_updated_data.assert_called_once_with(telemetry)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


class TestHeartbeatWatchdogEventLoopClosed:
    """GlitchTip #34: _heartbeat_watchdog stops gracefully when event loop closes."""

    async def test_heartbeat_watchdog_exits_on_event_loop_closed(self) -> None:
        """_heartbeat_watchdog must return (not raise) on RuntimeError: Event loop is closed."""
        coord = _make_coordinator_for_tasks()

        async def _sleep_raises_loop_closed(_seconds: float) -> None:
            raise RuntimeError("Event loop is closed")

        with patch("asyncio.sleep", side_effect=_sleep_raises_loop_closed):
            # Should return without raising
            await asyncio.wait_for(coord._heartbeat_watchdog(), timeout=2.0)

    async def test_heartbeat_watchdog_reraises_other_runtime_errors(self) -> None:
        """_heartbeat_watchdog must re-raise other RuntimeErrors."""
        coord = _make_coordinator_for_tasks()

        async def _sleep_raises_other(_seconds: float) -> None:
            raise RuntimeError("Something unrelated")

        with patch("asyncio.sleep", side_effect=_sleep_raises_other):
            try:
                await asyncio.wait_for(coord._heartbeat_watchdog(), timeout=2.0)
                raise AssertionError("Should have raised RuntimeError")
            except RuntimeError as err:
                assert "Something unrelated" in str(err)


class TestDiagnosticPollingLoopEventLoopClosed:
    """GlitchTip #34: _diagnostic_polling_loop stops gracefully when event loop closes."""

    async def test_diagnostic_loop_exits_on_event_loop_closed(self) -> None:
        """_diagnostic_polling_loop returns cleanly when RuntimeError is loop-closed."""
        coord = _make_coordinator_for_tasks()

        async def _sleep_raises_loop_closed(_seconds: float) -> None:
            raise RuntimeError("Event loop is closed")

        with patch("asyncio.sleep", side_effect=_sleep_raises_loop_closed):
            # Should return without raising
            await asyncio.wait_for(coord._diagnostic_polling_loop(), timeout=2.0)

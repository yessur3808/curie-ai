"""Ephemeral, latest-only HUD state on the bridge event loop."""

import asyncio
from contextlib import contextmanager
import json

from fastapi import HTTPException

from . import owner


class Presence:
    def __init__(self):
        self.current = {"seq": 0, "state": "idle", "transcript": ""}
        self.changed = asyncio.Event()
        self.expiry = None

    def publish(self, state, transcript="", *, ttl=120):
        if self.expiry:
            self.expiry.cancel()
            self.expiry = None
        self.current = {
            "seq": self.current["seq"] + 1,
            "state": state,
            "transcript": transcript[-2000:],
        }
        self.changed.set()
        self.changed = asyncio.Event()
        if state != "idle" or transcript:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                self.expiry = loop.call_later(ttl, self.publish, "idle")
        return self.current

    @contextmanager
    def activity(self, user_id, state):
        """Only the currently active operation may clear its own state."""
        if not owner() or user_id != owner():
            yield lambda *args: None
            return
        last = self.publish(state)

        def update(state, transcript=""):
            nonlocal last
            if self.current is last:
                last = self.publish(state, transcript)

        try:
            yield update
        except HTTPException as exc:
            # Expected 4xx rejections (e.g. playback active or quiet audio)
            # must not lock the orb in error state for 120 seconds.
            if exc.status_code >= 500:
                update("error")
            raise
        except Exception:
            update("error")
            raise
        finally:
            if self.current is last and last["state"] != "error":
                self.publish("idle", last["transcript"], ttl=15)

    async def stream(self):
        while True:
            event = self.changed
            yield f"event: presence\ndata: {json.dumps(self.current)}\n\n"
            while not event.is_set():
                try:
                    await asyncio.wait_for(event.wait(), timeout=25)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"


presence = Presence()

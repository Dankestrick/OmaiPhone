"""How long to wait before asking the iPhone to come back on its own.

At the edge of range the link drops and returns every few seconds. Connecting
again on each glimpse is what opens the speaker stream. Wait longer after a
try that fails and after a link that does not stay up, and go back to the
short wait only once the link has been up for a while. Pressing Connect does
not wait: it clears the hold and resets this gate.

The next delay is kept in the runtime folder so a restart of the texts
service does not start the ladder over. The calls service does not connect
on its own and does not write this file.
"""

import json
import os
import time

from .audio import write_private
from .notifications import RUNTIME_DIR

DELAYS = (3, 6, 12, 24, 48, 120)
STABLE_S = 120
GATE_FILE = os.path.join(RUNTIME_DIR, "reconnect-gate")


class Gate:
    """The flap ladder. One file, read back on every decision."""

    def __init__(self, path=GATE_FILE, now=None, stay_disconnected=None):
        self.path = path
        self._now = now or time.time
        if stay_disconnected is None:
            from .audio import stay_disconnected as held
            stay_disconnected = held
        self._stay = stay_disconnected
        self._index = 0
        self._generation = 0
        self._up_since = None
        self.load()

    def load(self):
        try:
            with open(self.path) as handle:
                data = json.loads(handle.read())
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        try:
            index = int(data.get("index", 0))
        except (TypeError, ValueError):
            index = 0
        self._index = min(max(index, 0), len(DELAYS) - 1)
        try:
            self._generation = int(data.get("generation", 0))
        except (TypeError, ValueError):
            self._generation = 0
        up = data.get("upSince")
        if up is None:
            self._up_since = None
        else:
            try:
                self._up_since = float(up)
            except (TypeError, ValueError):
                self._up_since = None

    def delay(self):
        """Seconds to wait before the next automatic try."""
        self.load()
        return DELAYS[self._index]

    @property
    def generation(self):
        """Changes when Connect resets the gate, so a waiter can wake up."""
        self.load()
        return self._generation

    def allows_auto_connect(self):
        """False after Disconnect, until the panel's Connect."""
        return not self._stay()

    def bump(self):
        """A try failed, or the link did not stay up. Cap at the last delay."""
        self.load()
        self._up_since = None
        self._advance()
        self._save()

    def mark_up(self):
        """The message link is up. Returns the timestamp, for the stable wait."""
        self.load()
        self._up_since = self._now()
        self._save()
        # The value that comes back from the file is what note_stable compares.
        self.load()
        return self._up_since

    def mark_down(self):
        """The message link dropped. A short one advances the ladder.

        Disconnect is not a flap: the user asked for the phone to stay down,
        and Connect resets the gate when they want it back.
        """
        self.load()
        since = self._up_since
        self._up_since = None
        if self._stay():
            self._save()
            return False
        if since is not None and self._now() - since < STABLE_S:
            self._advance()
            self._save()
            return True
        self._save()
        return False

    def note_stable(self, since):
        """Back to the short delay once this link has been up for STABLE_S."""
        self.load()
        if since is None or self._up_since is None or self._up_since != since:
            return False
        if self._now() - self._up_since < STABLE_S:
            return False
        self._index = 0
        self._up_since = None
        self._save()
        return True

    def stable_wait(self):
        return STABLE_S

    def reset(self):
        """Panel Connect: try at once, and start the ladder over."""
        self.load()
        self._index = 0
        self._up_since = None
        self._generation += 1
        self._save()

    def _advance(self):
        if self._index < len(DELAYS) - 1:
            self._index += 1

    def _disk_generation(self):
        """Generation currently in the file, or None when there is nothing to keep."""
        try:
            with open(self.path) as handle:
                data = json.loads(handle.read())
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        try:
            return int(data.get("generation", 0))
        except (TypeError, ValueError):
            return 0

    def _save(self):
        # Connect writes a newer generation. A bump that read the file earlier
        # must not put the old generation back, or the texts wait would miss it.
        disk = self._disk_generation()
        if disk is not None and disk > self._generation:
            return
        write_private(self.path, json.dumps({
            "index": self._index,
            "generation": self._generation,
            "upSince": self._up_since,
        }))

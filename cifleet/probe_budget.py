"""Temporarily yield background probe CPU to a short live owner admission.

A reservation expires on its monotonic deadline even if the owner is still
waiting for an Incus operation. It never kills a probe or extends authority.
"""
import contextlib
import threading
import time


class ProbeBusy(RuntimeError):
    pass


class ProbeBudget:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.condition = threading.Condition()
        self.active = 0
        self.reservation = None

    def _current(self):
        value = self.reservation
        if value is not None and self.clock() >= value.deadline:
            self.reservation = None
            self.condition.notify_all()
            return None
        return value

    @contextlib.contextmanager
    def optional(self):
        """Admit a complete background batch, or skip it without new facts."""
        with self.condition:
            admitted = self._current() is None
            if admitted:
                self.active += 1
        try:
            yield admitted
        finally:
            if admitted:
                with self.condition:
                    self.active -= 1
                    self.condition.notify_all()

    def held_by_current_thread(self):
        """True only for the thread whose reservation is still current."""
        with self.condition:
            value = self._current()
            return value is not None and value.owner == threading.get_ident()

    def reserved_by_other_thread(self):
        """True while another thread's reservation is current."""
        with self.condition:
            value = self._current()
            return value is not None and value.owner != threading.get_ident()

    @contextlib.contextmanager
    def owner_probe(self):
        """Owner-report guest probe: the reserving thread proceeds; others are optional."""
        if self.held_by_current_thread():
            yield True
            return
        with self.optional() as admitted:
            yield admitted

    @contextlib.contextmanager
    def quiesce(self, seconds=15):
        value = Reservation(self, self.clock() + seconds, threading.get_ident())
        with self.condition:
            if self._current() is not None:
                raise ProbeBusy('owner admission already reserves probe CPU')
            self.reservation = value
        try:
            with self.condition:
                while self.active:
                    value.check()
                    self.condition.wait(timeout=max(0, value.deadline - self.clock()))
                value.check()
            yield value
        finally:
            with self.condition:
                if self.reservation is value:
                    self.reservation = None
                    self.condition.notify_all()


class Reservation:
    def __init__(self, budget, deadline, owner):
        self.budget, self.deadline, self.owner = budget, deadline, owner

    def check(self):
        with self.budget.condition:
            if threading.get_ident() != self.owner or self.budget._current() is not self:
                raise ProbeBusy('probe reservation expired before owner admission')

    def authorize_until(self, deadline):
        """Adopt the recorded claim deadline only while preparation is valid."""
        with self.budget.condition:
            self.check()
            now = self.budget.clock()
            if not now < deadline <= now + 5:
                raise ProbeBusy('invalid live claim deadline for probe reservation')
            self.deadline = deadline

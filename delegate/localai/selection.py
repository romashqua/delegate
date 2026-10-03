"""Role assignment: who may write the code, who reviews it, who scouts and who answers `ask`.

Big tasks go to one pool {nvidia, lenovo} (nvidia only in a cloud-on repo); the slot scheduler
(slots.py) gives the task to whichever member is idle, nvidia first when both are. The two review
each other (GLM <-> Qwen); small tasks written by mac are reviewed by lenovo, and mac reviews
only as the fallback (its own code too, in a separate slot, when nobody else is alive). Scouts and `ask`
stay local (mac, then lenovo) so nvidia's 40 RPM go to real work only.
"""
from __future__ import annotations

from typing import Mapping

from .backends import Probe
from .errors import DelegateError

WORKER_ORDER = {"big": ("nvidia", "lenovo"), "small": ("mac", "lenovo")}
BIG_FALLBACK = ("mac",)  # only when no member of the big pool is alive
REVIEWER_ORDER = {"nvidia": ("lenovo", "mac"), "lenovo": ("nvidia", "mac"), "mac": ("lenovo", "mac")}
LOCAL_ORDER = ("mac", "lenovo")  # scouts and `ask --backend auto`
CLOUD_REFUSED = "облако не разрешено в этом репозитории: {name} недоступен, пока пользователь не выполнит delegate cloud on"

Choice = tuple[Probe | None, tuple[str, ...]]
Candidates = tuple[tuple[Probe, ...], tuple[str, ...]]


def _usable(probes: Mapping[str, Probe], names: tuple[str, ...], cloud_on: bool) -> list[Probe]:
    found = (probes.get(name) for name in names)
    return [p for p in found if p is not None and p.healthy and (cloud_on or not p.cloud)]


def _check_explicit(probes: Mapping[str, Probe], name: str, cloud_on: bool) -> Probe | None:
    probe = probes.get(name)
    if probe is not None and probe.cloud and not cloud_on:
        raise DelegateError(CLOUD_REFUSED.format(name=name))
    return probe


def _auto_workers(probes: Mapping[str, Probe], size: str, cloud_on: bool) -> Candidates:
    usable = _usable(probes, WORKER_ORDER[size], cloud_on)
    if usable:
        return tuple(usable), ()
    if size == "big":
        fallback = _usable(probes, BIG_FALLBACK, cloud_on)
        if fallback:
            return tuple(fallback), ("пул больших задач (nvidia, lenovo) недоступен — пишет mac",)
    return (), (f"нет живых исполнителей для --size {size}",)


def worker_candidates(probes: Mapping[str, Probe], requested: str, size: str, cloud_on: bool) -> Candidates:
    """Candidates in preference order; the scheduler takes the first one with a free slot."""
    if requested == "auto":
        return _auto_workers(probes, size, cloud_on)
    wanted = _check_explicit(probes, requested, cloud_on)
    if wanted is not None and wanted.healthy:
        return (wanted,), ()
    fallback, notes = _auto_workers(probes, size, cloud_on)
    others = tuple(p for p in fallback if p.name != requested)
    if not others:
        return (), (f"{requested} недоступен, замены нет",)
    return others, (f"{requested} недоступен — вместо него {', '.join(p.name for p in others)}", *notes)


def choose_reviewer(probes: Mapping[str, Probe], requested: str, worker: Probe, cloud_on: bool) -> Choice:
    if requested == "none":
        return None, ()
    if requested != "auto":
        wanted = _check_explicit(probes, requested, cloud_on)
        if wanted is not None and wanted.healthy:
            return wanted, ()
        return None, (f"ревьюер {requested} недоступен — ревью не будет",)
    usable = _usable(probes, REVIEWER_ORDER[worker.name], cloud_on)
    if not usable:
        return None, (f"нет ревьюера для {worker.name} — ревью не будет",)
    if usable[0].name == worker.name:
        return usable[0], (f"ревью делает та же модель ({worker.name}) в отдельном слоте",)
    return usable[0], ()


def local_candidates(probes: Mapping[str, Probe]) -> tuple[Probe, ...]:
    """Scouts never use nvidia: its RPM is reserved for workers."""
    return tuple(_usable(probes, LOCAL_ORDER, cloud_on=False))


def ask_candidates(probes: Mapping[str, Probe], requested: str, cloud_on: bool) -> Candidates:
    if requested != "auto":
        wanted = _check_explicit(probes, requested, cloud_on)
        if wanted is not None and wanted.healthy:
            return (wanted,), ()
        return (), (f"{requested} недоступен",)
    usable = local_candidates(probes)
    return usable, (() if usable else ("нет живых локальных узлов (mac, lenovo) для ask",))

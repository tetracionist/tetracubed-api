"""Pauses worlds nobody is playing on, so a forgotten server doesn't run up a bill.

Once a minute, asks each running server how many players are on, the same way the
Minecraft server list does. Works without the mod.
"""
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from loguru import logger
from mcstatus import JavaServer

import mod_link
import operations
import provision
from worlds import World

CHECK_SECONDS = 60
REFRESH = 10 * 60       # how often to ask Pulumi what's running; it's slow
REPAIR_AFTER = 5 * 60   # unreachable: a crashed server comes back on a new address
GIVE_UP_AFTER = 30 * 60  # still unreachable: pause it, since nobody can join anyway
RETRY = 60 * 60         # after a failed pause or stop


@dataclass
class Watch:
    operation: operations.Operation | None = None  # the last one we've seen
    status: tuple[str, str | datetime | None] = ("stopped", None)
    refreshed: float | None = None
    empty_since: float | None = None
    unreachable_since: float | None = None
    repaired: bool = False
    wait_until: float = 0


_watches: dict[str, Watch] = {}


def run(worlds: dict[str, World]) -> None:
    while True:
        for world in worlds.values():
            if not world.external:
                try:
                    check(world, time.monotonic())
                except Exception as e:
                    # Never let one world's problem stop the others being watched.
                    logger.warning(f"Couldn't check {world.name}: {str(e)[-300:]}")
        time.sleep(CHECK_SECONDS)


def world_status(world: World) -> tuple[str, str | datetime | None]:
    """("running", address), ("paused", since) or ("stopped", None)."""
    stack = provision.existing_stack(world.stack_name)
    state = provision.world_state(stack)
    if state == "running":
        return state, provision.outputs(stack).get("public_ip")
    if state == "paused":
        # Pulumi remembers when its last operation ended, so this survives a restart.
        info = stack.info()
        return state, info.end_time.replace(tzinfo=timezone.utc) if info and info.end_time else None
    return state, None


def players_online(address: str) -> int:
    return JavaServer(address, 25565, timeout=5).status().players.online


def check(world: World, now: float) -> None:
    watch = _watches.setdefault(world.name, Watch())
    operation = operations.latest(world.name)
    if operation is not watch.operation:  # someone started, paused or stopped it
        watch = _watches[world.name] = Watch(operation=operation)
    if operation and not operation.done.is_set():
        watch.refreshed = None
        return

    if watch.refreshed is None or now - watch.refreshed >= REFRESH:
        watch.refreshed = now  # first, so that a failure isn't retried every minute
        watch.status = ("unknown", None)
        watch.status = world_status(world)
    state, detail = watch.status
    if now < watch.wait_until:
        return

    if state == "running" and world.pause_minutes:
        check_running(world, watch, detail, now)
    elif state == "paused" and world.keep_paused_days and detail:
        if datetime.now(timezone.utc) - detail >= timedelta(days=world.keep_paused_days):
            act(world, watch, "stop", now, f"has been paused for {world.keep_paused_days} days. Its world is safe in S3")


def check_running(world: World, watch: Watch, address: str, now: float) -> None:
    try:
        players = players_online(address)
    except Exception:
        watch.empty_since = None
        watch.unreachable_since = watch.unreachable_since or now
        down = now - watch.unreachable_since
        if down >= GIVE_UP_AFTER:
            act(world, watch, "pause", now, "hasn't responded for 30 minutes")
        elif down >= REPAIR_AFTER and not watch.repaired:
            watch.repaired = True
            act(world, watch, "start", now)  # on a running world, only repairs its address
        return

    watch.unreachable_since, watch.repaired = None, False
    if players:
        watch.empty_since = None
        return
    watch.empty_since = watch.empty_since or now
    if now - watch.empty_since >= world.pause_minutes * 60:
        act(world, watch, "pause", now, f"has been empty for {world.pause_minutes} minutes")


def act(world: World, watch: Watch, action: str, now: float, reason: str = "") -> None:
    try:
        watch.operation = operations.submit(world, action)
    except operations.Busy:
        return
    watch.refreshed = None
    logger.info(f"{world.name}: automatic {action} {reason}")
    if reason:
        watch.wait_until = now + RETRY  # only matters if it fails
        mod_link.notify(f"**{world.name}** {reason}, so it's being {'paused' if action == 'pause' else 'stopped'}.")

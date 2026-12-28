import threading
import asyncio
import sys
import time
from pathlib import Path
from enum import Enum
from collections import deque

from logging_setup import setup_logging

logger = setup_logging()

ARCHIPELAGO_ROOT = Path(__file__).resolve().parent / "archipelago-source"
sys.path.insert(0, str(ARCHIPELAGO_ROOT))

from CommonClient import CommonContext
from functionDictionary import VerifyFunctionArguments
from dll_bridge import DLLBridge
from locations import IsLocationRandomized, LoadLocationDefinitions
from items import (
    ITEMS_JSON_PATH,
    ConvertAPItemID,
    FindItemDefinitionByNativeID,
    FindSpecialItemByAPID,
)

TITLE = "RE1 Archipelago Client"
VERSION = "0.1.0"

# Local TCP bridge exposed by the RE1R DLL.
DLL_HOST = "127.0.0.1"
DLL_PORT = 52451
DLL_RECONNECT_DELAY_SECONDS = 1.0

class State(Enum):
    DISCONNECTED = 1
    CONNECTING = 2
    CONNECTED = 3

class RE1RContext(CommonContext):
    tags = CommonContext.tags | {"DeathLink"}
    game = None
    items_handling = 0b111
    want_slot_data = True

    def __init__(self):
        super().__init__()
        self.game = "Resident Evil 1 Remake"
        self.last_logged_item_count = 0
        self.logged_session = None
        self.slot_data = {}

    def on_package(self, cmd, args):
        if cmd == "Connected":
            session = (self.server_seed_name, self.team, self.slot)

            if session != self.logged_session:
                self.last_logged_item_count = 0
                self.logged_session = session

            self.slot_data = args.get("slot_data", {})

            logger.debug("Slot character: %s", self.slot_data.get("character", "Unknown"))
            logger.debug("Slot difficulty: %s", self.slot_data.get("difficulty", "Unknown"))

            # If the DLL is already connected, provide its pickup classification table.
            SendLocationDataToDLL()

            # Flags may arrive before the AP connection completes.
            asyncio.create_task(self.SyncObservedLocationChecks())

        elif cmd == "ReceivedItems":
            new_items = self.items_received[self.last_logged_item_count:]

            for item in new_items:
                sender = self.player_names.get(item.player, f"Player {item.player}")
                ProcessReceivedItem(
                    item.item,
                    source=f"Archipelago ({sender})",
                    source_location_id=getattr(item, "location", None),
                    sender_player=getattr(item, "player", None),
                )

            self.last_logged_item_count = len(self.items_received)

    async def SyncObservedLocationChecks(self):
        """Translate observed Group 3 flags into this slot's AP location IDs."""
        if self.server is None or self.slot is None:
            return

        character = str(self.slot_data.get("character", "")).strip().lower()
        character_offsets = {"chris": 0, "jill": 1000}
        if character not in character_offsets:
            logger.error(
                "Cannot submit location checks: slot_data contains an "
                "unknown character %r.",
                character,
            )
            return

        try:
            location_name_lookup = self.location_names[self.game]
        except (KeyError, TypeError):
            logger.error(
                "Cannot submit location checks: the Archipelago location "
                "data package is not available."
            )
            return

        with observed_location_flags_lock:
            flags_to_sync = set(observed_location_flags)

        offset = character_offsets[character]
        location_ids = set()
        unmapped_flags = []

        for flag in flags_to_sync:
            location_id = offset + flag

            # Membership filters unused bits in the Group 3 flag bank.
            # Victory (512/1512) is not a physical Group 3 flag.
            if location_id in location_name_lookup:
                location_ids.add(location_id)
            else:
                unmapped_flags.append(flag)

        if unmapped_flags:
            logger.debug(
                "Ignoring %s Group 3 flag(s) that do not correspond to AP locations.",
                len(unmapped_flags),
            )

        if not location_ids:
            return

        # CommonClient retains locations_checked across AP reconnects.
        self.locations_checked |= location_ids
        newly_checked = await self.check_locations(location_ids)

        for location_id in sorted(newly_checked):
            try:
                location_name = self.location_names.lookup_in_game(
                    location_id,
                    self.game,
                )
            except Exception:
                location_name = str(location_id)



    async def server_auth(self, password_requested=False):
        if password_requested and not self.password:
            await super().server_auth(password_requested)

        await self.get_username()
        await self.send_connect(game=self.game)

    def on_deathlink(self, data):
        super().on_deathlink(data)
        ForwardIncomingDeathLink(data)

    def make_gui(self):
        """Use Archipelago's standard Kivy manager with the RE1R window title."""
        from kvui import GameManager

        class RE1RGameManager(GameManager):
            base_title = TITLE

            def on_stop(self):
                # Closing the Kivy window should also release ArchipelagoMain.
                self.ctx.exit_event.set()
                return super().on_stop()

        return RE1RGameManager


ap_context = None
ap_loop = None

# Group 3 flags reported by the DLL. Keep them if AP is not connected yet.
observed_location_flags = set()
observed_location_flags_lock = threading.Lock()

# DLL -> Python event contract:
# eventType="locationFlagsChanged", args={"flags": [game_flag, ...]}


async def ArchipelagoMain():
    """Run the AP context and GUI; the user controls connection from the GUI."""
    global ap_context, ap_loop

    ap_loop = asyncio.get_running_loop()

    context = RE1RContext()
    # Leave username and password unset. The standard GUI prompts for the slot
    # name during connection and requests a room password when the server needs it.
    ap_context = context

    # The GUI provides Archipelago's connection controls and command input.
    # Networking and Kivy share this event loop; no startup connection is made.
    context.run_gui()

    try:
        await context.exit_event.wait()
    finally:
        await context.shutdown()

state = State.DISCONNECTED
dll_bridge = None


def SetDLLBridgeState(connection_state):
    """Translate transport lifecycle notifications into the client State enum."""
    global state
    if connection_state == "connecting":
        state = State.CONNECTING
    elif connection_state == "disconnected":
        state = State.DISCONNECTED

# In-memory delivery queue for items received from Archipelago or test commands.
pending_item_queue = deque()
queue_lock = threading.Lock()
# Nanosecond timestamp gives delivery IDs a low collision risk across client restarts.
next_delivery_id = time.time_ns()
in_flight_delivery = None
last_delivery_send = 0.0
queue_retry_after = 0.0




def main():
    global dll_bridge

    # Keep the existing DLL bridge and item worker off the GUI/AP event loop.
    threading.Thread(target=ItemDeliveryWorker, daemon=True).start()

    dll_bridge = DLLBridge(
        DLL_HOST,
        DLL_PORT,
        on_message=ProcessCommand,
        on_state_changed=SetDLLBridgeState,
        retry_delay=DLL_RECONNECT_DELAY_SECONDS,
        logger=logger,
    )
    dll_thread = threading.Thread(target=dll_bridge.run_forever, daemon=True)
    dll_thread.start()

    try:
        asyncio.run(ArchipelagoMain())
    except KeyboardInterrupt:
        logger.debug("Stopping RE1R client.")
    except Exception as error:
        logger.exception("Unexpected Archipelago client error: %s", error)
    finally:
        dll_bridge.stop()
        logger.debug("DLL bridge stopped.")



def IsOwnVanillaLocationItem(source_location_id, sender_player):
    """Return True when an AP item originated from this slot's vanilla location.

    Those pickups already award their vanilla item through the game's normal
    interaction, so their corresponding AP ReceivedItem must not be duplicated
    into the Item Box.
    """
    context = ap_context
    if context is None or context.slot is None:
        return False

    # NetworkItem.player identifies the slot that owns/sent the source location.
    # Do not apply this slot's location table to items originating elsewhere.
    if sender_player != context.slot:
        return False

    character = str(context.slot_data.get("character", "")).strip().lower()
    difficulty = str(context.slot_data.get("difficulty", "")).strip().lower()
    character_offsets = {"chris": 0, "jill": 1000}
    offset = character_offsets.get(character)
    if offset is None:
        return False

    try:
        location_id = int(source_location_id)
    except (TypeError, ValueError):
        return False

    game_flag = location_id - offset
    if not 0 <= game_flag < 512:
        return False

    randomized = IsLocationRandomized(game_flag, character, difficulty)
    return randomized is False


def ProcessReceivedItem(
    ap_item_id: int,
    source: str = "Archipelago",
    source_location_id=None,
    sender_player=None,
):
    """
    Shared item-processing path for real ReceivedItems packets and
    incoming Archipelago ReceivedItems packets.
    """
    if IsOwnVanillaLocationItem(source_location_id, sender_player):
        logger.debug(
            "[%s] Suppressed item from this slot's vanilla location %s.",
            source,
            source_location_id,
        )
        return

    try:
        ap_item_id = int(ap_item_id)
    except (TypeError, ValueError):
        logger.warning("Ignoring invalid received item ID: %r", ap_item_id)
        return

    native_item_id = ConvertAPItemID(ap_item_id)
    item_data = FindItemDefinitionByNativeID(native_item_id)

    if item_data is None:
        special_item = FindSpecialItemByAPID(ap_item_id)
        if special_item is not None:
            logger.debug(
                "[%s] Special item %r (AP ID: %s) has no native RE1 item ID.",
                source,
                special_item.get("name", "Unknown"),
                ap_item_id,
            )
            return

        logger.warning(
            "[%s] Unknown item ID %s (converted native ID: %s); not queued.",
            source,
            ap_item_id,
            native_item_id,
        )
        return

    try:
        quantity = int(item_data["count"])
    except (KeyError, TypeError, ValueError):
        logger.error(
            "[%s] Item %r has no valid count in %s; not queued.",
            source,
            item_data.get("name", "Unknown"),
            ITEMS_JSON_PATH.name,
        )
        return

    if native_item_id <= 0 or quantity <= 0:
        logger.error(
            "[%s] Invalid native item data for %r: item_id=%s, count=%s; not queued.",
            source,
            item_data.get("name", "Unknown"),
            native_item_id,
            quantity,
        )
        return

    logger.debug(
        "[%s] Processed item %r (AP ID: %s -> native ID: %s, quantity: %s).",
        source,
        item_data.get("name", "Unknown"),
        ap_item_id,
        native_item_id,
        quantity,
    )
    EnqueueItem(native_item_id, quantity)


def EnqueueItem(item_id: int, value: int):
    global next_delivery_id
    with queue_lock:
        delivery = {
            "delivery_id": next_delivery_id,
            "item_id": item_id,
            "value": value
        }
        next_delivery_id += 1
        pending_item_queue.append(delivery)
        position = len(pending_item_queue)
    logger.debug(
        "Queued delivery %s: item_id=%s (0x%X), value=%s; queue position %s.",
        delivery["delivery_id"],
        item_id,
        item_id,
        value,
        position,
    )


def ItemDeliveryWorker():
    """Send one queued item at a time and retry the same ID until acknowledged."""
    global in_flight_delivery, last_delivery_send

    while True:
        time.sleep(0.2)

        if state != State.CONNECTED or dll_bridge is None or not dll_bridge.connected:
            continue

        now = time.monotonic()
        message = None

        with queue_lock:
            if not pending_item_queue or now < queue_retry_after:
                continue

            if in_flight_delivery is None:
                in_flight_delivery = dict(pending_item_queue[0])

            # Resend the same delivery ID if an acknowledgement was lost.
            # The DLL deduplicates completed IDs during its lifetime.
            if now - last_delivery_send >= 2.0:
                message = {
                    "messageType": "event",
                    "eventType": "deliverItem",
                    "args": {
                        "deliveryId": in_flight_delivery["delivery_id"],
                        "itemId": in_flight_delivery["item_id"],
                        "value": in_flight_delivery["value"]
                    }
                }
                last_delivery_send = now

        if message is not None:
            SendMessage(message)


def HandleItemDeliveryResult(args):
    global in_flight_delivery, last_delivery_send, queue_retry_after

    try:
        delivery_id = int(args["deliveryId"])
        status_text = str(args["status"])
        slot_index = int(args.get("slotIndex", -1))
        duplicate = bool(args.get("duplicate", False))
    except (KeyError, TypeError, ValueError):
        logger.warning("Received malformed item delivery acknowledgement.")
        return

    with queue_lock:
        if not pending_item_queue:
            logger.debug("Ignoring delivery result for #%s: queue is empty.", delivery_id)
            return

        front = pending_item_queue[0]
        if front["delivery_id"] != delivery_id:
            logger.warning(
                "Ignoring out-of-order delivery result #%s; current queue head is #%s.",
                delivery_id,
                front["delivery_id"],
            )
            return

        if status_text == "delivered":
            pending_item_queue.popleft()
            in_flight_delivery = None
            last_delivery_send = 0.0
            queue_retry_after = 0.0
            delivered = True
        else:
            # Keep the item at the head of the queue and retry later.
            in_flight_delivery = None
            last_delivery_send = 0.0
            queue_retry_after = time.monotonic() + 1.5
            delivered = False

    if delivered:
        suffix = " (duplicate acknowledgement; not inserted twice)" if duplicate else ""
        if slot_index < 0:
            destination = "the player's subweapon counter"
        else:
            destination = f"Item Box slot {slot_index}"
        logger.debug(
            "Delivery #%s confirmed in %s%s; %s item(s) remain.",
            delivery_id,
            destination,
            suffix,
            QueueLength(),
        )
    else:
        logger.debug(
            "Delivery #%s not completed: %s. The item remains queued and will be retried.",
            delivery_id,
            status_text,
        )


def QueueLength():
    with queue_lock:
        return len(pending_item_queue)


def SendLocationDataToDLL():
    """Send the active slot's randomized/vanilla pickup table to the DLL."""
    if state != State.CONNECTED or dll_bridge is None or not dll_bridge.connected:
        return

    context = ap_context
    if context is None or context.slot is None:
        return

    character = str(context.slot_data.get("character", "")).strip().lower()
    difficulty = str(context.slot_data.get("difficulty", "")).strip().lower()
    locations = LoadLocationDefinitions(character, difficulty)
    if locations is None:
        logger.error("Cannot send pickup classification: location definitions could not be loaded.")
        return

    entries = []
    for game_flag in sorted(locations):
        randomized = IsLocationRandomized(game_flag, character, difficulty)
        if randomized is None:
            logger.error("Cannot send pickup classification: game flag %s is unclassified.", game_flag)
            return
        entries.append({"gameFlag": game_flag, "randomized": randomized})

    if not entries:
        logger.error("Cannot send pickup classification: location table is empty.")
        return

    SendMessage({
        "messageType": "event",
        "eventType": "setLocationData",
        "args": {"locations": entries}
    })
    logger.debug("Sent %s pickup classifications to the DLL (%s, %s).", len(entries), character, difficulty or "normal")


def HandleLocationDataReady(args):
    if not VerifyFunctionArguments("locationDataReady", args):
        logger.warning("Ignoring malformed locationDataReady acknowledgement.")
        return

    count = args["count"]
    if type(count) is not int or not 1 <= count <= 512:
        logger.warning("Ignoring invalid locationDataReady acknowledgement count.")
        return

    logger.debug("DLL confirmed receipt of %s pickup classifications.", count)


def HandleLocationPickedUp(args):
    """Handle a physical pickup event reported by the DLL's Hook B."""
    if not VerifyFunctionArguments("locationPickedUp", args):
        logger.warning("Ignoring malformed locationPickedUp event.")
        return

    game_flag = args["gameFlag"]
    if type(game_flag) is not int or not 0 <= game_flag < 512:
        logger.warning(
            "Ignoring locationPickedUp event: gameFlag must be an integer "
            "in the range 0..511."
        )
        return

    logger.debug("Pickup detected by Hook B: Group 3 game flag %s.", game_flag)
    # Reuse the existing flag-to-AP-ID mapping and reconnect-safe pending set.
    HandleLocationFlags({"flags": [game_flag]})


def HandleLocationFlags(args):
    """Record Group 3 flags and submit them when the AP slot is connected."""
    if not VerifyFunctionArguments("locationFlagsChanged", args):
        logger.warning("Ignoring malformed locationFlagsChanged event.")
        return

    raw_flags = args["flags"]
    if any(type(flag) is not int or not 0 <= flag < 512 for flag in raw_flags):
        logger.warning(
            "Ignoring locationFlagsChanged event: flags must be integer "
            "values in the range 0..511."
        )
        return

    if not raw_flags:
        return

    with observed_location_flags_lock:
        before = len(observed_location_flags)
        observed_location_flags.update(raw_flags)
        added_count = len(observed_location_flags) - before

    if added_count:
        logger.debug("Received %s new Group 3 location flag(s) from the DLL.", added_count)

    context = ap_context
    loop = ap_loop
    if context is None or loop is None:
        return

    if context.server is None or context.slot is None:
        return

    try:
        asyncio.run_coroutine_threadsafe(
            context.SyncObservedLocationChecks(),
            loop,
        )
    except RuntimeError as error:
        logger.error("Could not schedule location checks: %s", error)


def ProcessCommand(command):
    global state
    match state:
        #Valid Connecting Commands
        case State.CONNECTING:
            match command["messageType"]:
                # REQUESTS
                case "request":
                    if command["requestType"] is None:
                        logger.warning("Invalid JSON received from DLL.")
                        return
                    match command["requestType"]:
                        case "requestHandshake":
                            SendHandshake(command["requestId"])
                        case _:
                            logger.warning("Invalid DLL requestType %r.", command["requestType"])
                # EVENTS
                case "event":
                    if command["eventType"] is None:
                        logger.warning("Invalid JSON received from DLL.")
                        return
                    match command["eventType"]:
                        case "error":
                            if not VerifyFunctionArguments("error", command["args"]):
                                logger.warning("Invalid JSON received from DLL.")
                                return
                            logger.error("DLL reported error %s.", command["args"]["errorId"])
                        case "handshakeConfirmed":
                            if not VerifyFunctionArguments("handshakeConfirmed", command["args"]):
                                logger.warning("Invalid JSON received from DLL.")
                                return
                            state = State.CONNECTED
                            logger.info("Successfully connected to DLL server.")
                            SendLocationDataToDLL()
                        case _:
                            logger.warning("Invalid DLL eventType %r.", command["eventType"])
                case _:
                    logger.warning("Invalid DLL messageType %r.", command["messageType"])
                    return
        #Valid Connected Commands
        case State.CONNECTED:
            match command["messageType"]:
                # REQUESTS
                case "request":
                    if command["requestType"] is None:
                        logger.warning("Invalid JSON received from DLL.")
                        return
                    match command["requestType"]:
                        case _:
                            logger.warning("Invalid DLL requestType %r.", command["requestType"])
                # EVENTS
                case "event":
                    if command["eventType"] is None:
                        logger.warning("Invalid JSON received from DLL.")
                        return
                    match command["eventType"]:
                        case "print":
                            if not VerifyFunctionArguments("print", command["args"]):
                                logger.warning("Invalid JSON received from DLL.")
                                return
                            logger.info("%s", command["args"]["messageToCopy"])
                        case "localDeath":
                            HandleLocalDeath()
                        case "itemDeliveryResult":
                            HandleItemDeliveryResult(command["args"])
                        case "locationFlagsChanged":
                            HandleLocationFlags(command["args"])
                        case "locationPickedUp":
                            HandleLocationPickedUp(command["args"])
                        case "locationDataReady":
                            HandleLocationDataReady(command["args"])
                        case _:
                            logger.warning("Invalid DLL eventType %r.", command["eventType"])
                case _:
                    logger.warning("Invalid DLL messageType %r.", command["messageType"])
                    return

def InitiateDisconnection():
    global state
    state = State.DISCONNECTED
    if dll_bridge is not None:
        dll_bridge.disconnect()


def SendMessage(pythonDict):
    if dll_bridge is None:
        logger.warning("Cannot send message: DLL bridge has not started.")
        return
    try:
        dll_bridge.send(pythonDict)
    except OSError as error:
        logger.error("Could not send message to DLL: %s", error)
        InitiateDisconnection()


# Archipelago -> DLL. The DLL must recognize "deathLinkReceived".
def ForwardIncomingDeathLink(data):
    source = str(data.get("source", "Unknown"))
    cause = str(data.get("cause", ""))

    if state != State.CONNECTED or dll_bridge is None or not dll_bridge.connected:
        logger.warning("Incoming DeathLink received, but the DLL is not connected; cannot forward it.")
        return

    SendMessage({
        "messageType": "event",
        "eventType": "deathLinkReceived",
        "args": {"source": source, "cause": cause}
    })
    logger.info("Forwarded incoming DeathLink from %s to the DLL.", source)


# Commands
def SendHandshake(requestId: int):
    requestedHandshakeJson = {
        "messageType": "response",
        "responseId": requestId,
        "args": {
            "title": TITLE,
            "version": VERSION
        }
    }
    SendMessage(requestedHandshakeJson)

def HandleLocalDeath():
    logger.info("Local death detected.")

    if ap_context is None or ap_loop is None:
        logger.warning("DeathLink not sent: Archipelago is not initialized.")
        return

    try:
        future = asyncio.run_coroutine_threadsafe(SendLocalDeath(), ap_loop)
        def report_send_error(completed):
            try:
                error = completed.exception()
            except asyncio.CancelledError:
                return
            if error is not None:
                logger.error("DeathLink send error: %s", error)
        future.add_done_callback(report_send_error)
    except RuntimeError as error:
        logger.error("DeathLink not sent: Archipelago event loop is unavailable: %s", error)


async def SendLocalDeath():
    if (
        ap_context is None
        or ap_context.server is None
        or ap_context.slot is None
    ):
        logger.warning("DeathLink not sent: Archipelago is not connected to a slot.")
        return

    await ap_context.send_death("Died in Resident Evil 1.")
    logger.info("DeathLink sent.")



def PrintError(errorId: int):
    match errorId:
        case 1001:
            logger.error("DLL error 1001: Outdated client version.")
            if dll_bridge is not None:
                dll_bridge.stop()
        case 1002:
            logger.error("DLL error 1002: Outdated DLL version.")
            if dll_bridge is not None:
                dll_bridge.stop()
        case 1003:
            logger.error("DLL error 1003: Malformed message.")
        case 1004:
            logger.error("DLL error 1004: Illegal message type.")
        case 1005:
            logger.error("DLL error 1005: Illegal event type.")
        case 1006:
            logger.error("DLL error 1006: Illegal request type.")
        case 1007:
            logger.error("DLL error 1007: DLL not accepting messages.")
    

if __name__ == "__main__":
    main()
import socket
import json
import threading
import asyncio
import sys
import time
from pathlib import Path
from enum import Enum
from collections import deque

ARCHIPELAGO_ROOT = Path(__file__).resolve().parent / "archipelago-source"
sys.path.insert(0, str(ARCHIPELAGO_ROOT))

from CommonClient import CommonContext
from functionDictionary import VerifyFunctionArguments

TITLE = "RE1 Archipelago Client"
VERSION = "0.1.0"

# Local TCP bridge exposed by the RE1R DLL.
DLL_HOST = "127.0.0.1"
DLL_PORT = 52451
DLL_RECONNECT_DELAY_SECONDS = 1.0

# APWorld data is copied into the client repository under data/.
DATA_DIR = Path(__file__).resolve().parent / "data"
ITEMS_JSON_PATH = DATA_DIR / "items.json"
LOCATION_DATA_DIR = DATA_DIR
_item_definitions = None
_location_definitions = {}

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

            print(f"Character: {self.slot_data.get('character', 'Unknown')}")
            print(f"Difficulty: {self.slot_data.get('difficulty', 'Unknown')}")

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
            print(
                "Cannot submit location checks: slot_data contains an "
                f"unknown character {character!r}."
            )
            return

        try:
            location_name_lookup = self.location_names[self.game]
        except (KeyError, TypeError):
            print(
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
            print(
                f"Ignoring {len(unmapped_flags)} Group 3 flag(s) that do not "
                "correspond to locations in this AP world."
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

            print(f"Location checked: {location_name} (ID: {location_id})")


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
    print("Archipelago is ready. Connect using the server bar in the GUI.")

    try:
        await context.exit_event.wait()
    finally:
        await context.shutdown()

state = State.DISCONNECTED
dll_bridge = None

# In-memory delivery queue for items received from Archipelago or test commands.
pending_item_queue = deque()
queue_lock = threading.Lock()
# Nanosecond timestamp gives delivery IDs a low collision risk across client restarts.
next_delivery_id = time.time_ns()
in_flight_delivery = None
last_delivery_send = 0.0
queue_retry_after = 0.0


class DLLBridge:
    """Owns the DLL TCP socket, receive loop, and reconnect lifecycle."""

    def __init__(self, host, port, retry_delay=1.0):
        self.host = host
        self.port = port
        self.retry_delay = retry_delay
        self._socket = None
        self._send_lock = threading.Lock()
        self._stop_event = threading.Event()

    @property
    def connected(self):
        with self._send_lock:
            return self._socket is not None

    def run_forever(self):
        """Connect, process messages, and retry after a disconnect."""
        global state

        while not self._stop_event.is_set():
            sock = None
            try:
                print(f"Connecting to DLL bridge at {self.host}:{self.port}...")
                sock = socket.create_connection((self.host, self.port), timeout=5)
                sock.settimeout(None)
                with self._send_lock:
                    self._socket = sock

                state = State.CONNECTING
                print("Connected to DLL bridge; waiting for handshake.")
                ReceiveMessages(sock)

            except OSError as error:
                if not self._stop_event.is_set():
                    print(f"DLL bridge connection ended: {error}")
            finally:
                self._close_socket(sock)
                state = State.DISCONNECTED

            if not self._stop_event.is_set():
                print(f"Retrying DLL connection in {self.retry_delay:g}s...")
                self._stop_event.wait(self.retry_delay)

    def send(self, message):
        """Send one newline-delimited JSON message on the active connection."""
        encoded = (json.dumps(message) + "\n").encode("utf-8")
        with self._send_lock:
            sock = self._socket
            if sock is None:
                raise OSError("DLL bridge is not connected")
            sock.sendall(encoded)

    def disconnect(self):
        """Close the current connection, causing its receive loop to exit."""
        with self._send_lock:
            sock = self._socket
        self._close_socket(sock)

    def stop(self):
        self._stop_event.set()
        self.disconnect()

    def _close_socket(self, sock):
        if sock is None:
            return
        with self._send_lock:
            if self._socket is sock:
                self._socket = None
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


def main():
    global dll_bridge

    print("=== RE1R Archipelago Client ===")

    # Keep the existing DLL bridge and item worker off the GUI/AP event loop.
    threading.Thread(target=ConsoleCommandLoop, daemon=True).start()
    threading.Thread(target=ItemDeliveryWorker, daemon=True).start()

    dll_bridge = DLLBridge(DLL_HOST, DLL_PORT, DLL_RECONNECT_DELAY_SECONDS)
    dll_thread = threading.Thread(target=dll_bridge.run_forever, daemon=True)
    dll_thread.start()

    try:
        asyncio.run(ArchipelagoMain())
    except KeyboardInterrupt:
        print("Stopping RE1R client...")
    except Exception as error:
        print(f"Archipelago client error: {error}")
    finally:
        dll_bridge.stop()
        print("DLL bridge stopped.")


def ReceiveMessages(sock):
    """Read newline-delimited JSON messages from one DLL connection."""
    received = b""
    while True:
        try:
            chunk = sock.recv(4096)
            if not chunk:
                print("DLL closed the connection.")
                return
            received += chunk

            while b"\n" in received:
                raw_message, received = received.split(b"\n", 1)
                if not raw_message.strip():
                    continue
                try:
                    full_message = raw_message.decode("utf-8")
                except UnicodeDecodeError as error:
                    print(f"Ignoring non-UTF-8 DLL message: {error}")
                    continue

                decoded_message = DecodeMessage(full_message)
                if decoded_message is None:
                    print("Ignoring malformed JSON received from DLL.")
                    continue
                try:
                    ProcessCommand(decoded_message)
                except (KeyError, TypeError, ValueError) as error:
                    print(f"Ignoring malformed DLL command: {error}")
        except OSError as error:
            print(f"DLL receive error: {error}")
            return


def ConsoleCommandLoop():
    """Accept manual queue test commands without blocking the DLL receive loop."""
    while True:
        try:
            command = input().strip()
        except (EOFError, OSError):
            return

        parts = command.split()
        if not parts:
            continue

        action = parts[0].lower()

        if action == "queue-add":
            if len(parts) != 3:
                print("Usage: queue-add <native_item_id> <value>")
                continue
            try:
                item_id = int(parts[1], 0)
                value = int(parts[2], 0)
            except ValueError:
                print("Item ID and value must be integers (decimal or 0x-prefixed hex).")
                continue
            if item_id <= 0 or value < 0 or item_id > 0x7FFFFFFF or value > 0x7FFFFFFF:
                print("Item ID must be positive and both values must fit in a signed 32-bit integer.")
                continue
            EnqueueItem(item_id, value)

        elif action == "queue-test":
            # Known-good native test tuple previously confirmed in-game.
            EnqueueItem(0x44, 3)

        elif action == "test-receive":
            if len(parts) != 2:
                print("Usage: test-receive <archipelago_item_id>")
                continue
            try:
                ap_item_id = int(parts[1], 0)
            except ValueError:
                print("Archipelago item ID must be an integer (decimal or 0x-prefixed hex).")
                continue
            ProcessReceivedItem(ap_item_id, source="TEST")

        elif action == "queue-status":
            PrintQueueStatus()

        elif action == "queue-retry":
            global queue_retry_after
            with queue_lock:
                queue_retry_after = 0.0
            print("Queue retry requested.")

        else:
            print(
                "Commands: queue-add <item_id> <value>, queue-test, "
                "test-receive <ap_item_id>, queue-status, queue-retry"
            )


def ConvertAPItemID(ap_item_id: int) -> int:
    return ap_item_id % 1000


def LoadItemDefinitions():
    """Load the APWorld item definitions from data/items.json."""
    global _item_definitions

    if _item_definitions is not None:
        return _item_definitions

    try:
        with ITEMS_JSON_PATH.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        print(
            f"Cannot process received items: {ITEMS_JSON_PATH.name} "
            f"was not found beside client.py."
        )
        return None
    except (OSError, json.JSONDecodeError) as error:
        print(f"Could not load item definitions from {ITEMS_JSON_PATH}: {error}")
        return None

    if not isinstance(data, list):
        print(f"Invalid item data at {ITEMS_JSON_PATH}: expected a JSON list.")
        return None

    _item_definitions = data
    print(f"Loaded {len(_item_definitions)} item definitions from {ITEMS_JSON_PATH}.")
    return _item_definitions


def LoadLocationDefinitions(character: str, difficulty: str):
    """
    Load physical location definitions from the APWorld data tree.

    Standard locations are always loaded. Hardcore-only locations are added
    for Hardcore slots, matching the APWorld's separate location file.
    The returned dictionary is indexed by the game's raw Group 3 game_flag.
    """
    character = str(character).strip().lower()
    difficulty = str(difficulty).strip().lower()
    cache_key = (character, difficulty)

    if cache_key in _location_definitions:
        return _location_definitions[cache_key]

    if character not in {"chris", "jill"}:
        print(f"Cannot load location data: unsupported character {character!r}.")
        return None

    location_files = [LOCATION_DATA_DIR / character / "locations.json"]
    if difficulty == "hardcore":
        location_files.append(
            LOCATION_DATA_DIR / character / "locations_hardcore.json"
        )

    locations_by_flag = {}

    for path in location_files:
        try:
            with path.open("r", encoding="utf-8") as file:
                data = json.load(file)
        except FileNotFoundError:
            # Hardcore location files may legitimately be absent/empty for a
            # character, but the standard file is required.
            if path.name == "locations_hardcore.json":
                continue
            print(f"Cannot load location data: file not found at {path}.")
            return None
        except (OSError, json.JSONDecodeError) as error:
            print(f"Could not load location data from {path}: {error}")
            return None

        if not isinstance(data, list):
            print(f"Invalid location data at {path}: expected a JSON list.")
            return None

        for location in data:
            if not isinstance(location, dict):
                continue

            raw_flag = location.get("game_flag")
            if raw_flag is None or str(raw_flag).lower() == "undefined":
                continue

            try:
                game_flag = int(raw_flag)
            except (TypeError, ValueError):
                print(
                    f"Skipping location with invalid game_flag {raw_flag!r} "
                    f"in {path.name}."
                )
                continue

            if not 0 <= game_flag < 512:
                print(
                    f"Skipping location with out-of-range game_flag "
                    f"{game_flag} in {path.name}."
                )
                continue

            if game_flag in locations_by_flag:
                print(
                    f"Duplicate game_flag {game_flag} in APWorld location data "
                    f"for {character}; refusing ambiguous lookup."
                )
                return None

            locations_by_flag[game_flag] = location

    _location_definitions[cache_key] = locations_by_flag
    print(
        f"Loaded {len(locations_by_flag)} {character} location definition(s) "
        f"for {difficulty or 'normal'} difficulty."
    )
    return locations_by_flag


def IsLocationRandomized(game_flag: int, character: str, difficulty: str):
    """
    Return True/False for a known location, or None if it cannot be classified.

    As in RE2R, randomized=0 is vanilla unless force_item is set. Missing
    randomized values default to randomized.
    """
    locations = LoadLocationDefinitions(character, difficulty)
    if locations is None:
        return None

    location = locations.get(int(game_flag))
    if location is None:
        return None

    return (
        location.get("randomized", 1) != 0
        or bool(location.get("force_item"))
    )


def FindItemDefinitionByNativeID(native_item_id: int):
    """Find an ordinary RE1 item by its decimal in-game ID."""
    definitions = LoadItemDefinitions()
    if definitions is None:
        return None

    for item_data in definitions:
        decimal_id = item_data.get("decimal")
        if decimal_id is None:
            continue

        try:
            if int(str(decimal_id), 10) == native_item_id:
                return item_data
        except (TypeError, ValueError):
            print(
                f"Skipping invalid decimal ID in {ITEMS_JSON_PATH.name} for "
                f"{item_data.get('name', 'unnamed item')}."
            )

    return None


def FindSpecialItemByAPID(ap_item_id: int):
    """
    Find entries without a native decimal ID, such as Victory.
    Normalize the character offset just as we do for ordinary item IDs.
    These items are recognized but must not be sent to the native Item Box.
    """
    definitions = LoadItemDefinitions()
    if definitions is None:
        return None

    normalized_ap_item_id = ConvertAPItemID(ap_item_id)

    for item_data in definitions:
        if item_data.get("decimal") is not None:
            continue

        try:
            if int(item_data.get("id")) == normalized_ap_item_id:
                return item_data
        except (TypeError, ValueError):
            continue

    return None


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
    the test-receive console command.
    """
    if IsOwnVanillaLocationItem(source_location_id, sender_player):
        print(
            f"[{source}] Item from this slot's vanilla location "
            f"{source_location_id} will not be sent to the Item Box; "
            "the game already awards the vanilla pickup."
        )
        return

    try:
        ap_item_id = int(ap_item_id)
    except (TypeError, ValueError):
        print(f"Ignoring invalid received item ID: {ap_item_id!r}")
        return

    native_item_id = ConvertAPItemID(ap_item_id)
    item_data = FindItemDefinitionByNativeID(native_item_id)

    if item_data is None:
        special_item = FindSpecialItemByAPID(ap_item_id)
        if special_item is not None:
            print(
                f"[{source}] Received special item '{special_item.get('name', 'Unknown')}' "
                f"(AP ID: {ap_item_id}); it has no native RE1 item ID and will not "
                "be sent to the Item Box."
            )
            return

        print(
            f"[{source}] Unknown item ID {ap_item_id} "
            f"(converted native ID: {native_item_id}); not queued."
        )
        return

    try:
        quantity = int(item_data["count"])
    except (KeyError, TypeError, ValueError):
        print(
            f"[{source}] Item '{item_data.get('name', 'Unknown')}' has no valid "
            f"count in {ITEMS_JSON_PATH.name}; not queued."
        )
        return

    if native_item_id <= 0 or quantity <= 0:
        print(
            f"[{source}] Invalid native item data for "
            f"'{item_data.get('name', 'Unknown')}': "
            f"item_id={native_item_id}, count={quantity}; not queued."
        )
        return

    print(
        f"[{source}] Received '{item_data.get('name', 'Unknown')}' "
        f"(AP ID: {ap_item_id} -> native ID: {native_item_id}, "
        f"quantity: {quantity})."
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
    print(
        f"Queued delivery {delivery['delivery_id']}: "
        f"item_id={item_id} (0x{item_id:X}), value={value}. "
        f"Queue position: {position}."
    )


def PrintQueueStatus():
    with queue_lock:
        queued = list(pending_item_queue)
        in_flight = dict(in_flight_delivery) if in_flight_delivery else None

    print(f"Pending queue: {len(queued)} item(s).")
    if in_flight:
        print(f"In flight: delivery {in_flight['delivery_id']}.")
    for entry in queued:
        print(
            f"  #{entry['delivery_id']}: item_id={entry['item_id']} "
            f"(0x{entry['item_id']:X}), value={entry['value']}"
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
        print("Received malformed item delivery acknowledgement.")
        return

    with queue_lock:
        if not pending_item_queue:
            print(f"Ignoring delivery result for #{delivery_id}: queue is empty.")
            return

        front = pending_item_queue[0]
        if front["delivery_id"] != delivery_id:
            print(
                f"Ignoring out-of-order delivery result #{delivery_id}; "
                f"current queue head is #{front['delivery_id']}."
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
        print(
            f"Delivery #{delivery_id} confirmed in {destination}{suffix}. "
            f"{QueueLength()} item(s) remain."
        )
    else:
        print(
            f"Delivery #{delivery_id} not completed: {status_text}. "
            "The item remains queued and will be retried."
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
        print("Cannot send pickup classification: location definitions could not be loaded.")
        return

    entries = []
    for game_flag in sorted(locations):
        randomized = IsLocationRandomized(game_flag, character, difficulty)
        if randomized is None:
            print(f"Cannot send pickup classification: game flag {game_flag} is unclassified.")
            return
        entries.append({"gameFlag": game_flag, "randomized": randomized})

    if not entries:
        print("Cannot send pickup classification: location table is empty.")
        return

    SendMessage({
        "messageType": "event",
        "eventType": "setLocationData",
        "args": {"locations": entries}
    })
    print(f"Sent {len(entries)} pickup classifications to the DLL ({character}, {difficulty or 'normal'}).")


def HandleLocationDataReady(args):
    if not VerifyFunctionArguments("locationDataReady", args):
        print("Ignoring malformed locationDataReady acknowledgement.")
        return

    count = args["count"]
    if type(count) is not int or not 1 <= count <= 512:
        print("Ignoring invalid locationDataReady acknowledgement count.")
        return

    print(f"DLL confirmed receipt of {count} pickup classifications.")


def HandleLocationPickedUp(args):
    """Handle a physical pickup event reported by the DLL's Hook B."""
    if not VerifyFunctionArguments("locationPickedUp", args):
        print("Ignoring malformed locationPickedUp event.")
        return

    game_flag = args["gameFlag"]
    if type(game_flag) is not int or not 0 <= game_flag < 512:
        print(
            "Ignoring locationPickedUp event: gameFlag must be an integer "
            "in the range 0..511."
        )
        return

    print(f"Pickup detected by Hook B: Group 3 game flag {game_flag}.")
    # Reuse the existing flag-to-AP-ID mapping and reconnect-safe pending set.
    HandleLocationFlags({"flags": [game_flag]})


def HandleLocationFlags(args):
    """Record Group 3 flags and submit them when the AP slot is connected."""
    if not VerifyFunctionArguments("locationFlagsChanged", args):
        print("Ignoring malformed locationFlagsChanged event.")
        return

    raw_flags = args["flags"]
    if any(type(flag) is not int or not 0 <= flag < 512 for flag in raw_flags):
        print(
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
        print(f"Received {added_count} new Group 3 location flag(s) from the DLL.")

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
        print(f"Could not schedule location checks: {error}")


def ProcessCommand(command):
    global state
    match state:
        #Valid Connecting Commands
        case State.CONNECTING:
            match command["messageType"]:
                # REQUESTS
                case "request":
                    if command["requestType"] is None:
                        print("Invalid Json received")
                        return
                    match command["requestType"]:
                        case "requestHandshake":
                            SendHandshake(command["requestId"])
                        case _:
                            print(f"Invalid requestType {command['requestType']}")
                # EVENTS
                case "event":
                    if command["eventType"] is None:
                        print("Invalid Json received")
                        return
                    match command["eventType"]:
                        case "error":
                            if not VerifyFunctionArguments("error", command["args"]):
                                print("Invalid Json received")
                                return
                            print(f"Error {command['args']['errorId']}")
                        case "handshakeConfirmed":
                            if not VerifyFunctionArguments("handshakeConfirmed", command["args"]):
                                print("Invalid Json received")
                                return
                            state = State.CONNECTED
                            print("Successfully connected to DLL Server")
                            SendLocationDataToDLL()
                        case _:
                            print(f"Invalid eventType {command['eventType']}")
                case _:
                    print(f"Invalid messageType {command['messageType']}")
                    return
        #Valid Connected Commands
        case State.CONNECTED:
            match command["messageType"]:
                # REQUESTS
                case "request":
                    if command["requestType"] is None:
                        print("Invalid Json received")
                        return
                    match command["requestType"]:
                        case _:
                            print(f"Invalid requestType {command['requestType']}")
                # EVENTS
                case "event":
                    if command["eventType"] is None:
                        print("Invalid Json received")
                        return
                    match command["eventType"]:
                        case "print":
                            if not VerifyFunctionArguments("print", command["args"]):
                                print("Invalid Json received")
                                return
                            print(f"{command['args']['messageToCopy']}")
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
                            print(f"Invalid eventType {command['eventType']}")
                case _:
                    print(f"Invalid messageType {command['messageType']}")
                    return

def InitiateDisconnection():
    global state
    state = State.DISCONNECTED
    if dll_bridge is not None:
        dll_bridge.disconnect()


def SendMessage(pythonDict):
    if dll_bridge is None:
        print("Cannot send message: DLL bridge has not started.")
        return
    try:
        dll_bridge.send(pythonDict)
    except OSError as error:
        print(f"Could not send message to DLL: {error}")
        InitiateDisconnection()


def DecodeMessage(message):
    try:
        decoded = json.loads(message)
        return decoded
    except (json.JSONDecodeError, TypeError):
        return None

# Archipelago -> DLL. The DLL must recognize "deathLinkReceived".
def ForwardIncomingDeathLink(data):
    source = str(data.get("source", "Unknown"))
    cause = str(data.get("cause", ""))

    if state != State.CONNECTED or dll_bridge is None or not dll_bridge.connected:
        print("Incoming DeathLink received, but the DLL is not connected; cannot forward it.")
        return

    SendMessage({
        "messageType": "event",
        "eventType": "deathLinkReceived",
        "args": {"source": source, "cause": cause}
    })
    print(f"Forwarded incoming DeathLink from {source} to the DLL.")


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
    print("Local death detected.")

    if ap_context is None or ap_loop is None:
        print("DeathLink not sent: Archipelago is not initialized.")
        return

    try:
        future = asyncio.run_coroutine_threadsafe(SendLocalDeath(), ap_loop)
        def report_send_error(completed):
            try:
                error = completed.exception()
            except asyncio.CancelledError:
                return
            if error is not None:
                print(f"DeathLink send error: {error}")
        future.add_done_callback(report_send_error)
    except RuntimeError as error:
        print(f"DeathLink not sent: Archipelago event loop is unavailable ({error}).")


async def SendLocalDeath():
    if (
        ap_context is None
        or ap_context.server is None
        or ap_context.slot is None
    ):
        print("DeathLink not sent: Archipelago is not connected to a slot.")
        return

    await ap_context.send_death("Died in Resident Evil 1.")
    print("DeathLink send requested.")



def PrintError(errorId: int):
    match errorId:
        case 1001:
            print("Error 1001: Outdated Client Version")
            if dll_bridge is not None:
                dll_bridge.stop()
        case 1002:
            print("Error 1002: Outdated DLL Version")
            if dll_bridge is not None:
                dll_bridge.stop()
        case 1003:
            print("Error 1003: Malformed Message")
        case 1004:
            print("Error 1004: Illegal Message Type")
        case 1005:
            print("Error 1005: Illegal Event Type")
        case 1006:
            print("Error 1006: Illegal Request Type")
        case 1007:
            print("Error 1007: DLL Not Accepting Messages")
    

if __name__ == "__main__":
    main()
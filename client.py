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

# Archipelago room settings. Set AP_SERVER_ADDRESS to an empty string to disable Archipelago.
AP_SERVER_ADDRESS = ""
AP_SLOT_NAME = ""
AP_PASSWORD = ""

# Keep the corrected RE1 item definitions beside client.py.
ITEMS_JSON_PATH = Path(__file__).resolve().parent / "items.json"
_item_definitions = None

class State(Enum):
    DISCONNECTED = 1
    CONNECTING = 2
    CONNECTED = 3

class RE1RContext(CommonContext):
    tags = CommonContext.tags | {"DeathLink", "TextOnly"}
    game = None
    items_handling = 0b111
    want_slot_data = False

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

        elif cmd == "ReceivedItems":
            new_items = self.items_received[self.last_logged_item_count:]

            for item in new_items:
                sender = self.player_names.get(item.player, f"Player {item.player}")
                ProcessReceivedItem(item.item, source=f"Archipelago ({sender})")

            self.last_logged_item_count = len(self.items_received)


    async def server_auth(self, password_requested=False):
        if password_requested and not self.password:
            await super().server_auth(password_requested)

        await self.get_username()
        await self.send_connect(game=self.game)

    def on_deathlink(self, data):
        super().on_deathlink(data)
        ForwardIncomingDeathLink(data)


ap_context = None
ap_loop = None


async def ArchipelagoMain(address, username, password):
    global ap_context, ap_loop

    ap_loop = asyncio.get_running_loop()

    context = RE1RContext()
    context.username = username
    context.password = password or None

    ap_context = context

    print(f"Connecting to Archipelago at {address}...")

    await context.connect(address)
    context.run_cli()

    try:
        await context.exit_event.wait()
    finally:
        await context.shutdown()


def RunArchipelago(address, username, password):
    try:
        asyncio.run(
            ArchipelagoMain(address, username, password)
        )
    except Exception as error:
        print(f"Archipelago connection error: {error}")

state = State.DISCONNECTED
dll_bridge = None

# In-memory delivery queue. Persistence and AP ReceivedItems integration
# will be added after the simulated delivery path is verified.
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
    threading.Thread(target=ConsoleCommandLoop, daemon=True).start()
    threading.Thread(target=ItemDeliveryWorker, daemon=True).start()
    if AP_SERVER_ADDRESS and AP_SLOT_NAME:
        ap_thread = threading.Thread(
            target=RunArchipelago,
            args=(AP_SERVER_ADDRESS, AP_SLOT_NAME, AP_PASSWORD),
            daemon=True
        )
        ap_thread.start()
        print("Archipelago connection started.")
    else:
        print("Archipelago disabled: configure AP_SERVER_ADDRESS and AP_SLOT_NAME to enable it.")

    dll_bridge = DLLBridge(DLL_HOST, DLL_PORT, DLL_RECONNECT_DELAY_SECONDS)
    try:
        dll_bridge.run_forever()
    except KeyboardInterrupt:
        print("Stopping RE1R client...")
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

        elif action == "test-itembox":
            print("The old direct test command is disabled. Use 'queue-test' instead.")

        else:
            print(
                "Commands: queue-add <item_id> <value>, queue-test, "
                "test-receive <ap_item_id>, queue-status, queue-retry"
            )


def ConvertAPItemID(ap_item_id: int) -> int:
    """
    Temporary conversion while APWorld ID generation is being clarified.

    Current assumption: the received Archipelago ID is already the native
    RE1 item ID. Change this function later if Dave's APWorld uses offsets
    or another ID scheme.
    """
    return ap_item_id


def LoadItemDefinitions():
    """Load the RE1 items.json file once, from beside client.py."""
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
        print(f"Could not load {ITEMS_JSON_PATH.name}: {error}")
        return None

    if not isinstance(data, list):
        print(f"Invalid {ITEMS_JSON_PATH.name}: expected a JSON list.")
        return None

    _item_definitions = data
    print(f"Loaded {len(_item_definitions)} item definitions from {ITEMS_JSON_PATH.name}.")
    return _item_definitions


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
                f"Skipping invalid decimal ID in items.json for "
                f"{item_data.get('name', 'unnamed item')}."
            )

    return None


def FindSpecialItemByAPID(ap_item_id: int):
    """
    Find entries without a native decimal ID, such as Victory.
    These are recognized but must not be sent to the native Item Box.
    """
    definitions = LoadItemDefinitions()
    if definitions is None:
        return None

    for item_data in definitions:
        if item_data.get("decimal") is not None:
            continue

        try:
            if int(item_data.get("id")) == ap_item_id:
                return item_data
        except (TypeError, ValueError):
            continue

    return None


def ProcessReceivedItem(ap_item_id: int, source: str = "Archipelago"):
    """
    Shared item-processing path for real ReceivedItems packets and
    the test-receive console command.
    """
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
            "count in items.json; not queued."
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
        print(
            f"Delivery #{delivery_id} confirmed in Item Box slot {slot_index}{suffix}. "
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
                            #Immediately send Repeat command
                            repeatCommand = {
                                    "messageType": "event",
                                    "eventType": "repeat",
                                    "args": {
                                        "messageToCopy": "Example repeat"
                                    }
                                }
                            SendMessage(repeatCommand)
                            readPlayerStateCommand = {
                                "messageType": "event",
                                "eventType": "readPlayerState",
                                "args": {}
                            }
                            SendMessage(readPlayerStateCommand)
                            # Read the first eight Item Box slots.
                            readBoxSlotsCommand = {
                                "messageType": "event",
                                "eventType": "readBoxSlots",
                                "args": {}
                            }
                            SendMessage(readBoxSlotsCommand)
                            # Native Item Box writes are manual only.
                            # Type 'test-itembox' in this console when ready to test.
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
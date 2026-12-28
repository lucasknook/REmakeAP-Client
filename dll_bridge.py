import json
import logging
import socket
import threading


class DLLBridge:
    """Own the DLL TCP connection, newline-delimited JSON transport, and reconnect loop.

    Game-specific message handling is supplied by the caller through
    ``on_message``. Connection-state changes are reported through
    ``on_state_changed`` so this module does not need to know about the
    client's State enum or Archipelago/game logic.
    """

    def __init__(self, host, port, on_message, on_state_changed,
                 retry_delay=1.0, logger=None):
        self.host = host
        self.port = port
        self.retry_delay = retry_delay
        self.on_message = on_message
        self.on_state_changed = on_state_changed
        self.logger = logger or logging.getLogger("Client")
        self._socket = None
        self._send_lock = threading.Lock()
        self._stop_event = threading.Event()

    @property
    def connected(self):
        with self._send_lock:
            return self._socket is not None

    def run_forever(self):
        """Connect, receive messages, and retry after a disconnect."""
        outage_logged = False
        while not self._stop_event.is_set():
            sock = None
            connected_this_attempt = False
            try:
                sock = socket.create_connection((self.host, self.port), timeout=5)
                sock.settimeout(None)
                with self._send_lock:
                    self._socket = sock

                connected_this_attempt = True
                outage_logged = False
                self.on_state_changed_connecting()
                self.logger.debug("Connected to DLL bridge; waiting for handshake.")
                self._receive_messages(sock)

            except OSError as error:
                if not self._stop_event.is_set():
                    if not outage_logged:
                        self.logger.info(
                            "DLL bridge unavailable.",
                            self.retry_delay,
                        )
                        outage_logged = True
                    self.logger.debug("DLL bridge connection error: %s", error)
            finally:
                self._close_socket(sock)
                self.on_state_changed_disconnected()

            # A socket may connect successfully and then be reset/closed by
            # the game. Report the transition once, not on every retry.
            if (
                connected_this_attempt
                and not self._stop_event.is_set()
                and not outage_logged
            ):
                self.logger.info(
                    "DLL bridge disconnected.",
                    self.retry_delay,
                )
                outage_logged = True

            if not self._stop_event.is_set():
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

    def _receive_messages(self, sock):
        """Decode framed DLL messages and pass them to the client callback."""
        received = b""
        while True:
            try:
                chunk = sock.recv(4096)
                if not chunk:
                    self.logger.info("DLL closed the connection.")
                    return
                received += chunk

                while b"\n" in received:
                    raw_message, received = received.split(b"\n", 1)
                    if not raw_message.strip():
                        continue
                    try:
                        full_message = raw_message.decode("utf-8")
                    except UnicodeDecodeError as error:
                        self.logger.warning("Ignoring non-UTF-8 DLL message: %s", error)
                        continue

                    try:
                        decoded_message = json.loads(full_message)
                    except (json.JSONDecodeError, TypeError):
                        self.logger.warning("Ignoring malformed JSON received from DLL.")
                        continue

                    try:
                        self.on_message(decoded_message)
                    except (KeyError, TypeError, ValueError) as error:
                        self.logger.warning("Ignoring malformed DLL command: %s", error)
            except OSError as error:
                # The reconnect loop reports the disconnected state once.
                # Keep the low-level socket detail available for DEBUG logs.
                self.logger.debug("DLL receive error: %s", error)
                return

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

    def on_state_changed_connecting(self):
        self.on_state_changed("connecting")

    def on_state_changed_disconnected(self):
        self.on_state_changed("disconnected")

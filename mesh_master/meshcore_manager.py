"""
mesh_master/meshcore_manager.py
MeshCore device integration for Mesh Master.

Runs a MeshCore connection in a dedicated asyncio event loop thread,
exposing a synchronous interface to the rest of the application.

MeshCore is an alternative mesh protocol/firmware (github.com/ripplebiz/MeshCore).
"""

import asyncio
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("meshcore_manager")

# Attempt to import meshcore; gracefully degrade if not installed
try:
    from meshcore import MeshCore, EventType, SerialConnection, TCPConnection  # type: ignore
    # `BLEConnection` imports even when `bleak` is missing (it is optional
    # inside the library), so the real availability flag must come from there —
    # otherwise a bleak-less install fails later with an ImportError instead of
    # the friendly message below.
    try:
        from meshcore import BLEConnection  # type: ignore
        try:
            from meshcore.ble_cx import BLEAK_AVAILABLE as _BLE_AVAILABLE  # type: ignore
        except Exception:
            _BLE_AVAILABLE = True
    except ImportError:
        _BLE_AVAILABLE = False
    MESHCORE_AVAILABLE = True
except ImportError:
    MESHCORE_AVAILABLE = False
    _BLE_AVAILABLE = False
    logger.warning("meshcore package not installed; MeshCore support disabled. Run: pip install meshcore")

# MeshCore companion firmware encodes the inbound route in one byte:
#   `out_frame[i++] = pkt->isRouteFlood() ? pkt->path_len : 0xFF;`
# (examples/companion_radio/MyMesh.cpp). So 0xFF means the packet arrived as a
# *direct* routed unicast — it carries no path — while any other value is the
# flood hop count, low 6 bits, with the hash width in the top 2 bits. The
# meshcore Python library's comment claims the reverse; the firmware and the
# official app's JS library (liamcottle/meshcore.js: "0xFF if was sent
# direct") both agree on this direction.
_DIRECT_PATH_LEN = 0xFF


def _is_direct_route(raw_path_len: Any) -> bool:
    """True when the radio reported a direct (routed, path-less) delivery."""
    return raw_path_len in (_DIRECT_PATH_LEN, -1)


def _hop_count(raw_path_len: Any) -> Optional[int]:
    """Convert a raw MeshCore ``path_len`` byte into a hop count.

    Returns None for a direct delivery (0xFF), which has no hop information.
    For flooded traffic the low six bits are the hop count and the top two
    bits the hash width.
    """
    if _is_direct_route(raw_path_len):
        return None
    try:
        return int(raw_path_len) & 0x3F
    except (TypeError, ValueError):
        return None

def _split_path(raw_path: Any, hash_size: Any) -> "tuple[List[str], int]":
    """Split a hex path blob into per-hop hashes in on-air order.

    ``hash_size`` is either a hash length in bytes (PATH_RESPONSE fields are
    named ``*_hash_len``) or a MeshCore ``path_hash_mode`` byte (0 = 1 byte).
    Returns ``([], size)`` when there is nothing usable.
    """
    try:
        size = int(hash_size)
    except (TypeError, ValueError):
        size = 1
    if size < 1:
        size = 1

    raw = str(raw_path or "").lower()
    stride = size * 2
    if not raw or len(raw) < stride:
        return [], size
    return [raw[i:i + stride] for i in range(0, len(raw) - stride + 1, stride)], size


class MeshCoreManager:
    """
    Manages a MeshCore device connection in a dedicated asyncio thread.

    Usage:
        manager = MeshCoreManager(
            on_message=my_message_callback,
            connection_type='serial',
            serial_port='/dev/ttyUSB0',
        )
        manager.start()
        ...
        manager.send_direct('pubkey_prefix_hex', 'Hello!')
        manager.send_channel(0, 'Broadcast message')
        manager.stop()

    The on_message callback receives a normalized dict:
        {
            'type':        'direct' | 'channel',
            'sender_id':   'mc_<pubkey_prefix>',  # unique ID for pipeline
            'sender_name': 'ShortName',            # from contacts lookup
            'sender_key':  '<pubkey_prefix>',      # raw hex prefix
            'text':        'message text',
            'channel_idx': 0,                      # channel messages only
            'is_direct':   True/False,
            'timestamp':   <unix int>,
            'raw':         {...},                  # original MeshCore payload
        }
    """

    def __init__(
        self,
        on_message: Callable[[Dict[str, Any]], None],
        on_status_change: Optional[Callable[[str], None]] = None,
        connection_type: str = "serial",
        serial_port: str = "",
        serial_baud: int = 115200,
        tcp_host: str = "",
        tcp_port: int = 4403,
        ble_address: str = "",
        ble_pin: str = "",
        auto_reconnect: bool = True,
        reconnect_delay: float = 10.0,
        debug: bool = False,
    ):
        if not MESHCORE_AVAILABLE:
            raise RuntimeError("meshcore package is not installed. Run: pip install meshcore")

        self._on_message = on_message
        self._on_status_change = on_status_change
        self._connection_type = connection_type.lower()
        self._serial_port = serial_port
        self._serial_baud = serial_baud
        self._tcp_host = tcp_host
        self._tcp_port = tcp_port
        self._ble_address = ble_address
        self._ble_pin = str(ble_pin) if ble_pin else ""
        self._auto_reconnect = auto_reconnect
        self._reconnect_delay = reconnect_delay
        self._debug = debug

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._mc: Optional[Any] = None  # MeshCore instance
        self._running = False
        self._connected = False
        self._status = "Disconnected"
        self._lock = threading.Lock()
        # Route reports received from the radio, keyed by 6-byte pubkey prefix.
        # PATH_UPDATE / PATH_RESPONSE arrive asynchronously and the meshcore
        # library does not merge them into its contact records, so we keep them.
        self._route_cache: Dict[str, Dict[str, Any]] = {}
        # Route observed on real inbound traffic: pubkey prefix -> hop count.
        # Every received message carries its own path length, so this answers
        # "how did that message reach me" without needing a discovery round
        # trip (which repeaters rarely answer).
        self._observed_in: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Public synchronous API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the MeshCore connection in a background thread."""
        if self._running:
            return
        if not MESHCORE_AVAILABLE:
            logger.error("Cannot start MeshCoreManager: meshcore not installed")
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run_event_loop,
            daemon=True,
            name="MeshCoreThread",
        )
        self._thread.start()
        logger.info("MeshCoreManager started")

    def stop(self) -> None:
        """Stop the MeshCore connection gracefully."""
        self._running = False
        if self._loop and self._mc:
            try:
                asyncio.run_coroutine_threadsafe(self._mc.disconnect(), self._loop)
            except Exception:
                pass
        self._set_status("Disconnected")
        logger.info("MeshCoreManager stopped")

    def send_direct(self, dst_key: str, text: str, timeout: float = 45.0,
                    ack_wait: bool = True) -> bool:
        """
        Send a direct message to a contact identified by public key prefix.
        Thread-safe; blocks until sent or timeout.

        With ``ack_wait`` (the default) the send uses the library's
        ``send_msg_with_retry``: it waits for the peer's ACK, retries on a
        missed ACK, and finally resets the route to flood. Plain ``send_msg``
        returns MSG_SENT as soon as the radio accepts the packet, so a reply
        aimed down a stale 1-hop path is transmitted and lost silently — the
        node looks mute from anywhere out of direct range.
        """
        # The app tags MeshCore destinations as "mc_<pubkeyprefix>"; the library
        # only accepts bare hex, so strip it here (ValueError otherwise).
        if isinstance(dst_key, str) and dst_key.startswith("mc_"):
            dst_key = dst_key[3:]
        if not self._is_ready():
            logger.warning("send_direct called but MeshCore not connected")
            return False
        try:
            # Check if event loop is closed before attempting send
            if self._loop and self._loop.is_closed():
                logger.error("send_direct failed: event loop is closed")
                return False

            if ack_wait:
                coro = self._mc.commands.send_msg_with_retry(
                    dst_key, text, max_attempts=3, max_flood_attempts=2,
                )
            else:
                coro = self._mc.commands.send_msg(dst_key, text)
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
            result = future.result(timeout=timeout)

            if result is None:
                logger.warning(f"send_direct: no ACK from {dst_key[:8]} (all attempts)")
                return False
            if result.type == EventType.ERROR:
                logger.error(f"send_msg returned ERROR: {result.payload}, {result.attributes}")
                return False

            return True
        except Exception as exc:
            import traceback
            tb_str = traceback.format_exc()
            exc_str = str(exc) if str(exc) else "(empty message)"
            exc_type = type(exc).__name__
            print(f"[DEBUG] send_direct exception: type={exc_type}, msg={exc_str}")
            logger.error(f"send_direct failed: type={exc_type}, msg={exc_str}\n{tb_str}")
            return False

    def send_direct_chunks(self, dst_key: str, text: str, chunk_size: int = 150,
                           chunk_delay: float = 3.0, timeout: float = 45.0) -> bool:
        """
        Send a direct message, splitting into chunks for LoRa.
        Waits chunk_delay seconds between chunks to avoid overwhelming the network.
        """
        if not text:
            return True
        if not self._is_ready():
            logger.warning("send_direct_chunks called but MeshCore not connected")
            return False

        # Split into chunks at word boundaries
        chunks = []
        while text:
            if len(text) <= chunk_size:
                chunks.append(text)
                break
            cut = text.rfind(' ', 0, chunk_size)
            if cut == -1:
                cut = chunk_size
            chunks.append(text[:cut])
            text = text[cut:].lstrip()

        logger.info(f"send_direct_chunks: {len(chunks)} chunk(s) to {dst_key[:8]}")
        all_ok = True
        for i, chunk in enumerate(chunks):
            if i > 0:
                time.sleep(chunk_delay)
            ok = self.send_direct(dst_key, chunk, timeout=timeout)
            if not ok:
                logger.error(f"send_direct_chunks: chunk {i+1}/{len(chunks)} failed")
                all_ok = False
            else:
                logger.info(f"send_direct_chunks: chunk {i+1}/{len(chunks)} sent ({len(chunk)} chars)")
        return all_ok


    def send_channel(self, channel_idx: int, text: str, timeout: float = 15.0) -> bool:
        """
        Broadcast a message to a MeshCore channel.
        Thread-safe; blocks until sent or timeout.
        """
        if not self._is_ready():
            logger.warning("send_channel called but MeshCore not connected")
            return False
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._mc.commands.send_chan_msg(channel_idx, text),
                self._loop,
            )
            result = future.result(timeout=timeout)
            return result.type != EventType.ERROR
        except Exception as exc:
            logger.error(f"send_channel failed: {exc}")
            return False

    def get_contacts(self) -> Dict[str, Any]:
        """Return the current contact list (keyed by public key)."""
        if self._mc:
            return dict(self._mc.contacts)
        return {}

    def get_contact_by_prefix(self, prefix: str) -> Optional[Dict[str, Any]]:
        """Look up a contact by public key prefix."""
        if self._mc:
            return self._mc.get_contact_by_key_prefix(prefix)
        return None

    def get_contact_name(self, pubkey_prefix: str) -> str:
        """Return a human-readable name for a contact prefix, or the prefix itself."""
        contact = self.get_contact_by_prefix(pubkey_prefix)
        if contact:
            return (
                contact.get("adv_name")
                or contact.get("name")
                or contact.get("public_key", pubkey_prefix)[:8]
            )
        return pubkey_prefix[:8]

    # ------------------------------------------------------------------
    # Route / path inspection
    # ------------------------------------------------------------------

    def find_contacts(self, query: str) -> List[Dict[str, Any]]:
        """Return contacts matching ``query`` by name (case-insensitive
        substring), public-key prefix, or the ``mc_`` id form used by the app.
        """
        if not query or not self._mc:
            return []
        needle = str(query).strip()
        if needle.lower().startswith("mc_"):
            needle = needle[3:]
        needle_l = needle.lower()
        if not needle_l:
            return []

        # Rank by specificity so a full public-key prefix or an exact name wins
        # over an incidental substring hit ("FEDC" matching "FEDC Repeater"
        # should not also pull in every other FEDC* node).
        exact_name: List[Dict[str, Any]] = []
        prefix: List[Dict[str, Any]] = []
        substring: List[Dict[str, Any]] = []
        for contact in self.get_contacts().values():
            name = (contact.get("adv_name") or contact.get("name") or "")
            pubkey = (contact.get("public_key") or "").lower()
            if name.lower() == needle_l:
                exact_name.append(contact)
            elif pubkey.startswith(needle_l):
                prefix.append(contact)
            elif needle_l in name.lower():
                substring.append(contact)
        return exact_name or prefix or substring

    def get_route(self, pubkey_prefix: str) -> Optional[Dict[str, Any]]:
        """Describe the cached routes for a contact, in both directions.

        Returns a dict:
            {
                'name':       contact display name,
                'public_key': full hex public key,
                'flood':      True when no outbound route is cached,
                'hops':       outbound hops [hex hash, …] — route *to* the peer,
                              index 0 being the first repeater,
                'hash_size':  bytes per outbound hop hash,
                'in_hops':    inbound hops [hex hash, …] — the route that peer's
                              last packet took *to reach us*, or [] if unknown,
                'in_hash_size': bytes per inbound hop hash,
                'source':     where the data came from,
            }
        or None when the contact is unknown.
        """
        contact = self.get_contact_by_prefix(pubkey_prefix)
        if not contact:
            return None

        raw_len = contact.get("out_path_len")
        # The firmware uses OUT_PATH_UNKNOWN (-1 / 255 on the wire) for "no route
        # cached — flood". A *zero* length with an empty path is a valid direct
        # route with no repeaters in between (the peer is in radio range), which
        # is exactly what the MeshCore app shows as "direct".
        flood = raw_len in (-1, 255) or raw_len is None

        hash_mode = contact.get("out_path_hash_mode")
        if hash_mode is None or hash_mode < 0:
            hash_mode = 0
        hash_size = int(hash_mode) + 1

        # `out_path` is already in on-air order: the firmware shifts the path
        # left as each repeater consumes its own hash, so index 0 is next hop.
        hops, hash_size = _split_path(contact.get("out_path"), hash_size)
        in_hops: List[str] = []
        in_hash_size = hash_size

        # A route report pushed by the radio is fresher than the contact record
        # (the library never merges PATH_RESPONSE into it), and it is the only
        # source for the inbound direction.
        source = "contact"
        cached = self._route_cache.get((contact.get("public_key") or "").lower()[:12])
        if cached:
            if cached.get("hops"):
                hops = list(cached["hops"])
                hash_size = int(cached.get("hash_size") or hash_size)
                flood = False
                source = str(cached.get("source") or "path_response")
            if cached.get("in_hops"):
                in_hops = list(cached["in_hops"])
                in_hash_size = int(cached.get("in_hash_size") or hash_size)

        # Last route an actual packet from this node took to reach us. The
        # radio reports a 6-byte prefix; match it tolerantly so a shorter or
        # longer stored key still resolves.
        full_key = (contact.get("public_key") or "").lower()
        observed = self._observed_in.get(full_key[:12])
        if observed is None:
            for key, entry in self._observed_in.items():
                if key and (full_key.startswith(key) or key.startswith(full_key[:12])):
                    observed = entry
                    break

        return {
            "name": contact.get("adv_name") or contact.get("name") or "?",
            "public_key": contact.get("public_key") or "",
            # `flood` alone decides this: an empty hop list is a *valid* direct
            # route when the peer is in radio range, so it must not be folded in.
            "flood": flood,
            "hops": hops,
            "hash_size": hash_size,
            "in_hops": in_hops,
            "in_hash_size": in_hash_size,
            "observed_in_hops": (observed or {}).get("hops"),
            "observed_in_direct": (observed or {}).get("direct"),
            "observed_in_time": (observed or {}).get("timestamp"),
            "source": source,
        }

    def refresh_route(self, pubkey_prefix: str, timeout: float = 20.0) -> Optional[Dict[str, Any]]:
        """Ask the radio for a contact's route and wait for the reply.

        Tries the cached advert path first (instant when the radio has one),
        then falls back to an on-air path discovery, which the destination
        answers with a delivery report. Returns the refreshed route dict (as
        ``get_route``) or None when nothing arrived in time.
        """
        if not self._is_ready():
            return None

        def _send(coro_factory, wait: float) -> bool:
            try:
                future = asyncio.run_coroutine_threadsafe(coro_factory(), self._loop)
                result = future.result(timeout=wait)
                return result is not None and result.type != EventType.ERROR
            except Exception as exc:
                logger.warning(f"refresh_route request failed: {exc}")
                return False

        # 1) Cached advert path — answered immediately when available.
        _send(lambda: self._mc.commands.get_advert_path(pubkey_prefix), 10.0)
        route = self.get_route(pubkey_prefix)
        # A 0-hop route is a real answer (peer in radio range), so stop here.
        if route and not route["flood"]:
            return route

        # 2) On-air discovery. The reply is asynchronous, so poll the cache.
        contact = self.get_contact_by_prefix(pubkey_prefix)
        full_key = (contact or {}).get("public_key") or pubkey_prefix
        before = dict(self._route_cache.get(full_key[:12]) or {})
        _send(lambda: self._mc.commands.send_path_discovery(full_key), 15.0)

        deadline = time.time() + timeout
        while time.time() < deadline:
            cached = self._route_cache.get(full_key[:12])
            if cached and cached != before:
                return self.get_route(pubkey_prefix)
            time.sleep(0.5)

        return self.get_route(pubkey_prefix)

    def refresh_contacts(self, timeout: float = 10.0) -> bool:
        """Force a contacts refresh from the device."""
        if not self._is_ready():
            return False
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._mc.ensure_contacts(follow=True),
                self._loop,
            )
            future.result(timeout=timeout)
            return True
        except Exception as exc:
            logger.error(f"refresh_contacts failed: {exc}")
            return False

    def send_advert(self) -> bool:
        """Broadcast an advertisement to announce this node."""
        if not self._is_ready():
            return False
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._mc.commands.send_advert(),
                self._loop,
            )
            result = future.result(timeout=10)
            return result.type != EventType.ERROR
        except Exception as exc:
            logger.error(f"send_advert failed: {exc}")
            return False

    def _remember_inbound_route(self, pubkey_prefix: str, payload: Dict[str, Any]) -> None:
        """Record how an inbound packet reached us.

        The radio reports a hop count for flooded packets and ``0xFF`` for
        direct ones, so this is the ground truth for "the path this message
        took" — no discovery round trip needed.
        """
        if not pubkey_prefix:
            return
        try:
            self._observed_in[str(pubkey_prefix).lower()] = {
                "hops": _hop_count(payload.get("path_len")),
                "direct": _is_direct_route(payload.get("path_len")),
                "timestamp": payload.get("sender_timestamp") or int(time.time()),
            }
        except Exception as exc:
            logger.debug(f"could not record inbound route: {exc}")

    @property
    def is_connected(self) -> bool:
        return self._connected and self._mc is not None

    @property
    def status(self) -> str:
        return self._status

    @property
    def self_info(self) -> Dict[str, Any]:
        if self._mc:
            return dict(self._mc.self_info)
        return {}

    @property
    def node_name(self) -> str:
        info = self.self_info
        return info.get("adv_name") or info.get("name") or "MeshCore Node"

    @property
    def node_key(self) -> str:
        """Return the first 12 hex chars of this node's public key."""
        info = self.self_info
        pk = info.get("public_key") or ""
        return pk[:12] if pk else ""

    # ------------------------------------------------------------------
    # Internal async machinery
    # ------------------------------------------------------------------

    def _is_ready(self) -> bool:
        return (
            self._running
            and self._connected
            and self._mc is not None
            and self._loop is not None
        )

    def _set_status(self, status: str) -> None:
        self._status = status
        if self._on_status_change:
            try:
                self._on_status_change(status)
            except Exception:
                pass

    def _bluez_disconnect(self) -> None:
        """Force a BlueZ-level disconnect for the configured address.

        After a failed pairing the radio can keep a half-open link that rejects
        a new connection for several seconds. Dropping it at the BlueZ layer
        (the same thing `bluetoothctl disconnect` does) clears that state.
        """
        if not self._ble_address:
            return
        try:
            import subprocess
            subprocess.run(
                ["bluetoothctl", "disconnect", self._ble_address],
                timeout=10, check=False,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            logger.debug(f"bluez disconnect failed: {exc}")

    def _run_event_loop(self) -> None:
        """Entry point for the background thread."""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._connection_manager())
        except Exception as exc:
            logger.error(f"MeshCore event loop crashed: {exc}")
        finally:
            self._connected = False
            # Close the loop without delay - BLE callbacks handle their own errors
            self._loop = None

    async def _connection_manager(self) -> None:
        """Outer loop: connect, run, reconnect if needed."""
        while self._running:
            try:
                await self._connect_and_run()
            except Exception as exc:
                logger.error(f"MeshCore connection error: {exc}")
                self._connected = False
                self._mc = None
                self._set_status(f"Error: {exc}")

            if not self._running:
                break

            if self._auto_reconnect:
                logger.info(f"MeshCore reconnecting in {self._reconnect_delay}s…")
                self._set_status(f"Reconnecting in {int(self._reconnect_delay)}s…")
                await asyncio.sleep(self._reconnect_delay)
            else:
                break

    async def _connect_and_run(self) -> None:
        """Create the connection and run until disconnected or stopped."""
        self._set_status("Connecting…")
        logger.info(f"MeshCore connecting via {self._connection_type}…")

        mc = await self._create_connection()
        if mc is None:
            raise ConnectionError(f"Failed to connect via {self._connection_type}")

        # CRITICAL: Start the dispatcher before using mc
        # The dispatcher must be running before BLE callbacks fire
        await mc.dispatcher.start()

        self._mc = mc
        self._connected = True
        self._set_status("Connected")
        logger.info(f"MeshCore connected. Node: {self.node_name} ({self.node_key})")

        # Subscribe to incoming messages and route reports
        mc.subscribe(EventType.CONTACT_MSG_RECV, self._handle_contact_message)
        mc.subscribe(EventType.CHANNEL_MSG_RECV, self._handle_channel_message)
        mc.subscribe(EventType.DISCONNECTED, self._handle_disconnect)
        for evt_name in ("PATH_RESPONSE", "PATH_UPDATE", "ADVERT_PATH"):
            evt = getattr(EventType, evt_name, None)
            if evt is not None:
                mc.subscribe(evt, self._handle_path_event)

        # Fetch contacts
        try:
            await mc.commands.get_contacts()
        except Exception as exc:
            logger.warning(f"Failed to fetch initial contacts: {exc}")

        # Start auto-fetching pending messages
        try:
            await mc.start_auto_message_fetching()
        except Exception as exc:
            logger.warning(f"Failed to start auto message fetching: {exc}")

        # Keep running until stopped or disconnected
        while self._running and self._connected:
            await asyncio.sleep(0.5)

    async def _create_connection(self) -> Optional[Any]:
        """Create and return a MeshCore instance for the configured transport."""
        try:
            if self._connection_type == "tcp":
                if not self._tcp_host:
                    raise ValueError("tcp_host not configured")
                return await MeshCore.create_tcp(
                    self._tcp_host,
                    self._tcp_port,
                    debug=self._debug,
                    auto_reconnect=False,  # we handle reconnect ourselves
                    default_timeout=10.0,
                )
            elif self._connection_type == "ble":
                if not _BLE_AVAILABLE:
                    raise RuntimeError("BLEConnection not available; install bleak")
                try:
                    return await MeshCore.create_ble(
                        address=self._ble_address or None,
                        pin=self._ble_pin or None,
                        debug=self._debug,
                        auto_reconnect=False,
                        default_timeout=10.0,
                    )
                except Exception as exc:
                    # The PIN is only needed for the *first* pairing. On an
                    # already-bonded device `BleakClient.pair()` can raise on
                    # some BlueZ versions and the library then tears down the
                    # freshly established link, leaving the radio's own link
                    # half-open for a few seconds. Retry without the PIN after
                    # a settle delay so a bonded radio still connects.
                    if not self._ble_pin:
                        raise
                    logger.warning(f"BLE connect with PIN failed ({exc}); retrying without PIN")
                    self._bluez_disconnect()
                    await asyncio.sleep(3.0)
                    return await MeshCore.create_ble(
                        address=self._ble_address or None,
                        debug=self._debug,
                        auto_reconnect=False,
                        default_timeout=10.0,
                    )
            else:
                # serial (default)
                if not self._serial_port:
                    raise ValueError("serial_port not configured")
                return await MeshCore.create_serial(
                    self._serial_port,
                    self._serial_baud,
                    debug=self._debug,
                    auto_reconnect=False,
                    default_timeout=10.0,
                )
        except Exception as exc:
            logger.error(f"MeshCore _create_connection failed: {exc}")
            # Propagate so the status callback can surface the real reason
            # (e.g. permission denied / port busy) instead of a generic message.
            raise

    async def _handle_contact_message(self, event: Any) -> None:
        """Process an incoming direct (contact) message."""
        try:
            payload = event.payload
            pubkey_prefix = payload.get("pubkey_prefix", "")
            text = payload.get("text", "").strip()
            if not text:
                return

            sender_name = self.get_contact_name(pubkey_prefix)
            sender_id = f"mc_{pubkey_prefix}"

            # Propagate RF/route fields from MeshCore payload so Telegram & dashboard
            # can show hops, SNR, RSSI. Keys match what meshcore.reader.py puts in the payload.
            normalized = {
                "type": "direct",
                "sender_id": sender_id,
                "sender_name": sender_name,
                "sender_key": pubkey_prefix,
                "text": text,
                "channel_idx": None,
                "is_direct": True,
                "timestamp": payload.get("sender_timestamp", int(time.time())),
                "raw": payload,
                # RF/route metadata (only present in V3 packets or when logged)
                "snr": payload.get("SNR"),
                "rssi": payload.get("RSSI"),
                "path_len": _hop_count(payload.get("path_len")),
                "path_hash_mode": payload.get("path_hash_mode"),
                "path": payload.get("path"),
                "attempt": payload.get("attempt"),
                "direct": _is_direct_route(payload.get("path_len")),
            }
            self._remember_inbound_route(pubkey_prefix, payload)
            logger.debug(f"MeshCore DM from {sender_name}: [{len(text)} chars]")
            # CRITICAL: dispatch to a separate thread — the callback may call
            # send_direct(), which uses run_coroutine_threadsafe on THIS loop.
            # If we block the loop here, that call deadlocks.
            threading.Thread(
                target=self._on_message, args=(normalized,),
                daemon=True, name="MeshCoreMsgHandler",
            ).start()
        except Exception as exc:
            logger.error(f"Error handling contact message: {exc}")

    async def _handle_channel_message(self, event: Any) -> None:
        """Process an incoming channel broadcast message."""
        try:
            payload = event.payload
            text = payload.get("text", "").strip()
            channel_idx = payload.get("channel_idx", 0)
            if not text:
                return

            # Channel messages don't include a sender pubkey in the payload
            # Use a placeholder; the text may contain a callsign prefix
            sender_id = f"mc_chan{channel_idx}"
            sender_name = f"Channel {channel_idx}"

            # Propagate RF/route fields from MeshCore payload so Telegram & dashboard
            # can show hops, SNR, RSSI. Keys match what meshcore.reader.py puts in the payload.
            normalized = {
                "type": "channel",
                "sender_id": sender_id,
                "sender_name": sender_name,
                "sender_key": "",
                "text": text,
                "channel_idx": channel_idx,
                "is_direct": False,
                "timestamp": payload.get("sender_timestamp", int(time.time())),
                "raw": payload,
                # RF/route metadata (only present in V3 packets or when logged)
                "snr": payload.get("SNR"),
                "rssi": payload.get("RSSI"),
                "path_len": _hop_count(payload.get("path_len")),
                "path_hash_mode": payload.get("path_hash_mode"),
                "path": payload.get("path"),
                "attempt": payload.get("attempt"),
                "direct": _is_direct_route(payload.get("path_len")),
            }
            logger.debug(f"MeshCore CH{channel_idx}: [{len(text)} chars]")
            # CRITICAL: dispatch to a separate thread (same reason as DM handler)
            threading.Thread(
                target=self._on_message, args=(normalized,),
                daemon=True, name="MeshCoreChanHandler",
            ).start()
        except Exception as exc:
            logger.error(f"Error handling channel message: {exc}")

    async def _handle_disconnect(self, event: Any) -> None:
        """Handle a disconnect event from MeshCore."""
        reason = event.payload.get("reason", "unknown") if isinstance(event.payload, dict) else str(event.payload)
        logger.warning(f"MeshCore device disconnected: {reason}")
        self._connected = False
        self._set_status("Disconnected")

    async def _handle_path_event(self, event: Any) -> None:
        """Cache a route report pushed by the radio.

        ``PATH_RESPONSE`` carries both directions for a contact:

        * ``out_path`` — the route *to* that contact, i.e. the hops our radio
          would use when sending. ``out_path[0]`` is the first repeater.
        * ``in_path``  — the route the peer's last packet actually took *to
          reach us*, which is what "the path this message took" means.

        ``ADVERT_PATH`` carries the cached advert path for a contact, and
        ``PATH_UPDATE`` only says a contact learned a route (no hop data).
        Everything is normalized into ``_route_cache`` keyed by the 6-byte
        public-key prefix.
        """
        try:
            payload = event.payload if isinstance(event.payload, dict) else {}
            prefix = (
                payload.get("pubkey_pre")
                or payload.get("pubkey_prefix")
                or (payload.get("public_key") or "")[:12]
            )
            if not prefix:
                return
            prefix = str(prefix).lower()

            if "out_path" in payload:
                # PATH_RESPONSE. Both lists are stored in on-air order: the
                # firmware shifts the path left as each repeater consumes its
                # own hash (Mesh::removeSelfFromPath), so index 0 is the next
                # hop, not the last one. Do not reverse.
                out_hops, out_size = _split_path(
                    payload.get("out_path"), payload.get("out_path_hash_len"))
                in_hops, in_size = _split_path(
                    payload.get("in_path"), payload.get("in_path_hash_len"))
                entry = self._route_cache.setdefault(prefix, {})
                entry.update({
                    "hops": out_hops,
                    "hash_size": out_size,
                    "in_hops": in_hops,
                    "in_hash_size": in_size,
                    "source": "path_response",
                })
                logger.info(
                    f"Route for {prefix}: to-peer {out_hops} / from-peer {in_hops}")
            elif "path" in payload:
                # ADVERT_PATH: the path a contact's advert took to reach us.
                hash_mode = payload.get("path_hash_mode")
                hash_len = int(hash_mode) + 1 if isinstance(hash_mode, int) and hash_mode >= 0 else 1
                hops, _ = _split_path(payload.get("path"), hash_len)
                if hops:
                    entry = self._route_cache.setdefault(prefix, {})
                    entry.update({
                        "hops": hops,
                        "hash_size": hash_len,
                        "source": "advert_path",
                    })
            elif "public_key" in payload:
                # PATH_UPDATE: a route exists now, but its content is not in
                # this packet. Mark the contact so a later refresh re-reads it.
                logger.debug(f"Route update for {prefix}")
        except Exception as exc:
            logger.error(f"Error handling path event: {exc}")

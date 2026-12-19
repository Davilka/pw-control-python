"""MIDI input management with hot-plug support."""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

LOG = logging.getLogger(__name__)


class MidiUnavailable(RuntimeError):
    """Raised when python-rtmidi or the MIDI subsystem is unavailable."""


# Each RTMidi input becomes a visible ALSA sequencer client. Opening those
# clients again would create an endless chain of pw-midi-volume devices.
_INTERNAL_PORT_PREFIXES = (
    "pw-midi-volume:",
    "pw-midi-volume-probe:",
)
_PORT_ID_RE = re.compile(r"^(?P<name>.*?)\s+(?P<client>\d+):(?P<port>\d+)$")

TRANSPORT_ALSA = "alsa"
TRANSPORT_PIPEWIRE = "pipewire"
_TRANSPORT_LABELS = {
    TRANSPORT_ALSA: "ALSA",
    TRANSPORT_PIPEWIRE: "PipeWire",
}
_TRANSPORT_API_ATTRS = {
    TRANSPORT_ALSA: "API_LINUX_ALSA",
    TRANSPORT_PIPEWIRE: "API_UNIX_JACK",
}
_TRANSPORT_PREFIX_RE = re.compile(
    r"^\s*(?P<transport>alsa|pipewire)\s*:\s*",
    re.IGNORECASE,
)


def _is_internal_port_name(name: str) -> bool:
    return any(
        name.casefold().startswith(prefix) for prefix in _INTERNAL_PORT_PREFIXES
    )


def filter_input_ports(ports: Sequence[str]) -> list[str]:
    """Remove this application's own ALSA sequencer clients."""

    return [name for name in ports if not _is_internal_port_name(name)]


def split_midi_port_name(port_name: str) -> tuple[str | None, str]:
    """Split ``"ALSA: ..."`` / ``"PipeWire: ..."`` into transport and name."""

    match = _TRANSPORT_PREFIX_RE.match(port_name)
    if not match:
        return None, port_name
    transport = match.group("transport").casefold()
    if transport == TRANSPORT_ALSA:
        return TRANSPORT_ALSA, port_name[match.end() :]
    return TRANSPORT_PIPEWIRE, port_name[match.end() :]


def format_midi_port(transport: str, port_name: str) -> str:
    """Add the transport prefix shown in the device list and saved config."""

    label = _TRANSPORT_LABELS.get(transport, transport)
    return f"{label}: {port_name}"


def _is_internal_pipewire_port(name: str) -> bool:
    if _is_internal_port_name(name):
        return True
    if name.casefold().startswith("midi-bridge:"):
        return _is_internal_port_name(name.split(":", 1)[1].lstrip())
    return False


def _pipewire_port_entries(ports: Sequence[str]) -> list[tuple[int, str]]:
    """Filter PipeWire/JACK inputs and hide redundant ALSA bridge aliases."""

    entries = [
        (index, name)
        for index, name in enumerate(ports)
        if not _is_internal_pipewire_port(name)
    ]
    native_clients = {
        name.rsplit(":", 1)[0].strip().casefold()
        for _, name in entries
        if not name.casefold().startswith("midi-bridge:")
    }
    result: list[tuple[int, str]] = []
    for index, name in entries:
        if name.casefold().startswith("midi-bridge:"):
            device = name.split(":", 2)[1].strip().casefold()
            if device in native_clients:
                continue
        result.append((index, name))
    return result


def _port_entries(transport: str, ports: Sequence[str]) -> list[tuple[int, str]]:
    """Return ``(original_index, name)`` pairs for one transport."""

    if transport == TRANSPORT_ALSA:
        return [
            (index, name)
            for index, name in enumerate(ports)
            if not _is_internal_port_name(name)
        ]
    return _pipewire_port_entries(ports)


def _transport_api(rtmidi: Any, transport: str) -> Any | None:
    attr = _TRANSPORT_API_ATTRS.get(transport)
    if attr is None:
        return None
    return getattr(rtmidi, attr, None)


def _available_transports(rtmidi: Any) -> tuple[str, ...]:
    transports = tuple(
        transport
        for transport in (TRANSPORT_ALSA, TRANSPORT_PIPEWIRE)
        if _transport_api(rtmidi, transport) is not None
    )
    # Minimal/legacy wrappers without API constants behave like the old ALSA
    # backend (python-rtmidi's default API).
    return transports or (TRANSPORT_ALSA,)


def _create_midi_in(rtmidi: Any, transport: str, *, name: str) -> Any:
    api = _transport_api(rtmidi, transport)
    if api is None:
        if transport == TRANSPORT_ALSA:
            return rtmidi.MidiIn(name=name)
        label = _TRANSPORT_LABELS.get(transport, transport)
        raise MidiUnavailable(f"{label} MIDI backend is not available")
    return rtmidi.MidiIn(api, name=name)


def midi_port_details(port_name: str) -> tuple[str, str | None]:
    """Split an ALSA port name into its interface name and client:port id.

    Example: ``SMC-Mixer:SMC-Mixer Bluetooth 130:0`` becomes
    ``("SMC-Mixer:SMC-Mixer Bluetooth", "130:0")``.
    """

    match = _PORT_ID_RE.match(port_name)
    if match:
        return match.group("name"), f"{match.group('client')}:{match.group('port')}"
    return port_name, None


def _port_identity(port_name: str) -> str:
    """Stable identity that ignores a changing ALSA client id."""

    match = _PORT_ID_RE.match(port_name)
    if not match:
        return port_name.strip().casefold()
    name = match.group("name").strip().casefold()
    return f"{name}#{match.group('port')}"


@dataclass(frozen=True, slots=True)
class MidiEvent:
    """A raw MIDI message received from one input port."""

    port: str
    message: tuple[int, ...]
    timestamp: float


_NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


def _note_name(number: int) -> str:
    return f"{_NOTE_NAMES[number % 12]}{number // 12 - 1}"


def describe_midi_message(message: Sequence[int]) -> str:
    """Return a compact human-readable description of a MIDI message."""

    if not message:
        return "Empty message"

    status = message[0]
    if status >= 0xF0:
        system_messages = {
            0xF0: "SysEx",
            0xF1: "MIDI Time Code",
            0xF2: "Song Position",
            0xF3: "Song Select",
            0xF6: "Tune Request",
            0xF7: "End of SysEx",
            0xF8: "Clock",
            0xFA: "Start",
            0xFB: "Continue",
            0xFC: "Stop",
            0xFE: "Active Sensing",
            0xFF: "Reset",
        }
        name = system_messages.get(status, f"System 0x{status:02X}")
        return f"{name} ({len(message)} byte(s))"

    message_type = status & 0xF0
    channel = (status & 0x0F) + 1

    if message_type == 0x80 and len(message) >= 3:
        note = message[1] & 0x7F
        velocity = message[2] & 0x7F
        return f"ch {channel:02d}  Note Off {_note_name(note)} velocity {velocity}"
    if message_type == 0x90 and len(message) >= 3:
        note = message[1] & 0x7F
        velocity = message[2] & 0x7F
        if velocity == 0:
            return f"ch {channel:02d}  Note Off {_note_name(note)} velocity 0"
        return f"ch {channel:02d}  Note On {_note_name(note)} velocity {velocity}"
    if message_type == 0xA0 and len(message) >= 3:
        note = message[1] & 0x7F
        pressure = message[2] & 0x7F
        return f"ch {channel:02d}  Poly Pressure {_note_name(note)} = {pressure}"
    if message_type == 0xB0 and len(message) >= 3:
        cc = message[1] & 0x7F
        value = message[2] & 0x7F
        return f"ch {channel:02d}  CC {cc} = {value}"
    if message_type == 0xC0 and len(message) >= 2:
        return f"ch {channel:02d}  Program Change {message[1] & 0x7F}"
    if message_type == 0xD0 and len(message) >= 2:
        return f"ch {channel:02d}  Channel Pressure {message[1] & 0x7F}"
    if message_type == 0xE0 and len(message) >= 3:
        bend = (message[1] & 0x7F) | ((message[2] & 0x7F) << 7)
        return f"ch {channel:02d}  Pitch Bend {bend - 8192:+d}"

    raw = " ".join(f"{byte:02X}" for byte in message)
    return f"Raw MIDI: {raw}"


def port_matches(port_filter: str | None, port_name: str) -> bool:
    """Match a configured input filter against a MIDI port name.

    ALSA client ids change when a device is reconnected, while the interface
    name and port index remain stable. Therefore a stored port such as
    ``SMC-Mixer:SMC-Mixer Bluetooth 128:0`` still matches the reconnected
    ``SMC-Mixer:SMC-Mixer Bluetooth 131:0``.

    A filter prefixed with ``ALSA:`` or ``PipeWire:`` only matches that
    transport. Unprefixed legacy filters keep matching ALSA, as before.
    """

    if not port_filter:
        return True
    filter_transport, filter_name = split_midi_port_name(port_filter.strip())
    candidate_transport, candidate_name = split_midi_port_name(port_name.strip())

    if filter_transport is not None:
        if candidate_transport is not None and candidate_transport != filter_transport:
            return False
    elif candidate_transport == TRANSPORT_PIPEWIRE:
        # Legacy configs had no transport prefix and selected ALSA ports.
        return False

    configured = filter_name.strip().casefold()
    actual = candidate_name.strip().casefold()
    if configured in actual:
        return True
    return _port_identity(filter_name) == _port_identity(candidate_name)


def _import_rtmidi() -> Any:
    try:
        import rtmidi
    except Exception as exc:  # import can fail due to system libraries
        raise MidiUnavailable(
            "python-rtmidi is not available. Install it with "
            "`pip install python-rtmidi` (and ALSA development headers if "
            "your platform has no binary wheel)."
        ) from exc
    return rtmidi


def _release_midi(midi: Any) -> None:
    """Close an RTMidi port and explicitly delete its backend client.

    python-rtmidi keeps the ALSA sequencer client (and its internal pipe)
    open until ``delete()`` is called. Dropping the Python reference is not
    enough, so every ``MidiIn`` created by the application must be released
    through this helper.
    """

    if midi is None:
        return
    try:
        deleted = getattr(midi, "is_deleted", False)
        if callable(deleted):
            deleted = deleted()
        if deleted:
            return
    except Exception:
        pass

    delete = getattr(midi, "delete", None)
    if callable(delete):
        try:
            delete()
            return
        except Exception as exc:
            LOG.debug("error while deleting MIDI client: %s", exc)
    try:
        midi.close_port()
    except Exception as exc:
        LOG.debug("error while closing MIDI port: %s", exc)


def list_input_ports() -> list[str]:
    """Return MIDI inputs from both transports with ``ALSA:``/``PipeWire:`` prefixes."""

    rtmidi = _import_rtmidi()
    ports: list[str] = []
    failures: list[Exception] = []
    attempted = 0
    for transport in _available_transports(rtmidi):
        attempted += 1
        probe = None
        try:
            probe = _create_midi_in(
                rtmidi, transport, name="pw-midi-volume-probe"
            )
            raw_ports = probe.get_ports()
        except Exception as exc:  # rtmidi raises backend-specific exception types
            failures.append(exc)
            LOG.debug(
                "cannot enumerate %s MIDI inputs: %s",
                _TRANSPORT_LABELS.get(transport, transport),
                exc,
            )
            continue
        finally:
            _release_midi(probe)
        for _, name in _port_entries(transport, raw_ports):
            ports.append(format_midi_port(transport, name))

    if failures and len(failures) == attempted and not ports:
        exc = failures[0]
        raise MidiUnavailable(f"cannot enumerate MIDI inputs: {exc}") from exc
    return ports


def parse_cc(message: Sequence[int]) -> tuple[int, int, int] | None:
    """Parse a channel message and return ``(channel, cc, value)``.

    Only Control Change messages are accepted. Channel is zero-based here.
    """

    if len(message) < 3:
        return None
    status = message[0]
    if not 0xB0 <= status <= 0xBF:
        return None
    return status & 0x0F, message[1] & 0x7F, message[2] & 0x7F


@dataclass(slots=True)
class _OpenPort:
    transport: str
    index: int
    name: str
    display_name: str
    occurrence: int
    midi: Any


class MidiInputManager:
    """Open MIDI inputs for the selected transport and follow hot-plug events.

    Only the transport selected by the port filter is opened. This prevents
    the same controller from being subscribed through both ALSA and PipeWire
    at the same time, which would create duplicate links and duplicate events.
    """

    def __init__(
        self,
        on_cc: Callable[[str, int, int, int], None] | None = None,
        *,
        on_message: Callable[[str, tuple[int, ...]], None] | None = None,
        port_filter: str | None = None,
    ) -> None:
        if on_cc is None and on_message is None:
            raise ValueError("on_cc or on_message callback is required")
        self._on_cc = on_cc
        self._on_message = on_message
        self._port_filter = port_filter
        self._rtmidi: Any | None = None
        self._probes: dict[str, Any] = {}
        self._opened: dict[tuple[str, str, int], _OpenPort] = {}
        self._lock = threading.RLock()

    def _required_transports(self) -> tuple[str, ...]:
        transport, _ = split_midi_port_name((self._port_filter or "").strip())
        if transport in (TRANSPORT_ALSA, TRANSPORT_PIPEWIRE):
            return (transport,)
        # Unprefixed legacy filters and "all inputs" keep using ALSA so that
        # migrating an existing config never starts opening both transports.
        return (TRANSPORT_ALSA,)

    def start(self) -> None:
        with self._lock:
            if self._rtmidi is not None:
                return
            self._rtmidi = _import_rtmidi()
            probes: dict[str, Any] = {}
            try:
                for transport in self._required_transports():
                    probes[transport] = _create_midi_in(
                        self._rtmidi,
                        transport,
                        name="pw-midi-volume-probe",
                    )
            except Exception as exc:
                for probe in probes.values():
                    _release_midi(probe)
                self._rtmidi = None
                raise MidiUnavailable(
                    f"cannot initialise the MIDI backend: {exc}"
                ) from exc
            self._probes = probes
            try:
                self.scan()
            except Exception:
                self._release_probes()
                self._rtmidi = None
                raise

    def _close_port(self, entry: _OpenPort) -> None:
        try:
            _release_midi(entry.midi)
        except Exception as exc:
            LOG.debug(
                "error while closing MIDI port %s: %s",
                entry.display_name,
                exc,
            )

    def _release_probes(self) -> None:
        probes, self._probes = self._probes, {}
        for probe in probes.values():
            _release_midi(probe)

    def _desired_ports(self) -> dict[tuple[str, str, int], tuple[int, str]]:
        desired: dict[tuple[str, str, int], tuple[int, str]] = {}
        for transport, probe in self._probes.items():
            try:
                raw_ports = probe.get_ports()
            except Exception as exc:
                raise MidiUnavailable(f"cannot enumerate MIDI inputs: {exc}") from exc
            occurrences: dict[str, int] = {}
            for index, name in _port_entries(transport, raw_ports):
                occurrence = occurrences.get(name, 0)
                occurrences[name] = occurrence + 1
                display_name = format_midi_port(transport, name)
                if self._port_filter and not port_matches(
                    self._port_filter, display_name
                ):
                    continue
                desired[(transport, name, occurrence)] = (index, display_name)
        return desired

    def scan(self) -> None:
        """Discover new inputs and drop disconnected ones."""

        with self._lock:
            if not self._probes:
                return
            desired = self._desired_ports()

            for key, entry in list(self._opened.items()):
                target = desired.get(key)
                if target is None or target[0] != entry.index:
                    self._close_port(entry)
                    del self._opened[key]

            assert self._rtmidi is not None
            for key, (index, display_name) in desired.items():
                if key in self._opened:
                    continue
                transport, name, occurrence = key
                midi = None
                try:
                    midi = _create_midi_in(
                        self._rtmidi,
                        transport,
                        name="pw-midi-volume",
                    )
                    midi.ignore_types(sysex=True, timing=True, active_sense=True)
                    midi.set_callback(
                        lambda event, _data=None, port_name=display_name: (
                            self._dispatch(port_name, event)
                        )
                    )
                    midi.open_port(index, name="pw-midi-volume")
                except Exception as exc:
                    if midi is not None:
                        try:
                            _release_midi(midi)
                        except Exception as close_exc:
                            LOG.debug(
                                "cannot close failed MIDI input %s: %s",
                                display_name,
                                close_exc,
                            )
                    LOG.warning(
                        "cannot open MIDI input %s: %s",
                        display_name,
                        exc,
                    )
                    continue

                self._opened[key] = _OpenPort(
                    transport=transport,
                    index=index,
                    name=name,
                    display_name=display_name,
                    occurrence=occurrence,
                    midi=midi,
                )
                LOG.info("listening on MIDI input: %s", display_name)

    def _dispatch(self, port_name: str, event: Any) -> None:
        try:
            if not event:
                return
            message = tuple(event[0])
            if not message:
                return
            if self._on_message is not None:
                self._on_message(port_name, message)
            if self._on_cc is not None:
                parsed = parse_cc(message)
                if parsed is not None:
                    channel, cc, value = parsed
                    self._on_cc(port_name, channel, cc, value)
        except Exception:  # never kill the MIDI callback thread
            LOG.exception("error while handling MIDI message from %s", port_name)

    def close(self) -> None:
        with self._lock:
            for entry in self._opened.values():
                self._close_port(entry)
            self._opened.clear()
            self._release_probes()
            self._rtmidi = None

    @property
    def open_port_names(self) -> list[str]:
        with self._lock:
            return sorted({entry.display_name for entry in self._opened.values()})


class MidiEventStream:
    """Continuously capture MIDI messages for the GUI monitor and MIDI Learn."""

    def __init__(self, port_filter: str | None = None) -> None:
        self._port_filter = port_filter
        self._events: queue.Queue[MidiEvent] = queue.Queue()
        self._manager: MidiInputManager | None = None

    def _on_message(self, port: str, message: tuple[int, ...]) -> None:
        if not port_matches(self._port_filter, port):
            return
        self._events.put(MidiEvent(port=port, message=message, timestamp=time.time()))

    def start(self) -> None:
        if self._manager is not None:
            return
        manager = MidiInputManager(
            on_message=self._on_message, port_filter=self._port_filter
        )
        try:
            manager.start()
        except Exception:
            manager.close()
            raise
        self._manager = manager

    def scan(self) -> None:
        if self._manager is not None:
            self._manager.scan()

    def poll(self) -> MidiEvent | None:
        try:
            return self._events.get_nowait()
        except queue.Empty:
            return None

    @property
    def open_port_names(self) -> list[str]:
        return self._manager.open_port_names if self._manager is not None else []

    def stop(self) -> None:
        manager, self._manager = self._manager, None
        if manager is not None:
            manager.close()

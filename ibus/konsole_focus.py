"""Read Konsole's window activation metadata once per generic Qt input focus."""

from concurrent.futures import ThreadPoolExecutor
import re
import time
from xml.etree import ElementTree

_WORKERS = ThreadPoolExecutor(max_workers=1, thread_name_prefix="smartkey-qt-focus")
_SERVICE = re.compile(r"org\.kde\.konsole(?:-\d+)?")
_WINDOW = re.compile(r"MainWindow_\d+")


def _active_window(connection, cancellable, gio, glib):
    # All requests share one deadline, regardless of the number of open
    # Konsole processes/windows. They never run in IBus's input event loop.
    deadline = time.monotonic() + 0.35

    def call(service, path, interface, method, parameters, reply):
        remaining = int(1000 * (deadline - time.monotonic()))
        if remaining <= 0:
            raise TimeoutError
        return connection.call_sync(
            service, path, interface, method, parameters, glib.VariantType.new(reply),
            gio.DBusCallFlags.NO_AUTO_START, remaining, cancellable,
        ).unpack()[0]

    names = call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                 "org.freedesktop.DBus", "ListNames", None, "(as)")
    for service in filter(_SERVICE.fullmatch, names):
        children = call(service, "/konsole", "org.freedesktop.DBus.Introspectable",
                        "Introspect", None, "(s)")
        for node in ElementTree.fromstring(children).findall("node"):
            name = node.get("name", "")
            if _WINDOW.fullmatch(name) and call(
                service, f"/konsole/{name}", "org.freedesktop.DBus.Properties", "Get",
                glib.Variant("(ss)", ("org.qtproject.Qt.QWidget", "isActiveWindow")), "(v)",
            ):
                return True
    return False


def probe_konsole(callback):
    from gi.repository import Gio, GLib

    cancellable = Gio.Cancellable.new()

    def inspect():
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, cancellable)
            return _active_window(bus, cancellable, Gio, GLib)
        except (GLib.Error, ElementTree.ParseError, TimeoutError):
            return None

    def deliver(future):
        if not future.cancelled():
            def complete():
                if not cancellable.is_cancelled():
                    callback(future.result())
                return False
            GLib.idle_add(complete)

    # Qt can deliver FocusIn before the outgoing MainWindow has processed
    # its deactivation. Query after that handoff, keeping all input literal
    # until then. Cancelling a superseded focus removes its scheduled lookup.
    source = None
    future = None

    def start():
        nonlocal source, future
        source = None
        future = _WORKERS.submit(inspect)
        future.add_done_callback(deliver)
        return False

    source = GLib.timeout_add(125, start)

    def cancel():
        cancellable.cancel()
        if source is not None:
            GLib.source_remove(source)
        if future is not None:
            future.cancel()

    return cancel

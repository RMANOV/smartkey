"""Only Konsole window activation flags are relevant to the legacy Qt probe."""

from types import SimpleNamespace

from ibus.konsole_focus import _active_window


def test_window_identity_without_titles_or_terminal_content():
    window_flags = {"MainWindow_1": False, "MainWindow_2": True}
    queried = []

    class Bus:
        def call_sync(self, service, path, interface, method, params, reply, flags, timeout, cancel):
            assert 0 < timeout <= 350
            if method == "ListNames":
                value = ["org.kde.konsole-test", "org.kde.konsole-123", "org.kde.kwrite-456"]
            elif method == "Introspect":
                assert service == "org.kde.konsole-123" and path == "/konsole"
                value = ('<node><node name="Sessions"/><node name="MainWindow_1"/>'
                         '<node name="MainWindow_2"/></node>')
            else:
                assert service == "org.kde.konsole-123"
                assert interface == "org.freedesktop.DBus.Properties" and method == "Get"
                assert params == ("org.qtproject.Qt.QWidget", "isActiveWindow")
                name = path.removeprefix("/konsole/")
                queried.append(name)
                value = window_flags[name]
            return SimpleNamespace(unpack=lambda: (value,))

    glib = SimpleNamespace(VariantType=SimpleNamespace(new=str), Variant=lambda _, value: value)
    gio = SimpleNamespace(DBusCallFlags=SimpleNamespace(NO_AUTO_START=4))
    assert _active_window(Bus(), None, gio, glib) is True
    assert queried == ["MainWindow_1", "MainWindow_2"]
    window_flags["MainWindow_2"] = False
    assert _active_window(Bus(), None, gio, glib) is False

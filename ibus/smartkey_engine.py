"""SmartKey IBus engine -- ghost text predictions powered by Rust via PyO3.

This module implements the IBus.Engine subclass that drives SmartKey.
All key event logic, ghost text lifecycle, and prediction state live in the
Rust ``MasterLoop``/``InputMethodCore`` stack — this Python layer is a thin
IBus adapter.
"""

from __future__ import annotations

import importlib.metadata
import json
import logging
import os
import time
from json import JSONDecodeError
from pathlib import Path
from weakref import WeakSet

log = logging.getLogger("smartkey")

# ---------------------------------------------------------------------------
# IBus GObject introspection -- may not be installed on all systems.
# ---------------------------------------------------------------------------
try:
    import gi

    gi.require_version("IBus", "1.0")
    from gi.repository import IBus  # type: ignore[attr-defined]

    _HAS_IBUS = True
except (ValueError, ImportError):
    _HAS_IBUS = False

    # Minimal stubs so the file is importable for testing / linting even when
    # IBus is absent.  The engine will never be instantiated in that case.
    class _FakeIBus:  # noqa: N801
        class Engine:
            pass

        class AttrList:
            def __init__(self) -> None:
                pass

        class Text:
            @staticmethod
            def new_from_string(_s: str) -> "_FakeIBus.Text":
                return _FakeIBus.Text()

        class Attribute:
            @staticmethod
            def new(*_a: object) -> "_FakeIBus.Attribute":
                return _FakeIBus.Attribute()

        KEY_Tab = 0xFF09
        KEY_Escape = 0xFF1B
        KEY_Home = 0xFF50
        KEY_Left = 0xFF51
        KEY_Up = 0xFF52
        KEY_Right = 0xFF53
        KEY_Down = 0xFF54
        KEY_Page_Up = 0xFF55
        KEY_Page_Down = 0xFF56
        KEY_End = 0xFF57
        KEY_BackSpace = 0xFF08
        KEY_space = 0x0020
        KEY_Return = 0xFF0D
        KEY_Super_L = 0xFFEB
        KEY_Super_R = 0xFFEC
        ATTR_TYPE_FOREGROUND = 1
        ATTR_TYPE_UNDERLINE = 2
        ATTR_UNDERLINE_SINGLE = 1

    IBus = _FakeIBus  # type: ignore[misc,assignment]


def _ibus_enum_value(
    enum_name: str, member_name: str, legacy_name: str, fallback: int
) -> int:
    """Resolve modern GI enums while retaining compatibility with old IBus."""
    enum_type = getattr(IBus, enum_name, None)
    if enum_type is not None and hasattr(enum_type, member_name):
        return int(getattr(enum_type, member_name))
    legacy = getattr(IBus, legacy_name, None)
    return int(legacy) if legacy is not None else fallback


_ATTR_TYPE_UNDERLINE = _ibus_enum_value(
    "AttrType", "UNDERLINE", "ATTR_TYPE_UNDERLINE", 1
)
_ATTR_TYPE_FOREGROUND = _ibus_enum_value(
    "AttrType", "FOREGROUND", "ATTR_TYPE_FOREGROUND", 2
)
_ATTR_UNDERLINE_SINGLE = _ibus_enum_value(
    "AttrUnderline", "SINGLE", "ATTR_UNDERLINE_SINGLE", 1
)
# Ghost suffix carries a double underline so it is distinguishable from typed
# text by more than colour alone. Space and Tab do opposite things to a visible
# ghost — Tab takes it, Space discards it — and nothing in the preedit signalled
# that a decision was pending. Live trace 2026-08-03/05: 204 Space commits vs 1
# Tab in 37 hours, i.e. the affordance was never discovered.
_ATTR_UNDERLINE_DOUBLE = _ibus_enum_value(
    "AttrUnderline", "DOUBLE", "ATTR_UNDERLINE_DOUBLE", 2
)

# ---------------------------------------------------------------------------
# Sensitive-input policy (IBus content type).
# ---------------------------------------------------------------------------
# IBus.InputPurpose mirrors GtkInputPurpose / the Wayland text-input-v3
# content purposes.  Every purpose this adapter has positively AUDITED as
# ordinary-or-secret is listed here; anything else (a newer enum member, a
# malformed value, an unset value) is treated as sensitive.  The list is
# deliberately explicit rather than read off the live enum: a purpose added by
# a future IBus is one nobody here has classified yet, and guessing "ordinary"
# is exactly the failure mode this policy exists to prevent.
# Verified against the installed IBus typelib: FREE_FORM..DATETIME == 0..13.
_KNOWN_PURPOSES = frozenset(
    _ibus_enum_value("InputPurpose", _name, "INPUT_PURPOSE_" + _name, _fallback)
    for _name, _fallback in (
        ("FREE_FORM", 0),
        ("ALPHA", 1),
        ("DIGITS", 2),
        ("NUMBER", 3),
        ("PHONE", 4),
        ("URL", 5),
        ("EMAIL", 6),
        ("NAME", 7),
        ("PASSWORD", 8),
        ("PIN", 9),
        ("TERMINAL", 10),
        ("DATE", 11),
        ("TIME", 12),
        ("DATETIME", 13),
    )
)
_PURPOSE_PASSWORD = _ibus_enum_value(
    "InputPurpose", "PASSWORD", "INPUT_PURPOSE_PASSWORD", 8
)
_PURPOSE_PIN = _ibus_enum_value("InputPurpose", "PIN", "INPUT_PURPOSE_PIN", 9)
_PURPOSE_TERMINAL = _ibus_enum_value("InputPurpose", "TERMINAL", "INPUT_PURPOSE_TERMINAL", 10)
_SENSITIVE_PURPOSES = frozenset({_PURPOSE_PASSWORD, _PURPOSE_PIN})
# Hints that declare secrecy on their own, with the purpose left at FREE_FORM:
#   PRIVATE      — "do not store this text" (Wayland ``sensitive_data``),
#   HIDDEN_TEXT  — the client renders the text hidden, i.e. a password box.
# Either one is honoured independently of the purpose.
_HINT_PRIVATE = _ibus_enum_value("InputHints", "PRIVATE", "INPUT_HINT_PRIVATE", 1 << 11)
_HINT_HIDDEN_TEXT = _ibus_enum_value(
    "InputHints", "HIDDEN_TEXT", "INPUT_HINT_HIDDEN_TEXT", 1 << 12
)
_SENSITIVE_HINTS = _HINT_PRIVATE | _HINT_HIDDEN_TEXT
_KNOWN_HINT_VALUES = frozenset(
    {0}
    | {
        _ibus_enum_value("InputHints", name, "INPUT_HINT_" + name, 1 << bit)
        for name, bit in (
            ("SPELLCHECK", 0),
            ("NO_SPELLCHECK", 1),
            ("WORD_COMPLETION", 2),
            ("LOWERCASE", 3),
            ("UPPERCASE_CHARS", 4),
            ("UPPERCASE_WORDS", 5),
            ("UPPERCASE_SENTENCES", 6),
            ("INHIBIT_OSK", 7),
            ("VERTICAL_WRITING", 8),
            ("EMOJI", 9),
            ("NO_EMOJI", 10),
            ("PRIVATE", 11),
            ("HIDDEN_TEXT", 12),
            ("LATIN", 13),
            ("MULTILINE", 14),
        )
    }
)
_KNOWN_HINT_MASK = 0
for _known_hint in _KNOWN_HINT_VALUES:
    _KNOWN_HINT_MASK |= _known_hint

# IBus modifier bits used by the phantom-key filter.
_MOD_CONTROL = 1 << 2  # IBus.ModifierType.CONTROL_MASK
_MOD_ALT = 1 << 3  # IBus.ModifierType.MOD1_MASK
_MOD_LEVEL3 = 1 << 7  # MOD5_MASK: AltGr text input, not an editing chord
_MOD_RELEASE = 1 << 30  # IBus.ModifierType.RELEASE_MASK

_MOD_SUPER = (1 << 6) | (1 << 26)  # MOD4_MASK | SUPER_MASK
_CAP_PREEDIT_TEXT = 0x01
_CAP_SURROUNDING_TEXT = 0x20

# Direct delivery: no composing preedit, and delivered text is never revised,
# for clients that cannot report the text around the caret (no
# SURROUNDING_TEXT capability).  That is Chromium and Electron through GTK
# im-ibus (capabilities 9), whose rich web editors (Gmail compose) re-render the
# DOM during composition and turn every preedit state — ghost suffix
# included — into permanent text.  Without surrounding text nothing delivered
# can be verified, so nothing delivered is ever deleted except by the
# operator's own BackSpace.
# Accept gestures go straight to the client in direct delivery: no ghost is
# ever displayed there, so none may be accepted.  Tab, ISO_Left_Tab, Right, Esc.
_DIRECT_PASSTHROUGH_KEYS = frozenset({0xFF09, 0xFE20, 0xFF53, 0xFF1B})
# evdev keycodes that never act on the client's text: modifiers (Ctrl, Shift,
# Alt, CapsLock, Super), NumLock, ScrollLock, Compose/Menu.
_NO_DELIVERY_KEYCODES = frozenset({29, 42, 54, 56, 58, 69, 70, 97, 100, 125, 126, 127})
# The keyval fallback has no reliable hardware code. Only empty callbacks,
# modifier/lock keys, AltGr and Compose/Menu are inert; navigation is not.
_NO_DELIVERY_KEYVALS = frozenset(
    {0, 0xFE03, 0xFF14, 0xFF20, 0xFF67, 0xFF7F, *range(0xFFE1, 0xFFEF)}
)
# Shortcut modifiers (Control, Meta, Alt, Super, Hyper; left and right keyvals).
# A modifier press invalidates refocus eligibility but does not deliver an
# uncertain token. Only the actual chord, if IBus receives it, ends the token.
# Shift and AltGr (ISO_Level3_Shift) are absent: they type text.
_DIRECT_SHORTCUT_MODIFIERS = frozenset(
    {0xFFE3, 0xFFE4, 0xFFE7, 0xFFE8, 0xFFE9, 0xFFEA, 0xFFEB, 0xFFEC, 0xFFED, 0xFFEE}
)
# A word in its hypothesis phase is invisible to the client, and a mouse click
# or a window switch discards it without any keystroke to announce them.  After
# an explicitly configured pause the current reading can be delivered early.
# It is off by default: pausing inside a word must not fix an uncertain script.
# smartkey.json "delivery": {"idle_ms": N}; 0 disables it.
_DIRECT_IDLE_MS_DEFAULT = 0
_DIRECT_IDLE_MS_MIN = 200
_DIRECT_IDLE_MS_MAX = 5000
# Chrome answers a re-rendering editor's DOM change after a commit with
# FocusOut and an immediate FocusIn on the same field, and may create a new
# input context that announces SURROUNDING_TEXT for a moment.  A focus-out this
# soon after a commit waits this long for that focus-in, and a switch to preedit
# while a word is in flight waits this long for the capabilities to come back
# (see _direct_refocus_hold and _direct_mode_switch_held).
_DIRECT_REFOCUS_MS = 50


def _direct_idle_ms_from_config(delivery_cfg: object) -> int:
    """The configured pause before an undelivered word is typed (0 = never)."""
    value = (
        delivery_cfg.get("idle_ms", _DIRECT_IDLE_MS_DEFAULT)
        if isinstance(delivery_cfg, dict)
        else _DIRECT_IDLE_MS_DEFAULT
    )
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return _DIRECT_IDLE_MS_DEFAULT
    if value == 0:
        return 0
    return max(_DIRECT_IDLE_MS_MIN, min(value, _DIRECT_IDLE_MS_MAX))


# Exceptions the hard-stop paths let propagate.  Everything else counts as a
# refusal: pyo3 raises a Rust panic as ``PanicException``, which derives from
# ``BaseException``, so ``except Exception`` would let it escape the cleanup.
_UNCATCHABLE = (KeyboardInterrupt, SystemExit)
# The inert zero-key callback storm always carries this hardware code.
_SPURIOUS_KEYCODE = 240


def _sensitive_until_declared() -> bool:
    """Opt-in strict mode: treat a never-declared content type as sensitive.

    IBus content-purpose callbacks are advisory and adapter-specific — plenty
    of clients never send one at all — so defaulting "never declared" to
    sensitive would disable SmartKey wholesale rather than protect anything.
    Every *declared* ambiguity still fails safe (see
    ``SmartKeyEngine._classify_content_type``); this switch extends the same
    policy to the undeclared case for operators who want the strictest stance.
    """
    return os.environ.get("SMARTKEY_SENSITIVE_UNTIL_DECLARED") == "1"


def _native_engine_commit(fallback: object = None) -> str | None:
    """Describe the loaded native build; use config only for legacy modules."""
    sha = _NATIVE_BUILD_GIT_SHA
    if (
        isinstance(sha, str)
        and len(sha) == 40
        and all(ch in "0123456789abcdef" for ch in sha)
    ):
        if _NATIVE_BUILD_DIRTY is True:
            return f"{sha}+dirty"
        if _NATIVE_BUILD_DIRTY is None:
            return f"{sha}+dirty-unknown"
        return sha
    if _NATIVE_HAS_BUILD_PROVENANCE:
        return None
    return fallback if isinstance(fallback, str) else None


# ---------------------------------------------------------------------------
# Rust prediction engine via PyO3.
# ---------------------------------------------------------------------------
def _installed_native_version(fallback: str) -> str:
    """Best available distribution version for legacy or absent extensions."""
    try:
        return importlib.metadata.version("smartkey-py")
    except importlib.metadata.PackageNotFoundError:
        return fallback


def _loaded_native_version(native_module: object) -> str:
    """Prefer an embedded version; consult dist-info only for a loaded legacy module."""
    version = getattr(native_module, "__version__", None)
    if isinstance(version, str) and version:
        return version
    return _installed_native_version("unknown")


try:
    # Keep the core import independent from optional protocol helpers.  A
    # smartkey_py may predate ffi_decode_* or process_keycode and still provide
    # the ordinary keyval path. Engine startup separately requires the external
    # rewrite capability API before loading any personal profile or corpus.
    import smartkey_py as _native_module  # type: ignore[import-untyped]
    from smartkey_py import PyInputMethodCore  # type: ignore[import-untyped]

    _NATIVE_VERSION = _loaded_native_version(_native_module)
    _NATIVE_HAS_BUILD_PROVENANCE = hasattr(
        _native_module, "__build_git_sha__"
    ) or hasattr(_native_module, "__build_dirty__")
    _NATIVE_BUILD_GIT_SHA = getattr(_native_module, "__build_git_sha__", "unknown")
    _NATIVE_BUILD_DIRTY = getattr(_native_module, "__build_dirty__", None)
    _HAS_CORE = True
except ImportError:
    _HAS_CORE = False
    _NATIVE_VERSION = "unavailable"
    _NATIVE_HAS_BUILD_PROVENANCE = False
    _NATIVE_BUILD_GIT_SHA = "unknown"
    _NATIVE_BUILD_DIRTY = None

    class PyInputMethodCore:  # type: ignore[no-redef]
        """Stub when the native extension is not available."""

        def __init__(self, _config_json: str | None = None) -> None:
            return None

        def load_word(self, _word: str, _freq: int) -> None:
            return None

        def load_bigram(self, _ctx: str, _word: str, _count: int) -> None:
            return None

        def load_trigram(self, _w1: str, _w2: str, _word: str, _count: int) -> None:
            return None

        def load_corpus_file(self, _path: str) -> None:
            return None

        def handle_key(self, _keyval: int, _modifiers: int) -> list[tuple[str, str]]:
            return [("forward", "")]

        def process_keycode(
            self, _keycode: int, _modifiers: int
        ) -> list[tuple[str, str]]:
            return [("forward", "")]

        def focus_lost(self) -> list[tuple[str, str]]:
            return []

        def focus_gained(self) -> None:
            return None

        def set_surrounding_text(
            self, _text: str | None, _cursor_pos: int | None
        ) -> None:
            return None

        def reset(self) -> list[tuple[str, str]]:
            return []

        def save_personal(self) -> None:
            return None

        def load_personal(self) -> None:
            return None

        def export_personal(self, _path: str) -> None:
            return None

        def import_personal(self, _path: str) -> None:
            return None

        def predictions(self) -> list[tuple[str, float, float]]:
            return []


def _decode_replace_payload_fallback(payload: str) -> tuple[int, str] | None:
    """Decode the Rust ReplaceWord wire format without the optional FFI shim."""
    if not isinstance(payload, str) or "\x1f" not in payload:
        return None
    length_text, text = payload.split("\x1f", 1)
    if not length_text or not length_text.isascii() or not length_text.isdigit():
        return None
    return int(length_text), text


def _decode_composing_payload_fallback(payload: str) -> tuple[str, str] | None:
    """Decode the Rust ShowComposing wire format without the optional FFI shim."""
    if not isinstance(payload, str) or "\x00" not in payload:
        return None
    return tuple(payload.split("\x00", 1))  # type: ignore[return-value]


if _HAS_CORE:
    try:
        from smartkey_py import (  # type: ignore[import-untyped]
            ffi_decode_composing_payload,
            ffi_decode_replace_payload,
        )
    except ImportError:
        ffi_decode_replace_payload = _decode_replace_payload_fallback
        ffi_decode_composing_payload = _decode_composing_payload_fallback
else:
    ffi_decode_replace_payload = _decode_replace_payload_fallback
    ffi_decode_composing_payload = _decode_composing_payload_fallback


# ---------------------------------------------------------------------------
# Paths & defaults.
# ---------------------------------------------------------------------------
def _open_private_text_log(path: str | Path):
    """Open an append-only text sink with repaired 0700/0600 permissions."""
    log_path = Path(path)
    log_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    log_path.parent.chmod(0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(log_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "a", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def _prepare_private_log_path(path: str | Path) -> Path:
    """Create/repair a private log path for logging.FileHandler."""
    log_path = Path(path)
    handle = _open_private_text_log(log_path)
    handle.close()
    return log_path


# Legacy content logs (predictions.log / replay.jsonl) carry verbatim words,
# so they are gated on the CONTENT level only: SMARTKEY_DEBUG=1 now means
# "structural keystroke trace, no content" (see smartkey_debug.py).
_DEBUG = os.environ.get("SMARTKEY_DEBUG") == "full"
_PRED_LOG = None
_REPLAY_LOG = None
if _DEBUG:
    _log_dir = Path(
        os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))
    ) / "smartkey"
    # Block-buffered: the OS flushes off the hot path (no per-write flush).
    _PRED_LOG = _open_private_text_log(_log_dir / "predictions.log")
    _REPLAY_LOG = _open_private_text_log(_log_dir / "replay.jsonl")

# Keystroke diagnostic trace (spec 2026-07-12).  Import must never take the
# engine down; a missing module simply means tracing stays off.
try:
    from smartkey_debug import LEVEL_FULL, KeystrokeTrace, lang_class
except ImportError:  # engine imported from a different sys.path root
    try:
        from ibus.smartkey_debug import (  # type: ignore
            LEVEL_FULL,
            KeystrokeTrace,
            lang_class,
        )
    except ImportError:
        KeystrokeTrace = None  # type: ignore[assignment,misc]
        LEVEL_FULL = 2

        def lang_class(_text: object) -> str:  # type: ignore[misc]
            return "empty"

_CONFIG_DIR = (
    Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "smartkey"
)
_CONFIG_FILE = _CONFIG_DIR / "smartkey.json"
_CORPUS_FILE = _CONFIG_DIR / "corpus.json"

# Fallback corpus directory: repo root / corpus/ (sibling of ibus/).
# An explicit _CORPUS_DIR env var overrides both _CONFIG_DIR and the repo path.
_REPO_DIR = Path(__file__).resolve().parent.parent
_REPO_CORPUS_DIR = _REPO_DIR / "corpus"


def _load_json(path: Path, default: dict | list | None = None) -> dict | list | None:
    """Return parsed JSON from *path*, or *default* on any error."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (UnicodeDecodeError, JSONDecodeError) as exc:
        log.warning("smartkey: invalid JSON in %s (%s) — using defaults", path, exc)
        return default
    except OSError as exc:
        log.warning("smartkey: cannot read %s (%s) — using defaults", path, exc)
        return default


# ===========================================================================
# SmartKeyEngine -- the IBus.Engine subclass.
# ===========================================================================
class SmartKeyEngine(IBus.Engine):  # type: ignore[misc]
    """IBus engine that displays ghost-text predictions from SmartKey.

    All key event logic lives in the Rust ``InputMethodCore``. This class
    only translates ``Action`` tuples returned from Rust into IBus API calls.
    """

    __gtype_name__ = "SmartKeyEngine"

    # IBus can create multiple engine objects while one daemon owns the user's
    # input mode. Only the focused engine should update the panel.
    _instances: WeakSet = WeakSet()
    _literal_preference = False
    _literal_english = False
    _literal_property_key = "smartkey-literal-english"

    # -----------------------------------------------------------------------
    # Lifecycle.
    # -----------------------------------------------------------------------
    def __init__(self, **props) -> None:
        if _HAS_IBUS:
            props["active_surrounding_text"] = True
            if IBus.Engine.find_property("has-focus-id") is not None:
                props["has_focus_id"] = True
            super().__init__(**props)
        else:
            super().__init__()

        if not _HAS_CORE:
            raise RuntimeError(
                "smartkey_py native extension is unavailable; SmartKey cannot start"
            )

        # Load user config — Rust core handles defaults, we only pass overrides.
        user_cfg = _load_json(_CONFIG_FILE)
        config_json = json.dumps(user_cfg) if isinstance(user_cfg, dict) else None

        # Create the Rust core with config.
        self._core = PyInputMethodCore(config_json)

        # Client capabilities have not arrived yet. Do not let Core mutate or
        # learn a correction that this client cannot safely deliver. This API
        # is mandatory: silently accepting an older native module keeps its
        # permissive default and defeats the delivery guard.
        try:
            set_rewrite = getattr(self._core, "set_external_rewrite_supported", None)
            if not callable(set_rewrite):
                raise TypeError("missing external rewrite capability API")
            set_rewrite(False)
        except Exception as exc:
            raise RuntimeError(
                "smartkey_py native extension cannot enforce external rewrite "
                "delivery; rebuild the native module before starting SmartKey"
            ) from exc

        if not callable(getattr(self._core, "flush_preedit_for_layout", None)):
            raise RuntimeError(
                "smartkey_py native extension cannot enforce layout handoff; "
                "rebuild the native module before starting SmartKey"
            )

        if not all(callable(getattr(self._core, api, None)) for api in (
            "handoff_preedit_for_native_completion", "reconcile_native_completion_word",
            "native_completion_owned",
        )):
            raise RuntimeError(
                "smartkey_py native extension cannot enforce native completion handoff; "
                "rebuild the native module before starting SmartKey"
            )

        # Until the client declares its capabilities there is no attested
        # completion display. A hidden suffix must not be accepted or learned.
        try:
            set_display = getattr(self._core, "set_completion_display_supported", None)
            if not callable(set_display):
                raise TypeError("missing completion display capability API")
            set_display(False)
        except Exception as exc:
            raise RuntimeError(
                "smartkey_py native extension cannot enforce completion display "
                "delivery; rebuild the native module before starting SmartKey"
            ) from exc

        # Direct mode cannot apply composing-word replacements either. The
        # core must suppress those corrections before learning their result.
        try:
            set_composing = getattr(self._core, "set_composing_rewrite_supported", None)
            if not callable(set_composing):
                raise TypeError("missing composing rewrite capability API")
            set_composing(False)
        except Exception as exc:
            raise RuntimeError(
                "smartkey_py native extension cannot enforce composing rewrite "
                "delivery; rebuild the native module before starting SmartKey"
            ) from exc

        # KDE's explicit BG layout is ordinary keyboard input. Its metadata
        # observer never changes an engine, layout, or client text.
        self._kde_layout = None
        self._manual_layout_passthrough = False
        self._init_kde_layout_observer()

        # Load personal profile (learned words from previous sessions).
        try:
            self._core.load_personal()
        except FileNotFoundError:
            log.debug("smartkey: no personal profile loaded (first run?)")
        except OSError:
            log.warning("smartkey: failed to load personal profile", exc_info=True)

        # Debounce timer for auto-save on focus-out (60s cooldown).
        self._last_save: float = 0.0

        # IBus client capabilities (set by do_set_capabilities callback).
        self._caps: int = 0
        # Direct delivery state (see _execute_actions_direct).  The mode is
        # chosen per focused client; "off" in smartkey.json disables it.
        delivery_cfg = user_cfg.get("delivery") if isinstance(user_cfg, dict) else None
        self._delivery_mode = (
            delivery_cfg.get("mode", "auto") if isinstance(delivery_cfg, dict) else "auto"
        )
        self._direct_delivery = False
        self._direct_word = ""
        self._direct_pending = ""
        self._direct_ghost = ""
        self._direct_key_active = False
        self._direct_key_press = False
        self._direct_key_backspace = False
        self._direct_key_inert = False
        self._direct_key_semantic_char = False
        self._direct_emitted = 0
        # Typing after a pause (see _direct_idle_fire): a one-shot GLib timer.
        self._direct_idle_ms = _direct_idle_ms_from_config(delivery_cfg)
        self._direct_idle_source: int | None = None
        self._direct_clock = time.monotonic
        self._direct_commit_at: float | None = None
        self._direct_refocus_source: int | None = None
        self._direct_idle_schedule = None
        self._direct_idle_unschedule = None
        if _HAS_IBUS:
            try:
                from gi.repository import GLib  # noqa: PLC0415

                def schedule(ms: int, callback: object) -> int:
                    # Below D-Bus dispatch: a reset, focus-out or focus-in that
                    # is already queued always runs before a due timer.
                    return GLib.timeout_add(ms, callback, priority=GLib.PRIORITY_LOW)

                self._direct_idle_schedule = schedule
                self._direct_idle_unschedule = GLib.source_remove
            except ImportError:
                pass
        self._caps_known = False
        self._language_choice_offer: dict[str, object] | None = None
        self._language_choice_selected: int | None = None
        self._language_choice_supported = False
        self._language_choice_route_available = False

        # Sensitive-input state (see do_set_content_type).  ``_content_type_key``
        # is the decision-relevant projection of the last declared content type
        # so that a hints change we do not act on is not mistaken for a field
        # switch.  ``_declared_ordinary`` records whether the latest declaration
        # itself was ordinary; while the hard stop is still armed it marks the
        # release as owed (see do_process_key_event).
        self._sensitive: bool = _sensitive_until_declared()
        self._content_type_key: tuple[int, int] | None = None
        self._declared_ordinary: bool = False
        self._reset_refusals: int = 0
        self._keys_since_content_type: int = 0
        self._undeclared_bypass_logged: bool = False

        # Phantom keycode-240 storm bookkeeping (see _note_spurious_zero_key).
        self._spurious_zero_key_count: int = 0
        self._spurious_zero_key_logged: float = 0.0

        # Preedit lifecycle tracking.  Ghost-only and full-word composing
        # preedits need different commit ordering in browser/Qt clients.
        self._preedit_active: bool = False
        self._preedit_mode: str | None = None
        self._surrounding_text: str | None = None
        self._surrounding_cursor_pos: int | None = None
        self._surrounding_anchor_pos: int | None = None
        self._surrounding_report_generation = 0
        self._native_report_barrier: int | None = None
        self._session_id = f"{int(time.time() * 1000)}-{os.getpid()}"
        self._prediction_seq = 0
        self._active_prediction: dict[str, object] | None = None

        # Keystroke diagnostic trace (off unless SMARTKEY_DEBUG / marker file).
        # Buffer flushes are deferred through GLib.idle_add so they run after
        # the key event completes — never inside the hot path.
        scheduler = None
        if _HAS_IBUS:
            try:
                from gi.repository import GLib  # noqa: PLC0415

                scheduler = GLib.idle_add
            except ImportError:
                scheduler = None
        self._trace = (
            KeystrokeTrace(schedule_flush=scheduler)
            if KeystrokeTrace is not None
            else None
        )
        # Last composing prefix shown to the user — the accept event compares
        # it (typed_lang) against what actually got committed (committed_lang).
        self._last_composing_typed: str = ""

        # Load corpus.
        self._o1_corpus_loaded: list[str] = []
        self._load_corpus()

        # Optional passive calibration tap. It is dark by default and any
        # initialization failure leaves the input path untouched.
        self._o1 = None
        o1_cfg = user_cfg.get("o1_shim") if isinstance(user_cfg, dict) else None
        if (
            isinstance(o1_cfg, dict)
            and o1_cfg.get("enabled")
            and bool(self._o1_corpus_loaded)
            and callable(getattr(self._core, "o1_snapshot", None))
        ):
            try:
                from .o1_shim import O1Collector  # noqa: PLC0415

                self._o1 = O1Collector(
                    self._core,
                    o1_cfg,
                    self._o1_corpus_loaded,
                    _native_engine_commit(o1_cfg.get("engine_commit")),
                )
            except Exception:  # noqa: BLE001 -- optional tap must fail isolated
                log.exception("smartkey: calibration collector init failed")
                self._o1 = None

        self._literal_english = SmartKeyEngine._literal_preference
        self._instances.add(self)
        self._has_session_bus = _HAS_IBUS
        self._focus_path = None
        self._cancel_konsole_probe = None

    # -----------------------------------------------------------------------
    # Corpus loading.
    # -----------------------------------------------------------------------
    def _load_corpus(self) -> None:
        """Populate the engine with n-gram data from corpus files.

        Search order (first non-empty set of files wins for corpus_*.json/bin):
        1. ``$_CORPUS_DIR`` environment variable override (explicit path).
        2. ``_CONFIG_DIR`` (~/.config/smartkey/) — user config takes precedence.
        3. ``_REPO_CORPUS_DIR`` — repo's corpus/ directory next to ibus/.
        The legacy single-file ``corpus.json`` in _CONFIG_DIR is always appended
        if present, regardless of which directory supplied the sharded files.
        """
        corpus_files: list[Path] = []

        # Determine which directories to scan, in priority order.
        env_override = os.environ.get("SMARTKEY_CORPUS_DIR")
        search_dirs: list[Path] = []
        if env_override:
            search_dirs.append(Path(env_override).expanduser())
        search_dirs.extend([_CONFIG_DIR, _REPO_CORPUS_DIR])

        for search_dir in search_dirs:
            json_files = sorted(search_dir.glob("corpus_*.json"))
            if not json_files:
                # Also check for pre-compiled .bin shards.
                bin_files = sorted(search_dir.glob("corpus_*.bin"))
                if bin_files:
                    corpus_files.extend(bin_files)
                    break
                continue
            corpus_files.extend(json_files)
            # Add .bin files only if no matching .json exists (Rust auto-caches
            # .json → .bin, so loading both would double all n-gram counts).
            json_stems = {p.stem for p in json_files}
            corpus_files.extend(
                p
                for p in sorted(search_dir.glob("corpus_*.bin"))
                if p.stem not in json_stems
            )
            break  # found files — stop searching further dirs

        if _CORPUS_FILE.is_file():
            corpus_files.append(_CORPUS_FILE)

        if not corpus_files:
            log.warning(
                "smartkey: no corpus files found in %s or %s",
                _CONFIG_DIR,
                _REPO_CORPUS_DIR,
            )
            return

        log.info(
            "smartkey: loading %d corpus file(s) from %s",
            len(corpus_files),
            corpus_files[0].parent,
        )
        loaded_count = 0
        for path in corpus_files:
            try:
                self._core.load_corpus_file(str(path))
                loaded_count += 1
                self._o1_corpus_loaded.append(str(path))
            except (OSError, ValueError):
                log.warning("Failed to load corpus %s", path, exc_info=True)

        if loaded_count == 0 and corpus_files:
            log.error(
                "smartkey: ALL %d corpus files failed to load — "
                "predictions will be empty until corpus is available",
                len(corpus_files),
            )

    @staticmethod
    def _decode_surrounding_text(text_obj: object | None) -> str | None:
        if text_obj is None:
            return None
        if hasattr(text_obj, "get_text"):
            try:
                decoded = text_obj.get_text()
            except TypeError:
                decoded = None
            if isinstance(decoded, str):
                return decoded
        if isinstance(text_obj, str):
            return text_obj
        return None

    def _sync_surrounding_text(
        self, text: str | None, cursor_pos: int | None, anchor_pos: int | None = None,
    ) -> None:
        self._surrounding_text = text
        self._surrounding_cursor_pos = (
            cursor_pos if cursor_pos is not None and cursor_pos >= 0 else None
        )
        self._surrounding_anchor_pos = (
            anchor_pos if anchor_pos is not None and anchor_pos >= 0 else None
        )
        self._core.set_surrounding_text(
            self._surrounding_text, self._surrounding_cursor_pos
        )

    def _refresh_surrounding_text(self) -> None:
        if not _HAS_IBUS or not hasattr(self, "get_surrounding_text"):
            return
        try:
            surrounding = self.get_surrounding_text()
        except TypeError:
            return
        except Exception:
            log.debug("smartkey: failed to refresh surrounding text", exc_info=True)
            return

        if (getattr(self, "_awaiting_fresh_surrounding", False)
                or getattr(self, "_native_report_barrier", None) is not None):
            # A focus/protection boundary also invalidates the previous cache.
            # The getter requests an update but can return the previous cache.
            # Only a callback may update this native-owned token's report.
            return

        text_obj: object | None = None
        cursor_pos: int | None = None
        anchor_pos: int | None = None
        if isinstance(surrounding, tuple):
            if surrounding:
                text_obj = surrounding[0]
            if len(surrounding) >= 2 and isinstance(surrounding[1], int):
                cursor_pos = surrounding[1]
            if len(surrounding) >= 3 and isinstance(surrounding[2], int):
                anchor_pos = surrounding[2]
        else:
            text_obj = surrounding

        self._sync_surrounding_text(
            self._decode_surrounding_text(text_obj),
            cursor_pos,
            anchor_pos,
        )

    def _clear_native_report_wait(self, *, lifecycle: bool = False) -> None:
        self._native_report_barrier = None
        if lifecycle:
            self._surrounding_report_generation = 0

    def _waiting_for_native_report(self) -> bool:
        barrier = getattr(self, "_native_report_barrier", None)
        return bool(
            barrier is not None
            and getattr(self, "_surrounding_report_generation", 0) <= barrier
        )

    def _prepare_native_delivery(
        self, actions: list[tuple[str, str]], owned_before: bool | None,
        word_before: str,
    ) -> None:
        if self._core_native_completion_owned() is not True:
            self._clear_native_report_wait()
        elif owned_before is True and (
            any(kind in ("commit", "replace") for kind, _text in actions)
            or self._core_current_word() != word_before
        ):
            # Capture before dispatch: delivery can synchronously echo a report.
            self._native_report_barrier = getattr(self, "_surrounding_report_generation", 0)

    def _log_replay_event(self, event: str, **payload: object) -> None:
        if not _REPLAY_LOG:
            return
        record = {
            "ts": time.time(),
            "session": self._session_id,
            "event": event,
        }
        record.update(
            {key: value for key, value in payload.items() if value is not None}
        )
        _REPLAY_LOG.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _track_prediction_shown(self, ghost: str) -> None:
        preds = self._core.predictions()
        if not ghost or not preds:
            self._active_prediction = None
            return

        top_word, top_score, top_confidence = preds[0]
        self._prediction_seq += 1
        self._active_prediction = {
            "prediction_id": self._prediction_seq,
            "word": top_word,
            "ghost": ghost,
            "prefix": self._core_current_word(),
            "score": top_score,
            "confidence": top_confidence,
        }
        self._log_replay_event(
            "shown",
            prediction_id=self._prediction_seq,
            word=top_word,
            ghost=ghost,
            score=round(top_score, 6),
            confidence=round(top_confidence, 6),
        )

    @staticmethod
    def _is_navigation_key(keyval: int) -> bool:
        return keyval in {
            IBus.KEY_Left,
            IBus.KEY_Up,
            IBus.KEY_Down,
            IBus.KEY_Home,
            IBus.KEY_End,
            IBus.KEY_Page_Up,
            IBus.KEY_Page_Down,
        }

    @staticmethod
    def _is_printable_keyval(keyval: int) -> bool:
        if keyval in (IBus.KEY_space, IBus.KEY_Return):
            return True
        if 0x21 <= keyval <= 0x7E:
            return True
        if _HAS_IBUS and hasattr(IBus, "keyval_to_unicode"):
            uni = IBus.keyval_to_unicode(keyval)
            if uni and uni != "\0":
                return uni.isprintable()
        if 0x80 <= keyval <= 0xEFFF:
            try:
                return chr(keyval).isprintable()
            except (ValueError, OverflowError):
                return False
        if 0x01000000 <= keyval <= 0x0110FFFF:
            try:
                return chr(keyval & 0x00FFFFFF).isprintable()
            except (ValueError, OverflowError):
                return False
        return False

    @staticmethod
    def _keyval_to_char(keyval: int) -> str:
        if 0x21 <= keyval <= 0x7E:
            return chr(keyval)
        if _HAS_IBUS and hasattr(IBus, "keyval_to_unicode"):
            uni = IBus.keyval_to_unicode(keyval)
            if uni and uni != "\0":
                return uni
        if 0x80 <= keyval <= 0xEFFF:
            try:
                return chr(keyval)
            except (ValueError, OverflowError):
                return ""
        if 0x01000000 <= keyval <= 0x0110FFFF:
            try:
                return chr(keyval & 0x00FFFFFF)
            except (ValueError, OverflowError):
                return ""
        return ""

    @classmethod
    def _is_punctuation_boundary(cls, keyval: int) -> bool:
        ch = cls._keyval_to_char(keyval)
        return (
            len(ch) == 1
            and ch.isprintable()
            and not ch.isalnum()
            and not ch.isspace()
        )

    def _should_log_reject(self, keyval: int, key_release: bool) -> bool:
        if key_release or keyval in (IBus.KEY_Tab, IBus.KEY_Right):
            return False
        if keyval in (IBus.KEY_Escape, IBus.KEY_BackSpace):
            return True
        if self._is_navigation_key(keyval):
            return True
        return self._is_printable_keyval(keyval)

    # A deliberate chord (CTRL/ALT) or a key RELEASE must never be swallowed
    # by the phantom filter, however inert the event looks.
    _REAL_KEY_GUARD_MASK = _MOD_CONTROL | _MOD_ALT | _MOD_RELEASE

    @classmethod
    def _is_spurious_zero_key_event(cls, keyval: int, keycode: int, state: int) -> bool:
        """Recognize the inert IBus/GTK zero-key callback storm.

        Fedora/GTK can emit a ~25 Hz burst of ``keyval=0, keycode=240``
        callbacks while a preedit is active.  They carry no key symbol at all,
        so forwarding them can starve real browser key events.

        The identifying signature is ``keyval == 0 and keycode == 240`` on a
        PRESS.  The modifier mask is incidental — NumLock, CapsLock, Shift, a
        held mouse button and Super all ride along — so it is masked out of
        the decision rather than compared.  The previous ``state in (16, 272)``
        equality let every other combination through: across the recorded
        traces 10 180 events matched and 63 leaked (mods 18, 19, 1040 and
        67108947), each forwarded with an empty outcome.  Only a genuine
        CTRL/ALT chord or a release event is excluded here, so no real key can
        be consumed by this predicate.
        """
        if keyval != 0 or keycode != _SPURIOUS_KEYCODE:
            return False
        return not state & cls._REAL_KEY_GUARD_MASK

    # Log at most one phantom-storm line per interval: a 25 Hz storm should
    # show up in the log without becoming the log.
    _SPURIOUS_LOG_INTERVAL = 60.0

    def _note_spurious_zero_key(self) -> None:
        """Count a consumed phantom event; report the running total, rate-limited."""
        count = getattr(self, "_spurious_zero_key_count", 0) + 1
        self._spurious_zero_key_count = count
        now = time.monotonic()
        if now - getattr(self, "_spurious_zero_key_logged", 0.0) >= (
            self._SPURIOUS_LOG_INTERVAL
        ):
            self._spurious_zero_key_logged = now
            log.debug("smartkey: consumed %d phantom keycode-240 event(s)", count)

    def _clear_active_prediction_if(self, prediction_id: int) -> None:
        if (
            self._active_prediction
            and self._active_prediction.get("prediction_id") == prediction_id
        ):
            self._active_prediction = None

    @staticmethod
    def _prediction_accept_reason(
        keyval: int,
        key_release: bool,
        actions: list[tuple[str, str]],
    ) -> str | None:
        """Classify a terminal prediction-accept batch.

        A non-dual partial Right emits ``commit + ghost`` and is not terminal.
        A final/fallback Right emits a full-word commit without any continuing
        preedit or forwarded cursor movement; that has the same acceptance
        meaning as Tab even though its action payload differs.
        """
        if key_release:
            return None
        action_types = {action_type for action_type, _ in actions}
        if "commit" not in action_types:
            return None
        if keyval == IBus.KEY_Tab:
            return "tab"
        if keyval == IBus.KEY_Right and not action_types.intersection(
            {"ghost", "composing", "forward"}
        ):
            return "right"
        # Opt-in Space-accept (2026-08-22): the core signals an eligible
        # acceptance with ONE commit that already carries the delimiter and no
        # forwarded key.  A literal Space always forwards, so it never matches.
        if (
            keyval == IBus.KEY_space
            and "forward" not in action_types
            and any(
                action_type == "commit" and payload.endswith(" ")
                for action_type, payload in actions
            )
        ):
            return "space"
        return None

    def _finalize_prediction_outcome(
        self,
        keyval: int,
        key_release: bool,
        actions: list[tuple[str, str]],
        pending_prediction: dict[str, object] | None,
    ) -> None:
        if not pending_prediction:
            return

        word_state_available, post_word = self._core_word_state()
        if word_state_available and post_word is None:
            # Retire an unclassifiable interaction without inventing an
            # outcome or leaking its prediction into the next word.
            self._clear_active_prediction_if(int(pending_prediction["prediction_id"]))
            return
        continuing_word = word_state_available and bool(post_word)
        prediction_id = int(pending_prediction["prediction_id"])
        action_types = {action_type for action_type, _ in actions}
        # Space/Return commits are the TYPED word, never an acceptance — they
        # fall through to rejection bookkeeping (reason="word_boundary").
        # Tab accepts the full completion; final Right does too after its prior
        # one-character steps have exhausted the ghost.  The old
        # "space_autocommit" reason died with the aggressive path; a Space
        # ``replace`` now only means a post-commit caps/translit correction.
        accept_reason = self._prediction_accept_reason(keyval, key_release, actions)
        if continuing_word:
            accept_reason = None

        if accept_reason is not None:
            self._log_replay_event(
                "accepted",
                prediction_id=prediction_id,
                word=pending_prediction.get("word"),
                ghost=pending_prediction.get("ghost"),
                confidence=pending_prediction.get("confidence"),
                reason=accept_reason,
            )
            self._clear_active_prediction_if(prediction_id)
            return

        if not self._should_log_reject(keyval, key_release):
            return

        if keyval == IBus.KEY_Escape:
            reason = "escape"
        elif self._is_navigation_key(keyval):
            reason = "navigation"
        elif keyval == IBus.KEY_BackSpace:
            reason = "backspace"
        elif not continuing_word and (
            keyval in (IBus.KEY_space, IBus.KEY_Return)
            or self._is_punctuation_boundary(keyval)
            or ("commit" in action_types and "forward" in action_types)
        ):
            reason = "word_boundary"
        else:
            reason = "continued_typing"

        typed_through = reason in ("continued_typing", "word_boundary")
        genuine = typed_through and self._is_genuine_ghost_rejection(
            reason, pending_prediction
        )
        manual_completion = typed_through and not genuine
        self._log_replay_event(
            "completed" if manual_completion else "rejected",
            prediction_id=prediction_id,
            word=pending_prediction.get("word"),
            ghost=pending_prediction.get("ghost"),
            confidence=pending_prediction.get("confidence"),
            reason="completed_manually" if manual_completion else reason,
        )
        if genuine:
            self._feed_rejection_memory(pending_prediction)
        self._clear_active_prediction_if(prediction_id)

    def _o1_notify(
        self,
        keyval: int,
        key_release: bool,
        actions: list[tuple[str, str]],
        pending_prediction: dict[str, object] | None,
        pre_key_word: str,
        *,
        native_owned_before: bool | None = False,
    ) -> None:
        """Feed exactly one committed word to the optional passive tap."""
        collector = getattr(self, "_o1", None)
        if collector is None or key_release:
            return
        word_state_available, post_word = self._core_word_state()
        if native_owned_before is not False:
            # The client chooses the final word after this key is forwarded.
            # An emptied prefix is abandonment, not an observed word commit.
            if word_state_available and post_word == "":
                collector.on_abandon()
            return
        if word_state_available and post_word != "":
            # A delivered BG letter may carry a punctuation-looking EN keyval.
            # A failed query also cannot attest a word boundary.
            return
        committed = any(action_type == "commit" for action_type, _ in actions)
        accept_reason = self._prediction_accept_reason(keyval, key_release, actions)
        if accept_reason is not None:
            word = str((pending_prediction or {}).get("word") or "")
            if not word and accept_reason == "space":
                # No tracked prediction (e.g. shown-tracking missed the ghost):
                # the accepted word is the commit payload minus its delimiter.
                word = "".join(
                    payload for action_type, payload in actions if action_type == "commit"
                ).rstrip(" ")
        else:
            if not committed and not (word_state_available and pre_key_word):
                return
            word = pre_key_word
        if word:
            collector.on_word_commit(word)

    def _core_word_state(self) -> tuple[bool, str | None]:
        """Return getter capability and known word; None means query failure."""
        getter = getattr(self._core, "current_word", None)
        if not callable(getter):
            # Legacy cores/fakes retain their action-based compatibility path.
            return False, None
        try:
            word = getter()
        except Exception:  # noqa: BLE001 -- diagnostics must never break input
            return True, None
        if not isinstance(word, str):
            return True, None
        return True, word

    def _core_current_word(self) -> str:
        _available, word = self._core_word_state()
        return word or ""

    def _core_native_completion_owned(self) -> bool | None:
        getter = getattr(self._core, "native_completion_owned", None)
        if not callable(getter):
            return False  # Legacy/fallback Core without native ownership.
        try:
            owned = getter()
        except Exception:  # noqa: BLE001 -- an unknown outcome cannot be learned
            return None
        return owned if type(owned) is bool else None

    def _is_genuine_ghost_rejection(
        self,
        reason: str,
        pending_prediction: dict[str, object],
    ) -> bool:
        completion = str(pending_prediction.get("word") or "")
        if not completion:
            return False
        if reason == "continued_typing":
            live_prefix = self._core_current_word()
            return bool(live_prefix) and not completion.casefold().startswith(
                live_prefix.casefold()
            )
        if reason == "word_boundary":
            committed = str(pending_prediction.get("pre_key_word") or "")
            return not (
                committed and committed.casefold() == completion.casefold()
            )
        return False

    def _feed_rejection_memory(
        self, pending_prediction: dict[str, object]
    ) -> None:
        recorder = getattr(self._core, "record_ghost_rejection", None)
        if not callable(recorder):
            return
        prefix = str(pending_prediction.get("prefix") or "")
        completion = str(pending_prediction.get("word") or "")
        if not prefix or not completion:
            return
        try:
            recorder(prefix, completion)
        except Exception:  # noqa: BLE001 -- feedback must never break input
            log.debug("smartkey: record_ghost_rejection failed", exc_info=True)

    # -----------------------------------------------------------------------
    # Keystroke diagnostic trace (spec 2026-07-12).
    # -----------------------------------------------------------------------
    _KEYNAMES = {
        0xFF09: "Tab",
        0xFF1B: "Escape",
        0xFF08: "BackSpace",
        0x0020: "space",
        0xFF0D: "Return",
        0xFF51: "Left",
        0xFF53: "Right",
        0xFF52: "Up",
        0xFF54: "Down",
    }

    @classmethod
    def _keyname(cls, keyval: int) -> str:
        name = cls._KEYNAMES.get(keyval)
        if name is not None:
            return name
        if 0x21 <= keyval <= 0x7E or 0x80 <= keyval <= 0x2FFFF:
            try:
                return chr(keyval)
            except ValueError:
                pass
        return hex(keyval)

    def _trace_key_result(
        self,
        keyval: int,
        key_release: bool,
        actions: list[tuple[str, str]],
        result: bool,
        *,
        delivery_only: bool = False,
    ) -> None:
        """Record the core verdict, dispatched actions, accept and outcome
        for the current keystroke.  No-op unless tracing is enabled."""
        trace = getattr(self, "_trace", None)
        if trace is None or not trace.enabled:
            return

        dual_present = locked = hypothesis = None
        debug_state = getattr(self._core, "debug_state", None)
        if callable(debug_state):
            try:
                dual_present, locked, hypothesis = debug_state()
            except Exception:  # noqa: BLE001 — trace must never break input
                pass
        try:
            predictions = [
                (word, round(score, 4), round(conf, 4))
                for word, score, conf in self._core.predictions()[:3]
            ]
        except Exception:  # noqa: BLE001
            predictions = []
        active = self._active_prediction or {}
        trace.emit(
            "core",
            verdict="consume" if result else "forward",
            dual_buffer_present=dual_present,
            locked=locked,
            hypothesis_phase=hypothesis,
            predictions=predictions,
            ghost=active.get("ghost"),
        )

        committed: list[str] = []
        for action_type, payload in actions:
            trace.emit(
                "action",
                action_name=action_type,
                payload_len=len(payload),
                payload_text=payload,
            )
            if action_type == "commit":
                committed.append(payload)
            elif action_type == "replace":
                decoded = ffi_decode_replace_payload(payload)
                if decoded is not None:
                    committed.append(decoded[1])

        if committed and not key_release and not delivery_only:
            committed_text = "".join(committed)
            typed_prefix = getattr(self, "_last_composing_typed", "")
            # Same printable-key privacy rule as key_in: a composing-guard
            # commit can be triggered by a printable char (digit/punct).
            keyname = self._keyname(keyval)
            if len(keyname) == 1 and trace.level < LEVEL_FULL:
                keyname = f"char:{lang_class(keyname)}"
            trace.emit(
                "accept",
                key=keyname,
                committed_text=committed_text,
                typed_prefix=typed_prefix,
                committed_lang=lang_class(committed_text),
                typed_lang=lang_class(typed_prefix),
            )
        trace.emit(
            "outcome",
            committed_to_app_len=sum(len(text) for text in committed),
            committed_to_app="".join(committed),
        )

    # -----------------------------------------------------------------------
    # Ghost text display (IBus-specific).
    # -----------------------------------------------------------------------
    def _show_ghost(self, text: str) -> None:
        """Display *text* as greyed-out preedit (ghost) text inline at cursor."""
        ibus_text = IBus.Text.new_from_string(text)
        text_len = len(text)
        attrs = IBus.AttrList()
        attrs.append(
            IBus.Attribute.new(_ATTR_TYPE_FOREGROUND, 0x888888, 0, text_len)
        )
        attrs.append(
            IBus.Attribute.new(
                _ATTR_TYPE_UNDERLINE, _ATTR_UNDERLINE_SINGLE, 0, text_len
            )
        )
        ibus_text.set_attributes(attrs)
        self.update_preedit_text(ibus_text, text_len, True)
        self._preedit_active = True
        self._preedit_mode = "ghost"
        self._last_composing_typed = ""

    def _clear_ghost(self) -> None:
        """Remove any displayed ghost text."""
        self.hide_preedit_text()
        self._preedit_active = False
        self._preedit_mode = None

    def _show_composing(self, typed: str, ghost: str) -> None:
        """Display composing preedit: typed prefix (normal) + ghost suffix (grey)."""
        full_text = typed + ghost
        ibus_text = IBus.Text.new_from_string(full_text)
        typed_len = len(typed)
        total_len = len(full_text)
        attrs = IBus.AttrList()
        # Typed prefix: underline only (normal text color).
        attrs.append(
            IBus.Attribute.new(
                _ATTR_TYPE_UNDERLINE, _ATTR_UNDERLINE_SINGLE, 0, typed_len
            )
        )
        # Ghost suffix: grey + underline.
        if ghost:
            attrs.append(
                IBus.Attribute.new(
                    _ATTR_TYPE_FOREGROUND, 0x888888, typed_len, total_len
                )
            )
            attrs.append(
                IBus.Attribute.new(
                    _ATTR_TYPE_UNDERLINE,
                    _ATTR_UNDERLINE_DOUBLE,
                    typed_len,
                    total_len,
                )
            )
        ibus_text.set_attributes(attrs)
        self.update_preedit_text(ibus_text, typed_len, True)
        self._preedit_active = True
        self._preedit_mode = "composing"
        self._last_composing_typed = typed

    # -----------------------------------------------------------------------
    # Qt-safe commit helper.
    # -----------------------------------------------------------------------
    def _safe_commit(self, text: str) -> None:
        """Commit text with mode-aware preedit ordering.

        A composing preedit contains the user's current word.  Some browser
        clients retain that payload when it is merely hidden, then append the
        explicit CommitText payload a second time.  Replace it with an empty
        invisible preedit before committing.  Ghost-only preedits keep the
        safer hide-before-commit ordering.
        """
        if self._preedit_active and getattr(self, "_preedit_mode", None) == "composing":
            self.update_preedit_text(IBus.Text.new_from_string(""), 0, False)
            self._preedit_active = False
            self._preedit_mode = None
            self.commit_text(IBus.Text.new_from_string(text))
            return
        if self._preedit_active:
            self._clear_ghost()
        self.commit_text(IBus.Text.new_from_string(text))

    @staticmethod
    def _coalesce_same_batch_commit_replace(
        actions: list[tuple[str, str]]
    ) -> list[tuple[str, str]]:
        """Fold commit+replace of the same word into one commit.

        The post-commit pipeline can emit CommitText(word) followed by
        ReplaceWord(len(word), corrected).  In browser clients a surrounding
        delete racing the commit can leave both copies visible.  Coalesce only
        when the replacement length exactly matches the preceding commit;
        standalone replacements still correct already-forwarded text.
        """
        if not actions:
            return actions

        coalesced: list[tuple[str, str]] = []
        pending_commit_idx: int | None = None
        pending_commit_text: str | None = None
        for action_type, payload in actions:
            if action_type == "commit":
                pending_commit_idx = len(coalesced)
                pending_commit_text = payload
                coalesced.append((action_type, payload))
                continue

            if action_type == "replace" and pending_commit_idx is not None:
                decoded = ffi_decode_replace_payload(payload)
                if decoded is not None and pending_commit_text is not None:
                    replace_len, replacement = decoded
                    if replace_len == len(pending_commit_text):
                        coalesced[pending_commit_idx] = ("commit", replacement)
                        pending_commit_text = replacement
                        continue

            coalesced.append((action_type, payload))
        return coalesced

    @staticmethod
    def _drop_forward_race_ghost(
        actions: list[tuple[str, str]]
    ) -> list[tuple[str, str]]:
        """Do not install a fresh preedit before a forwarded boundary lands.

        Returning ``False`` is what lets IBus deliver Space, Return, digits or
        punctuation to the client.  Every action in this list executes before
        that return, so a same-batch next-word ghost can intercept the key in
        browser/Electron/GTK clients.  The Rust core enforces this invariant;
        retain the adapter guard for mixed-version upgrades and future paths.
        """
        resolves_composing = any(
            action_type in {"commit", "replace"} for action_type, _ in actions
        )
        forwards_key = any(action_type == "forward" for action_type, _ in actions)
        if not (resolves_composing and forwards_key):
            return actions
        return [action for action in actions if action[0] != "ghost"]

    # -----------------------------------------------------------------------
    # Action dispatcher — translates Rust actions to IBus API calls.
    # -----------------------------------------------------------------------
    # These two resolve the word BY DEFINITION, whatever else is in the batch.
    # ``forward`` is deliberately absent — the core emits a bare ForwardKey for
    # a CTRL chord or a release while the dual buffer still holds the word.
    #
    # ``hide`` is absent too, and that is a correction. An earlier revision
    # counted it, reasoning that every ``HideGhost`` follows a ``reset_word()``
    # or a commit. It does not: the core emits a bare ``HideGhost`` mid-word
    # whenever the prefix has no ghost suffix.
    #
    # Measured against the real native module, because the two core entry
    # points differ and only one is affected:
    #
    #   process_keycode('x','q','z')  -> ['composing'] each; counter 1,2,3
    #   handle_key('x','q','z')       -> ['hide','forward'] each,
    #                                    with current_word() 'x','xq','xqz'
    #
    # So the dual-buffer path is fine and the KEYVAL COMPAT path is not — the
    # branch taken when the client sends ``keycode == 0`` or the installed
    # native module predates ``process_keycode``. There, every letter of an
    # out-of-vocabulary word zeroed ``_keys_since_content_type``, so
    # ``_composition_in_flight()`` reported "nothing open" while the core was
    # still holding the word, and a content type arriving mid-word was not
    # escalated to sensitive. ``hide`` is still honoured, but only once the core
    # itself confirms the word is gone: see ``_composition_resolved_by``.
    _COMPOSITION_RESOLVING_ACTIONS = frozenset({"commit", "replace"})

    def _composition_resolved_by(self, actions: list[tuple[str, str]]) -> bool:
        """True when this batch means the core is no longer holding a word.

        Delivery commits may be fragments of an active canonical word, so
        query the core before clearing the privacy counter. A failed query
        keeps it armed. Legacy cores without this capability retain their
        commit/replace contract; a bare hide remains ambiguous and fails safe.
        """
        resolving_action = any(
            a[0] in self._COMPOSITION_RESOLVING_ACTIONS for a in actions
        )
        if not resolving_action and not any(a[0] == "hide" for a in actions):
            return False
        word_state_available, word = self._core_word_state()
        if word_state_available:
            return word == ""
        return resolving_action

    # -----------------------------------------------------------------------
    # Direct delivery (clients without surrounding text): no composing preedit.
    # -----------------------------------------------------------------------
    def _update_delivery_mode(self) -> None:
        """Choose preedit or direct delivery from the client's capabilities.

        "auto" (default): direct for a client that advertises no
        SURROUNDING_TEXT, because nothing delivered could be verified there;
        "off": always preedit; "direct": always direct.  Until the first
        capability report the mode stays preedit.
        """
        direct = self._desired_direct_delivery()
        changed = direct != getattr(self, "_direct_delivery", False)
        if changed:
            # Chromium can withdraw surrounding-text support after the first
            # key. Transfer the uncommitted prefix to the direct renderer
            # while the same field owns it. The ghost is never transferred.
            prefix = ""
            if (direct and getattr(self, "_preedit_mode", None) == "composing"
                    and getattr(self, "_preedit_active", False)
                    and not self._input_bypassed() and not getattr(self, "_awaiting_focus_key", False)):
                prefix = self._last_composing_typed
            if getattr(self, "_preedit_active", False):
                self.update_preedit_text(IBus.Text.new_from_string(""), 0, False)
                self._preedit_active = False
                self._preedit_mode = None
            if prefix:
                self._direct_pending = prefix
            else:
                self._direct_trace_drop("mode")
                self._direct_end_word()
        self._direct_delivery = direct
        if changed:
            if direct and self._direct_pending:
                self._direct_idle_rearm()
            trace = getattr(self, "_trace", None)
            if trace is not None and trace.enabled:
                trace.emit("delivery", seq=0, mode="direct" if direct else "preedit")

    def _desired_direct_delivery(self) -> bool:
        mode = getattr(self, "_delivery_mode", "auto")
        if mode == "direct":
            return True
        if mode == "off" or not getattr(self, "_caps_known", False):
            return False
        return not getattr(self, "_caps", 0) & _CAP_SURROUNDING_TEXT

    def _direct_mode_switch_held(self) -> bool:
        """Hold a switch from direct to preedit while a word is in flight.

        After a commit into an editor that re-renders its DOM, Chrome creates a
        new input context: it announces SURROUNDING_TEXT (capabilities 41) and
        drops it a moment later (9).  Switching on that flicker would end the
        word in flight, and its rest would be decided again as a new word.  So
        the switch waits _DIRECT_REFOCUS_MS, or until the next key, and is
        dropped when the capabilities come back.  The opposite switch, to a
        client that cannot report surrounding text after all, is never held.
        """
        if not (getattr(self, "_direct_delivery", False) and not self._desired_direct_delivery()):
            self._direct_mode_switch_cancel()
            return False
        if not (
            getattr(self, "_direct_word", "")
            or getattr(self, "_direct_pending", "")
            or self._core_current_word()
        ):
            return False
        if getattr(self, "_direct_mode_switch_source", None) is None:
            schedule = getattr(self, "_direct_idle_schedule", None)
            if not callable(schedule):
                return False
            self._direct_mode_switch_source = schedule(
                _DIRECT_REFOCUS_MS, self._direct_mode_switch_due
            )
        return True

    def _direct_mode_switch_cancel(self) -> None:
        source = getattr(self, "_direct_mode_switch_source", None)
        self._direct_mode_switch_source = None
        unschedule = getattr(self, "_direct_idle_unschedule", None)
        if source is not None and callable(unschedule):
            unschedule(source)

    def _direct_mode_switch_due(self) -> bool:
        """The capabilities did not come back: the held switch happens now."""
        self._direct_mode_switch_source = None  # a one-shot source is spent once it runs
        self._apply_capabilities()
        return False

    def _direct_backspace(self) -> None:
        self.forward_key_event(IBus.KEY_BackSpace, 14, 0)
        self.forward_key_event(IBus.KEY_BackSpace, 14, _MOD_RELEASE)

    def _direct_apply(self, target: str) -> bool:
        """Bring the client to *target* for the in-flight word, never revising.

        Appends are delivered.  The only deletion is one character for the
        operator's own consumed BackSpace.  Anything else would revise text the
        client already owns, which cannot be verified here (no surrounding
        text, and a forwarded BackSpace can land after the next commit): the
        change is refused, the core's word ends and the delivered text stays.
        Returns False when the change was refused.
        """
        current = getattr(self, "_direct_word", "")
        if target.startswith(current):
            tail = target[len(current):]
            if tail:
                self.commit_text(IBus.Text.new_from_string(tail))
                self._direct_emitted = getattr(self, "_direct_emitted", 0) + 1
                self._direct_mark_commit()
            self._direct_word = target
            return True
        if (
            getattr(self, "_direct_key_backspace", False)
            and current.startswith(target)
            and len(current) - len(target) == 1
        ):
            self._direct_backspace()
            self._direct_emitted = getattr(self, "_direct_emitted", 0) + 1
            self._direct_mark_commit()
            self._direct_word = target
            self._direct_key_backspace = False  # one deletion per operator BackSpace
            return True
        trace = getattr(self, "_trace", None)
        if trace is not None and trace.enabled:
            trace.emit("direct_revision", seq=0, refused=True)
        self._direct_end_word()
        return False

    def _direct_end_word(self) -> None:
        """End the core's word; whatever was delivered stays in the client."""
        try:
            self._core.reset()  # its actions only hide a preedit that never existed
        except _UNCATCHABLE:
            raise
        except BaseException:  # noqa: BLE001 — a refused reset must not break typing
            log.warning("smartkey: core reset refused while ending a direct word")
        self._direct_clear()

    def _direct_clear(self) -> None:
        self._literal_spelling = ""
        self._direct_word = ""
        self._direct_pending = ""
        self._direct_ghost = ""
        self._direct_idle_cancel()  # no word is left to type after a pause
        self._direct_refocus_cancel()  # nor to keep through a refocus

    def _direct_decided(self) -> bool:
        """True once the core's dual buffer has left its hypothesis phase.

        Until then the script can still flip ("by" -> "бър"), and revising
        delivered text needs a BackSpace that Chrome may apply after the
        following commit.  Unknown state counts as undecided (the word is
        then delivered at its boundary).
        """
        debug_state = getattr(self._core, "debug_state", None)
        if not callable(debug_state):
            return False
        try:
            dual_present, locked, _hypothesis = debug_state()
        except Exception:  # noqa: BLE001 — undecided is the safe answer
            return False
        return bool(locked) or not dual_present

    def _direct_deliver_pending(self) -> None:
        """Hand the client the word as typed so far (never the ghost)."""
        pending = getattr(self, "_direct_pending", "")
        if pending and pending != getattr(self, "_direct_word", ""):
            self._direct_apply(pending)

    def _direct_undelivered(self) -> bool:
        """True while typed text of the in-flight word has not reached the client."""
        pending = getattr(self, "_direct_pending", "")
        return bool(pending) and pending != getattr(self, "_direct_word", "")

    def _direct_idle_cancel(self) -> None:
        source = getattr(self, "_direct_idle_source", None)
        self._direct_idle_source = None
        unschedule = getattr(self, "_direct_idle_unschedule", None)
        if source is not None and callable(unschedule):
            unschedule(source)

    def _direct_idle_rearm(self) -> None:
        """Restart the pause countdown while the in-flight word is undelivered."""
        self._direct_idle_cancel()
        idle_ms = getattr(self, "_direct_idle_ms", 0)
        schedule = getattr(self, "_direct_idle_schedule", None)
        if (
            idle_ms > 0
            and callable(schedule)
            and callable(getattr(self._core, "handoff_preedit_for_delivery", None))
            and getattr(self, "_direct_delivery", False)
            and not self._input_bypassed()
            and self._direct_undelivered()
        ):
            self._direct_idle_source = schedule(idle_ms, self._direct_idle_fire)

    def _direct_deliver_early(self, trigger: str) -> None:
        """Type the undelivered word now and keep it open in its current script.

        The core fixes the word's script at its current winner, so later keys
        append in it and nothing delivered is ever revised.  A core without
        that handoff delivers nothing early: an unfixed hypothesis could flip
        on the next key and leave a mixed-script word, homoglyphs included.
        """
        handoff = getattr(self._core, "handoff_preedit_for_delivery", None)
        if not callable(handoff) or not self._direct_undelivered():
            return
        try:
            actions = handoff()
        except _UNCATCHABLE:
            raise
        except BaseException:  # noqa: BLE001 — a refused handoff must not break typing
            log.warning("smartkey: core refused an early delivery handoff")
            return
        self._execute_actions_direct(actions)
        trace = getattr(self, "_trace", None)
        if trace is not None and trace.enabled:
            trace.emit("direct_early", seq=0, trigger=trigger)

    def _direct_idle_fire(self) -> bool:
        """The operator paused: type the word as typed so far and keep it open.

        A mouse click or a window switch reaches this engine only as a reset or
        a focus-out, which discard an undelivered word (see do_reset and
        do_focus_out).  The core keeps the word in its fixed script (see
        _direct_deliver_early).
        """
        self._direct_idle_source = None  # a one-shot source is spent once it runs
        if (
            getattr(self, "_direct_delivery", False)
            and not self._input_bypassed()
            and self._direct_undelivered()
        ):
            emitted = getattr(self, "_direct_emitted", 0)
            self._direct_deliver_early("pause")
            if getattr(self, "_direct_emitted", 0) != emitted:
                self._direct_mark_commit(pause=True)
        return False

    def _direct_mark_commit(self, pause: bool = False) -> None:
        """Remember when text was emitted for an ordinary key or after a pause.

        A shortcut's boundary delivery never counts (see _direct_refocus_hold).
        """
        if pause or (
            getattr(self, "_direct_key_active", False)
            and not getattr(self, "_direct_key_inert", False)
        ):
            self._direct_commit_at = getattr(self, "_direct_clock", time.monotonic)()

    def _direct_refocus_hold(self) -> bool:
        """Keep the word through Chrome refocusing a re-rendering editor.

        Right after a commit made for a key or after a pause, Chrome may answer
        an editor that re-renders its DOM (the reference is a rich compose box)
        with FocusOut and an immediate FocusIn on the same field.  Ending the
        word there splits it, and the rest is decided again as a new word,
        possibly in the other script.  So a focus-out within _DIRECT_REFOCUS_MS
        of such a commit, with nothing left undelivered, waits that long for the
        focus-in; without it the word ends as for any focus loss. A shortcut
        modifier invalidates eligibility, so Alt+Tab cannot carry the word.
        """
        schedule = getattr(self, "_direct_idle_schedule", None)
        committed_at = getattr(self, "_direct_commit_at", None)
        now = getattr(self, "_direct_clock", time.monotonic)()
        if (
            not callable(schedule)
            or committed_at is None
            or now - committed_at > _DIRECT_REFOCUS_MS / 1000
            or not (getattr(self, "_direct_word", "") or self._core_current_word())
            or self._direct_undelivered()
        ):
            return False
        self._direct_refocus_cancel()
        self._direct_refocus_source = schedule(_DIRECT_REFOCUS_MS, self._direct_refocus_expire)
        return True

    def _direct_refocus_cancel(self) -> None:
        source = getattr(self, "_direct_refocus_source", None)
        self._direct_refocus_source = None
        unschedule = getattr(self, "_direct_idle_unschedule", None)
        if source is not None and callable(unschedule):
            unschedule(source)

    def _direct_refocus_expire(self) -> bool:
        """No focus-in followed the focus-out: an ordinary focus loss after all."""
        self._direct_refocus_source = None  # a one-shot source is spent once it runs
        self._direct_end_word()
        return False

    def _direct_trace_drop(self, cause: str) -> None:
        """Count (never content) an undelivered word that *cause* discards."""
        if getattr(self, "_direct_delivery", False) and self._direct_undelivered():
            trace = getattr(self, "_trace", None)
            if trace is not None and trace.enabled:
                trace.emit("direct_dropped", seq=0, cause=cause)

    def _direct_commit(self, text: str) -> bool:
        """Resolve the in-flight word (boundary, flush or choice) to *text*."""
        typed = getattr(self, "_direct_pending", "") or getattr(self, "_direct_word", "")
        ghost = getattr(self, "_direct_ghost", "")
        if ghost and text.startswith(typed + ghost):
            # A completion the operator never saw must not be typed.
            text = typed + text[len(typed) + len(ghost):]
        applied = self._direct_apply(text)
        self._direct_clear()
        return applied

    def _execute_actions_direct(self, actions: list[tuple[str, str]]) -> bool:
        """Deliver core actions without any preedit: decide, deliver, never revise.

        While the dual buffer is in its hypothesis phase nothing reaches the
        client; once it locks the word is committed in its final script and
        later keys only append. An explicitly configured pause can hand the
        word over early (see _direct_idle_fire); a shortcut delivers and ends it.
        Returns True if the key was consumed.
        """
        composition_resolved = self._composition_resolved_by(actions)
        consumed = True
        refused = False
        emitted_before = getattr(self, "_direct_emitted", 0)
        types = [action_type for action_type, _ in actions]
        for idx, (action_type, payload) in enumerate(actions):
            later = set(types[idx + 1 :])
            if refused and action_type in {"composing", "commit", "replace", "hide"}:
                continue  # the word already ended; nothing may be delivered again
            if action_type == "composing":
                decoded = ffi_decode_composing_payload(payload)
                if decoded is None:
                    log.warning("smartkey: malformed composing payload (content omitted)")
                    continue
                typed, ghost = decoded
                self._direct_pending = typed
                self._direct_ghost = ghost
                if getattr(self, "_direct_word", "") or self._direct_decided():
                    refused = not self._direct_apply(typed)
            elif action_type == "commit":
                refused = not self._direct_commit(payload)
            elif action_type == "replace":
                decoded = ffi_decode_replace_payload(payload)
                if decoded is None:
                    log.warning("smartkey: malformed replace payload (content omitted)")
                    continue
                replace_len, text = decoded
                word = getattr(self, "_direct_pending", "") or getattr(self, "_direct_word", "")
                if word and replace_len <= len(word):
                    self._direct_pending = word[: len(word) - replace_len] + text
                    if getattr(self, "_direct_word", "") or self._direct_decided():
                        refused = not self._direct_apply(self._direct_pending)
                else:
                    # Text outside the in-flight word is not provably ours.
                    log.warning("smartkey: direct delivery skipped an unverifiable rewrite")
            elif action_type == "hide":
                if later & {"commit", "replace", "composing"}:
                    continue
                if (
                    getattr(self, "_direct_key_active", False)
                    and getattr(self, "_direct_key_press", False)
                    and getattr(self, "_direct_key_backspace", False)
                ):
                    # The operator's BackSpace emptied the word: it may remove
                    # the one delivered character left.  Any other consumed key
                    # (the Super+Escape kill switch) only ends the word.
                    refused = not self._direct_apply("")
                # Cancel paths: delivered text belongs to the client; an
                # undelivered hypothesis is discarded like a cleared preedit.
                self._direct_clear()
            elif action_type == "forward":
                consumed = False
            # "ghost" (idle next-word prediction) is never displayed here.
        if (
            refused
            and getattr(self, "_direct_key_active", False)
            and getattr(self, "_direct_key_press", False)
            and getattr(self, "_direct_emitted", 0) == emitted_before
        ):
            # A refused revision must not swallow the operator's key: when
            # nothing was emitted for it, the client handles it natively (a
            # BackSpace deletes one character, a letter is typed as the layout
            # gives it); the word has already ended.
            consumed = False
        if (
            not consumed
            and getattr(self, "_direct_key_press", False)
            and not getattr(self, "_direct_key_inert", False)
            and not getattr(self, "_direct_key_semantic_char", False)
            and not {"commit", "replace"} & set(types)
            and (
                getattr(self, "_direct_pending", "")
                or getattr(self, "_direct_word", "")
                or (
                    not getattr(self, "_direct_key_backspace", False)
                    and self._core_current_word()
                )
            )
        ):
            # The client handles this key itself (caret moves, shortcuts,
            # edits): the word lands first and then ends, so nothing typed
            # later can revise text at a caret this engine cannot see.
            self._direct_deliver_pending()
            self._direct_end_word()
        if composition_resolved:
            self._keys_since_content_type = 0
        return consumed

    def _execute_actions(self, actions: list[tuple[str, str]]) -> bool:
        """Execute action tuples from Rust. Returns True if key was consumed."""
        if getattr(self, "_direct_delivery", False):
            return self._execute_actions_direct(actions)
        actions = self._coalesce_same_batch_commit_replace(actions)
        actions = self._drop_forward_race_ghost(actions)
        composing_resolution_pending = (
            self._preedit_active
            and getattr(self, "_preedit_mode", None) == "composing"
        )
        # Query post-core token state before dispatch: a delivery commit may
        # leave the same word active, and dispatch does not change that state.
        composition_resolved = self._composition_resolved_by(actions)
        consumed = True
        for idx, (action_type, payload) in enumerate(actions):
            if action_type == "ghost":
                self._show_ghost(payload)
                self._track_prediction_shown(payload)
                if _PRED_LOG:
                    preds = self._core.predictions()
                    top3 = preds[:3]
                    pts = [str(time.time()), "ghost:" + payload]
                    pts.extend(
                        p[0] + ":" + "{:.3f}".format(p[1]) + ":" + "{:.3f}".format(p[2])
                        for p in top3
                    )
                    pts.append("shown")
                    _PRED_LOG.write(" | ".join(pts) + "\n")
            elif action_type == "hide":
                # A full-word composing preedit must survive until the
                # following commit/replace has cleared it explicitly.  Hiding
                # it first is the browser doubling bug this adapter guards.
                if composing_resolution_pending and any(
                    later_type in {"commit", "replace"}
                    for later_type, _ in actions[idx + 1 :]
                ):
                    continue
                self._clear_ghost()
            elif action_type == "commit":
                self._safe_commit(payload)
                composing_resolution_pending = False
                if _PRED_LOG:
                    _PRED_LOG.write(
                        str(time.time()) + " | COMMIT | " + payload + "\n"
                    )
            elif action_type == "replace":
                decoded = ffi_decode_replace_payload(payload)
                if decoded is None:
                    log.warning(
                        "smartkey: malformed replace payload (content omitted)"
                    )
                    if _DEBUG:
                        log.debug(
                            "smartkey: malformed replace payload %r", payload
                        )
                    continue
                replace_len, text = decoded
                if composing_resolution_pending:
                    # The current word exists only in the composing preedit;
                    # never delete already-committed browser text for it.
                    self._safe_commit(text)
                else:
                    if self._preedit_active:
                        self._clear_ghost()
                    if self._caps & 0x20:  # SURROUNDING_TEXT capability
                        self.delete_surrounding_text(-replace_len, replace_len)
                    else:
                        # Fallback: backspace key events for apps without
                        # surrounding text support (GTK4 Wayland, Electron, etc.)
                        for _ in range(replace_len):
                            self.forward_key_event(IBus.KEY_BackSpace, 14, 0)
                    self._safe_commit(text)
                composing_resolution_pending = False
            elif action_type == "composing":
                decoded = ffi_decode_composing_payload(payload)
                if decoded is None:
                    log.warning(
                        "smartkey: malformed composing payload (content omitted)"
                    )
                    if _DEBUG:
                        log.debug(
                            "smartkey: malformed composing payload %r", payload
                        )
                    continue
                typed, ghost = decoded
                self._show_composing(typed, ghost)
                self._track_prediction_shown(ghost)
                if _PRED_LOG:
                    preds2 = self._core.predictions()
                    top3 = preds2[:3]
                    pts2 = [str(time.time()), "composing:" + typed]
                    pts2.extend(
                        p[0] + ":" + "{:.3f}".format(p[1]) + ":" + "{:.3f}".format(p[2])
                        for p in top3
                    )
                    pts2.append("shown")
                    _PRED_LOG.write(" | ".join(pts2) + "\n")
            elif action_type == "forward":
                consumed = False
        if composition_resolved:
            # Word boundary, not just a focus boundary: the mid-composition
            # fail-safe must stop counting keys the core has already resolved,
            # or the counter stays truthy for the rest of the field and the
            # client's next content-type change is escalated to sensitive long
            # after the word committed.
            self._keys_since_content_type = 0
        return consumed

    def do_set_capabilities(self, caps: int) -> None:
        self._caps = caps
        self._caps_known = True
        if getattr(self, "_anonymous_focus", False):
            if not caps & _CAP_SURROUNDING_TEXT:
                self._anonymous_withdrew_surrounding = True
            self._client_owns_preedit_blur = self._anonymous_withdrew_surrounding
        if self._direct_mode_switch_held():
            return
        self._apply_capabilities()

    def _update_completion_display(self) -> None:
        # A browser can commit the full preedit as it leaves the DOM node.
        # A suggested suffix placed there would become text without acceptance.
        setter = getattr(self._core, "set_completion_display_supported", None)
        if callable(setter):
            setter(bool(getattr(self, "_caps_known", False))
                   and not getattr(self, "_client_owns_preedit_blur", False)
                   and not getattr(self, "_direct_delivery", False))

    def _apply_capabilities(self) -> None:
        self._direct_mode_switch_cancel()
        self._update_delivery_mode()
        # Direct delivery never revises delivered text, so the core must not
        # plan rewrites the adapter would refuse.
        self._core.set_external_rewrite_supported(
            bool(getattr(self, "_caps", 0) & _CAP_SURROUNDING_TEXT) and not self._direct_delivery
        )
        # Startup requires this API. The callable check keeps constructor-free
        # adapter test doubles usable without admitting an older live module.
        self._update_completion_display()
        set_composing = getattr(self._core, "set_composing_rewrite_supported", None)
        if callable(set_composing):
            set_composing(not self._direct_delivery)
        self._clear_language_choice()
        self._refresh_language_choice_route()
        self._update_language_choice_support()

    def _language_choice_ui_available(self) -> bool:
        """A lookup-capable client or the ordinary IBus panel can render rows."""
        if not _HAS_IBUS or not all(
            callable(getattr(self, name, None))
            for name in ("update_lookup_table", "hide_lookup_table")
        ):
            return False
        if self._caps & 4:  # LOOKUP_TABLE: the client renders the table itself.
            return True
        try:
            from gi.repository import Gio, GLib  # noqa: PLC0415

            # Without LOOKUP_TABLE the daemon routes updates to its panel.
            # NameHasOwner is supported by IBus' private D-Bus implementation;
            # GetConnectionUnixProcessID is not required for availability.
            reply = self.get_connection().call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "NameHasOwner",
                GLib.Variant("(s)", ("org.freedesktop.IBus.Panel",)),
                GLib.VariantType.new("(b)"),
                Gio.DBusCallFlags.NONE,
                100,
                None,
            )
            return bool(reply.unpack()[0])
        except Exception:  # noqa: BLE001 -- unavailable UI must not swallow input
            return False

    def _clear_language_choice(self) -> None:
        was_visible = getattr(self, "_language_choice_offer", None) is not None
        self._language_choice_offer = None
        self._language_choice_selected = None
        if was_visible:
            try:
                self.hide_lookup_table()
                hide_auxiliary = getattr(self, "hide_auxiliary_text", None)
                if callable(hide_auxiliary):
                    hide_auxiliary()
            except Exception:  # noqa: BLE001 -- local state must still be retired
                log.debug("smartkey: language choice takedown failed", exc_info=True)

    def _refresh_language_choice_route(self) -> None:
        # Focus/capability changes and explicit table keys refresh this cache.
        # Ordinary typing never incurs a synchronous D-Bus owner query.
        self._language_choice_route_available = self._language_choice_ui_available()

    def _disable_language_choice(self) -> None:
        self._language_choice_route_available = False
        self._clear_language_choice()
        setter = getattr(self._core, "set_language_choice_supported", None)
        if callable(setter):
            try:
                setter(False)
            except Exception:  # noqa: BLE001 -- optional UI remains locally disabled
                log.debug("smartkey: language choice disable refused", exc_info=True)
        self._language_choice_supported = False

    def _update_language_choice_support(self) -> bool:
        setter = getattr(self._core, "set_language_choice_supported", None)
        supported = bool(
            callable(setter)
            and all(
                callable(getattr(self._core, name, None))
                for name in (
                    "language_choice_offer",
                    "dismiss_language_choice",
                    "accept_language_choice",
                )
            )
            and not self._input_bypassed()
            and (
                getattr(self, "_declared_ordinary", False)
                or getattr(self, "_content_type_key", None) is None
            )
            # Owned full-word preedit must be renderable too.
            and self._caps & _CAP_PREEDIT_TEXT
            and getattr(self, "_language_choice_route_available", False)
            # Direct delivery owns no preedit and passes Tab/Esc to the client.
            and not getattr(self, "_direct_delivery", False)
        )
        if supported != getattr(self, "_language_choice_supported", False):
            try:
                setter(supported)
            except Exception:  # noqa: BLE001 -- fail closed for this optional UI
                supported = False
                log.debug("smartkey: language choice capability refused", exc_info=True)
        self._language_choice_supported = supported
        if not supported:
            self._clear_language_choice()
        return supported

    def _render_language_choice(self) -> None:
        offer = self._language_choice_offer
        if offer is None:
            return
        try:
            current = str(offer["current_language"])
            languages = (current, "bg" if current == "en" else "en")
            selected = self._language_choice_selected
            table = IBus.LookupTable.new(2, selected or 0, selected is not None, False)
            for language in languages:
                table.append_candidate(IBus.Text.new_from_string(str(offer[language])))
            self.update_lookup_table(table, True)
            auxiliary = getattr(self, "update_auxiliary_text", None)
            if callable(auxiliary):
                auxiliary(
                    IBus.Text.new_from_string("↑/↓ избор · Tab приемане · Esc скриване"),
                    True,
                )
        except Exception:  # noqa: BLE001 -- row navigation must not break input
            self._disable_language_choice()
            log.debug("smartkey: language choice rendering failed", exc_info=True)

    def _refresh_language_choice(self) -> None:
        if not self._update_language_choice_support():
            return
        try:
            offer = self._core.language_choice_offer()
            if not (
                isinstance(offer, dict)
                and type(offer.get("revision")) is int
                and offer.get("current_language") in ("en", "bg")
                and isinstance(offer.get("en"), str)
                and isinstance(offer.get("bg"), str)
                and offer["en"]
                and offer["bg"]
                and offer["en"] != offer["bg"]
            ):
                self._clear_language_choice()
                return
            if offer != getattr(self, "_language_choice_offer", None):
                self._language_choice_selected = None
            self._language_choice_offer = dict(offer)
            self._render_language_choice()
        except Exception:  # noqa: BLE001 -- no hidden choice after render failure
            self._disable_language_choice()
            log.debug("smartkey: language choice publication failed", exc_info=True)

    def _language_choice_key(self, keyval: int, state: int) -> bool | None:
        """Return a consumed decision only for an explicitly visible choice."""
        if state & _MOD_RELEASE:
            return None
        offer = getattr(self, "_language_choice_offer", None)
        selected = getattr(self, "_language_choice_selected", None)
        plain = not state & (
            (1 << 0) | _MOD_CONTROL | _MOD_ALT | (1 << 6) | (7 << 26)
        )
        selected_tab = plain and keyval == IBus.KEY_Tab and selected is not None
        if offer is not None and plain and keyval in (
            IBus.KEY_Up,
            IBus.KEY_Down,
            IBus.KEY_Tab,
            IBus.KEY_Escape,
        ):
            self._refresh_language_choice_route()
        if not self._update_language_choice_support():
            # A selected Tab belongs to the retired table, never to a ghost.
            return True if selected_tab else None
        if offer is not None and plain:
            if keyval in (IBus.KEY_Up, IBus.KEY_Down):
                # Client preedit echoes can retire the displayed revision. An
                # explicit arrow starts a fresh selection of the current offer;
                # selected Tab must keep its original lease and never retry.
                self._refresh_language_choice()
                offer = self._language_choice_offer
                selected = self._language_choice_selected
                if offer is None:
                    return True
                step = 1 if keyval == IBus.KEY_Down else -1
                self._language_choice_selected = ((selected or 0) + step) % 2
                self._render_language_choice()
                return True
            if keyval == IBus.KEY_Escape:
                self._core.dismiss_language_choice(offer["revision"])
                self._clear_language_choice()
                return True
            if selected_tab:
                current = str(offer["current_language"])
                languages = (current, "bg" if current == "en" else "en")
                actions = self._core.accept_language_choice(
                    offer["revision"], languages[selected]
                )
                self._clear_language_choice()
                if actions is not None:
                    # This is an explicit whole-reading choice, not a ghost
                    # completion: do not calibrate/reject the old prediction.
                    self._active_prediction = None
                    self._execute_actions(actions)
                    word = "".join(text for kind, text in actions if kind == "commit")
                    collector = getattr(self, "_o1", None)
                    if word and collector is not None:
                        collector.on_word_commit(word)
                return True
        # Releases and pure modifiers do not edit the table's token. Every
        # other ordinary key retires selection before the normal Core path.
        if not 0xFFE1 <= keyval <= 0xFFEE:
            self._clear_language_choice()
        return None

    # -----------------------------------------------------------------------
    # Sensitive input (IBus content type).
    # -----------------------------------------------------------------------
    @staticmethod
    def _coerce_content_flag(value: object) -> int | None:
        """Best-effort int for an IBus enum/flags argument; None if unusable.

        ``bool`` is rejected on purpose: it is an ``int`` subclass, so a client
        (or a binding bug) passing True/False would otherwise be read as
        purpose 1/0 — i.e. as an ordinary text field.
        """
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return None

    @classmethod
    def _content_type_decision(
        cls, purpose: object, hints: object
    ) -> tuple[bool, tuple[int, int], str]:
        """Return enforcement, stable decision key, and coarse classification.

        Fail safe: only a purpose this adapter positively recognises as
        ordinary text yields ``sensitive=False``.  An unset, malformed or
        unrecognised purpose is treated as sensitive, because an IBus
        content-purpose callback is advisory and adapter-specific — reading
        "I do not understand this" as "ordinary text" is the failure mode
        that must not exist.

        ``decision_key`` is the decision-relevant projection of the content
        type (normalised purpose + the secrecy hints).  Hints the adapter does
        not act on are projected away, so a client toggling e.g. spellcheck
        mid-word is not mistaken for a field switch.  Unrecognised purposes
        collapse to ``-1`` so that two different unknown values do not look
        like a field switch to each other either.
        """
        purpose_value = cls._coerce_content_flag(purpose)
        hints_value = cls._coerce_content_flag(hints)
        purpose_known = purpose_value in _KNOWN_PURPOSES
        hints_known = (
            hints_value is not None
            and hints_value >= 0
            and hints_value & ~_KNOWN_HINT_MASK == 0
        )
        secret_hint = bool((hints_value or 0) & _SENSITIVE_HINTS)
        if not purpose_known or not hints_known:
            purpose_key = purpose_value if purpose_known else -1
            hints_key = int(secret_hint) if hints_known else -1
            return True, (purpose_key, hints_key), "unknown"
        if purpose_value == _PURPOSE_TERMINAL:
            return True, (purpose_value, int(secret_hint)), "terminal"
        sensitive = secret_hint or purpose_value in _SENSITIVE_PURPOSES
        return (
            sensitive,
            (purpose_value, int(secret_hint)),
            "sensitive" if sensitive else "ordinary",
        )

    @classmethod
    def _classify_content_type(
        cls, purpose: object, hints: object
    ) -> tuple[bool, tuple[int, int]]:
        """Compatibility wrapper returning only enforcement and decision key."""
        sensitive, decision_key, _classification = cls._content_type_decision(
            purpose, hints
        )
        return sensitive, decision_key

    def _input_bypassed(self) -> bool:
        return (self._literal_english or getattr(self, "_sensitive", False)
                or getattr(self, "_qt_literal", False) or getattr(self, "_qt_pending_word", False))

    def _publish_literal_property(self) -> None:
        if not _HAS_IBUS or not callable(getattr(self, "register_properties", None)):
            return
        text = IBus.Text.new_from_string
        prop = IBus.Property.new(
            self._literal_property_key, IBus.PropType.TOGGLE,
            text("Literal English (Super+Esc)"), None,
            text("Pass keys through unchanged. Select the US keyboard layout for English."),
            True, True,
            IBus.PropState.CHECKED if self._literal_english else IBus.PropState.UNCHECKED,
            None,
        )
        props = IBus.PropList.new()
        props.append(prop)
        self.register_properties(props)

    def _remember_typed_keys(self, keyval: int, state: int, consumed: bool) -> None:
        # Keep only the spelling of an ordinary, still-composing ASCII word
        # in RAM, so entering literal English can hand off the actual keys.
        # The protected routes return before entering the core or this method.
        if state & _MOD_RELEASE or 0xFFE1 <= keyval <= 0xFFEE:
            return
        typed = (getattr(self, "_direct_pending", "") if getattr(self, "_direct_delivery", False)
                 else self._last_composing_typed if getattr(self, "_preedit_mode", None) == "composing" else "")
        old = getattr(self, "_literal_spelling", "")
        self._literal_spelling = ""
        if consumed and typed and not state & (_MOD_CONTROL | _MOD_ALT | _MOD_SUPER):
            if keyval == IBus.KEY_BackSpace and len(typed) == len(old) - 1:
                self._literal_spelling = old[:-1]
            elif 0x21 <= keyval <= 0x7e and len(typed) == len(old) + 1 and len(typed) <= 256:
                self._literal_spelling = old + chr(keyval)

    def _set_literal_english(self, enabled: bool, *, same_field: bool = False) -> None:
        if enabled == self._literal_english:
            return
        if enabled and same_field and not self._input_bypassed():
            # Only the shortcut in the focused field can hand over its typed
            # prefix. Panel activation may already have moved the input focus.
            spelling = getattr(self, "_literal_spelling", "")
            if getattr(self, "_direct_delivery", False):
                pending = getattr(self, "_direct_pending", "")
                delivered = getattr(self, "_direct_word", "")
                if spelling and len(spelling) == len(pending) and len(delivered) < len(pending):
                    self._direct_apply(delivered + spelling[len(delivered):])
                else:
                    self._direct_deliver_pending()
            elif (getattr(self, "_preedit_active", False)
                  and self._preedit_mode == "composing" and self._last_composing_typed):
                self._safe_commit(spelling or self._last_composing_typed)
        SmartKeyEngine._literal_preference = enabled
        for engine in {*self._instances, self}:
            engine._literal_english = enabled
            if enabled:
                # After the focused field's handoff, retire all old composing
                # state without learning or sending anything to another field.
                was_sensitive = getattr(engine, "_sensitive", False)
                engine._direct_mode_switch_cancel()
                engine._switch_sensitivity(was_sensitive)
                if not was_sensitive and engine._sensitive:
                    engine._declared_ordinary = True  # retry a refused reset
        self._publish_literal_property()

    def do_property_activate(self, name: str, state: int) -> None:
        if name == self._literal_property_key:
            self._set_literal_english(state == int(IBus.PropState.CHECKED))

    def _composition_in_flight(self) -> bool:
        """True while typing in this context may still be unresolved.

        Two independent signals, because either can be true without the other:

        * a live preedit — the visible half;
        * keystrokes seen since the last content-type declaration that the core
          has **not** yet resolved with a commit/replace/hide.  The Rust dual
          buffer can hold a word with nothing on screen, so the preedit flag
          alone would miss it.

        The counter is zeroed by ``_execute_actions`` on every such resolution
        as well as at focus/reset/disable boundaries; it therefore reports "a
        word is still open", not "a key was pressed at some point in this
        field".
        """
        return bool(
            getattr(self, "_preedit_active", False)
            or getattr(self, "_keys_since_content_type", 0)
        )

    def _switch_sensitivity(self, sensitive: bool) -> None:
        """Switch sensitive mode, dropping every trace of the in-flight word.

        The dual buffer holds the engine's *interpretation* of the keystrokes
        (it can be the transliterated hypothesis rather than the literal keys),
        so the pending word is discarded rather than committed: replaying it
        could push a transliterated fragment of a secret into the client, or
        the previous field's word into a password box.  The price is one lost
        preedit word when a content type changes mid-word — deliberate, and
        the safe direction.

        The hard stop stays armed throughout the switch in BOTH directions and
        is released only after a successful core reset.  A refused reset keeps
        it armed; the adapter cleanup below runs either way.  A refusal is any
        exception except ``_UNCATCHABLE`` — including pyo3's ``PanicException``,
        a ``BaseException`` that ``except Exception`` would let skip the
        cleanup.  ``KeyboardInterrupt``/``SystemExit`` propagate and leave the
        stop armed.

        A refusal on the way to an ordinary declaration leaves the release
        owed, and ``do_process_key_event`` retries it through this method.  The
        first refusal in a row warns with the exception type only; repeats log
        at debug level, so a core that keeps refusing does not warn on every
        keystroke.
        """
        self._sensitive = True
        self._literal_spelling = ""
        self._awaiting_fresh_surrounding = True
        # The in-flight word is discarded: nothing pending may be replayed into
        # the field, and nothing delivered may be revised by a later word.
        self._direct_trace_drop("sensitive")
        self._direct_clear()
        self._clear_native_report_wait(lifecycle=True)
        self._clear_language_choice()
        self._update_language_choice_support()
        try:
            self._core.reset()  # actions discarded on purpose — see docstring
        except _UNCATCHABLE:
            raise
        except BaseException as exc:  # noqa: BLE001 — the kill switch must never fail open
            sensitive = True
            self._reset_refusals = getattr(self, "_reset_refusals", 0) + 1
            if self._reset_refusals == 1:
                log.warning(
                    "smartkey: core reset refused on content-type switch (%s); "
                    "hard stop stays armed",
                    type(exc).__name__,
                )
            log.debug(
                "smartkey: core reset refused %d time(s) in a row",
                self._reset_refusals,
                exc_info=True,
            )
        else:
            if getattr(self, "_reset_refusals", 0):
                log.info(
                    "smartkey: core reset accepted after %d refusal(s)",
                    self._reset_refusals,
                )
                self._reset_refusals = 0
        if getattr(self, "_preedit_active", False):
            try:
                self._clear_ghost()
            except _UNCATCHABLE:
                raise
            except BaseException:  # noqa: BLE001 — the kill switch must never fail open
                # ``hide_preedit_text()`` is a D-Bus round trip and can fail.
                # Letting it abort the reset would leave the previous field's
                # word in ``_last_composing_typed``/``_active_prediction`` and
                # a stale preedit displayed over the now-sensitive field; the
                # unconditional assignments below run either way.
                log.warning(
                    "smartkey: preedit takedown failed on content-type switch",
                    exc_info=True,
                )
        self._preedit_active = False
        self._preedit_mode = None
        self._last_composing_typed = ""
        self._active_prediction = None
        self._keys_since_content_type = 0
        collector = getattr(self, "_o1", None)
        if collector is not None:
            collector.on_abandon()
        try:
            self._sync_surrounding_text(None, None)
        except _UNCATCHABLE:
            raise
        except BaseException:  # noqa: BLE001
            log.debug("smartkey: could not clear surrounding text", exc_info=True)
        self._sensitive = sensitive

    # NOTE: there is deliberately no ``_forget_content_type()``.  One existed
    # and was removed; see the lifetime section of ``do_set_content_type``.

    def do_set_content_type(self, purpose: object, hints: object) -> None:
        """IBus content-type callback — the sensitive-field kill switch.

        Without this callback the adapter treated a password box like ordinary
        prose: password input may have been captured where the client delivered
        it through IBus — composed through the dual buffer (which can commit
        the Cyrillic hypothesis for a Latin keystroke), fed to the predictor,
        learned into the personal profile and the OOV trie, and written to the
        keystroke trace at ``LEVEL=full``.

        The callback is ADVISORY and adapter-specific, so the policy here is
        deliberately asymmetric: any ambiguity in PURPOSE or HINTS turns
        sensitive mode ON, and only an explicit, recognised, non-sensitive
        declaration authorises turning it back off; the release itself waits
        for a successful core reset (see LIFETIME).  A valid
        HINT_NONE value is ordinary; malformed values and future hint bits that
        this adapter has not audited fail closed until their semantics are
        understood.

        WHAT THIS COVERS, STATED PRECISELY.  This protects password fields in
        clients that correctly publish a ContentType.  It is NOT a general
        guarantee that SmartKey never sees a password, and it must not be
        described as one.  Three gaps are open by construction:

        * A client that never calls ``set_content_type`` — its context stays
          at FREE_FORM/NONE, and the field is handled as prose.  Whether GTK, Qt,
          Electron and terminal emulators each publish it is a per-client fact,
          not something this adapter can assert.
        * A field that gets its focus before its declaration.  The declaration
          race is one keystroke wide at worst; ``SMARTKEY_SENSITIVE_UNTIL_DECLARED=1``
          closes it by keeping SmartKey inert until a declaration arrives (see
          the residuals below).
        * Anything that does not go through IBus at all — a browser password
          manager, a client with its own input handling, an X11 grab.

        The honest claim is a large reduction in exposure with a named
        boundary, and the boundary is the client's behaviour.

        LIFETIME.  The declaration is STICKY: it survives ``do_focus_out`` and
        is replaced only by another declaration.  This is not the obvious
        choice, and an earlier revision did the opposite — expire on focus-out
        — on the reasoning that ``_sensitive`` is a fact about ONE input
        context while this adapter object outlives it.  That reasoning is
        sound; the mechanism it assumed is not.

        IBus deduplicates this callback.  ``ibus_input_context_set_content_type``
        reads the proxy's cached ``ContentType`` property, compares it with
        ``g_variant_equal``, and issues the D-Bus call ONLY when they differ
        (verified against the installed ``libibus-1.0.so.5`` — the ``g_variant_equal``
        and ``g_dbus_proxy_get_cached_property`` relocations are both there in
        that function, and the ``g_dbus_proxy_call`` is on the unequal branch).
        The daemon repeats the check against its engine proxy's cached value
        (``bus_engine_proxy_set_content_type``) and pushes the focused
        context's (purpose, hints) at every focus-in, and libibus on the engine
        side drops a Set whose raw value equals the one THIS engine object last
        stored (that store starts zero-filled at FREE_FORM/NONE).  So this
        callback never sees the same raw value twice in a row, and a fresh
        engine never sees (0, 0) first.  A client does not re-declare on every
        focus-in; the engine is told when the type *changes*.  Expiring on
        focus-out therefore reopens the password field itself: focus away from
        the password box and back, no new declaration arrives, and the engine
        is live inside it.

        What un-sticks the flag is an ordinary declaration.  Moving to a field
        whose raw content type differs from the last one delivered makes IBus
        send it — including a client that never declares, whose context still
        holds (0, 0) and so differs from a cached secret value.  An explicit
        recognised non-sensitive declaration releases the stop only after a
        successful core reset.  When that reset is refused, or when the
        transition guard below arms the stop for an ordinary declaration, the
        release is OWED: the declaration will not come again, so
        ``do_process_key_event`` retries the reset on the next key press.  IBus
        orders that key after every declaration it pushed for the focused
        field.  Focus-in is never a release point, because IBus sends FocusIn
        BEFORE the new field's declaration.  Every declaration withdraws an
        owed release first, so a release always answers the latest one.

        Residuals, all in the safe direction (SmartKey inert, never live in a
        secret field):

        * A core whose reset keeps failing keeps SmartKey inert.
        * With ``SMARTKEY_SENSITIVE_UNTIL_DECLARED=1`` a FREE_FORM/NONE field
          is never declared to a fresh engine (libibus already holds (0, 0)),
          so the stop holds until some other value and then an ordinary one
          have been delivered.

        FocusInId identifies the input toolkit and supplies the focus path.
        A generic Qt identifier needs separate application metadata. It cannot
        classify an individual field or replace the sticky declaration.

        No chain-up: IBus 1.5.34 exposes no ``content-type`` GObject property,
        and its default ``set_content_type`` vfunc is a no-op, so there is
        nothing for the parent to do.  (``get_content_type()`` is kept by
        libibus's D-Bus property handler, which stores the value before it
        emits this signal — not by the vfunc.)
        """
        # Every declaration supersedes an owed release: from here on a release
        # may only answer THIS declaration, and only if it is ordinary.
        self._declared_ordinary = False
        sensitive, decision_key, classification = self._content_type_decision(
            purpose, hints
        )
        declared_ordinary = not sensitive
        previous_key = getattr(self, "_content_type_key", None)
        previous_sensitive = getattr(self, "_sensitive", False)
        decision_changed = previous_key != decision_key

        # Fail safe: a content type that changes while a word is still in
        # flight means the composition may already belong to a different field
        # than the one it was started in.  Treat that window as sensitive and
        # drop the state instead of guessing which field wins.  The doubt is
        # about the dropped word only: for an ordinary declaration the release
        # is owed, so the latch costs one word, not the field.
        transition_in_flight = (
            previous_key is not None
            and decision_changed
            and self._composition_in_flight()
        )
        if transition_in_flight:
            sensitive = True
            classification = "transition-guard"
            log.warning(
                "content-type transition discarded an in-flight composition "
                "(structural event; no text logged)"
            )

        self._content_type_key = decision_key
        if sensitive != previous_sensitive:
            self._switch_sensitivity(sensitive)
        self._declared_ordinary = declared_ordinary
        if declared_ordinary and not self._input_bypassed():
            self._awaiting_focus_key = False

        trace = getattr(self, "_trace", None)
        if trace is not None:
            trace.emit(
                "content_type",
                seq=0,
                classification=classification,
                effective_sensitive=self._sensitive,
                decision_changed=decision_changed,
                state_changed=self._sensitive != previous_sensitive,
            )

    def do_set_surrounding_text(
        self, text: object, cursor_pos: int, anchor_pos: int
    ) -> None:
        if self._input_bypassed() or getattr(self, "_awaiting_focus_key", False):
            # A sensitive field's contents must never reach the core, the
            # predictor or the trace.
            return
        if _HAS_IBUS:
            IBus.Engine.do_set_surrounding_text(self, text, cursor_pos, anchor_pos)
        self._awaiting_fresh_surrounding = False
        self._surrounding_report_generation = (
            getattr(self, "_surrounding_report_generation", 0) + 1
        )
        self._sync_surrounding_text(
            self._decode_surrounding_text(text),
            cursor_pos,
            anchor_pos,
        )

    def _init_kde_layout_observer(self) -> None:
        if not _HAS_IBUS:
            return
        observer = getattr(self, "_kde_layout", None)
        if observer is not None:
            if not observer.verified:
                observer.refresh()
            return
        try:
            try:
                from ibus.kde_layout import create_kde_layout_observer
            except ImportError:
                from kde_layout import create_kde_layout_observer

            self._kde_layout = create_kde_layout_observer()
        except (ImportError, OSError):
            log.debug("smartkey: optional KDE layout metadata unavailable")

    def _manual_layout_for_key(self, state: int) -> bool:
        observer = getattr(self, "_kde_layout", None)
        current = getattr(self, "_manual_layout_passthrough", False)
        # Releases belong to the preceding press; they cannot start a new
        # composition or flush it because a layout signal arrived meanwhile.
        if state & _MOD_RELEASE:
            return current
        manual = observer is not None and observer.manual_bg
        if manual != current:
            self._clear_native_report_wait(lifecycle=True)
            if manual:
                actions = self._core.flush_preedit_for_layout()
                self._clear_language_choice()
                self._execute_actions(actions)
                self._active_prediction = None
                self._keys_since_content_type = 0
                self._sync_surrounding_text(None, None)
                collector = getattr(self, "_o1", None)
                if collector is not None:
                    collector.on_abandon()
            else:
                self._core.focus_gained()
            self._manual_layout_passthrough = manual
        return manual

    # -----------------------------------------------------------------------
    # Key event handler.
    # -----------------------------------------------------------------------
    def _direct_event_inert(self, keyval: int, keycode: int) -> bool:
        """Classify the same hardware/keyval route used by core dispatch."""
        if self._uses_raw_keycode(keycode):
            return keycode in _NO_DELIVERY_KEYCODES
        return keyval in _NO_DELIVERY_KEYVALS

    def _uses_raw_keycode(self, keycode: int) -> bool:
        return keycode > 0 and _HAS_CORE and callable(
            getattr(self._core, "process_keycode", None)
        )

    def do_process_key_event(self, keyval: int, keycode: int, state: int) -> bool:
        """Route one key event; direct delivery adds guards around it."""
        # Owed release (see do_set_content_type): the latest declaration is
        # ordinary but the stop is still armed, because its core reset was
        # refused or the transition guard fired.  That declaration is never
        # delivered again, so the reset is retried here, on a real key PRESS,
        # before anything reads the key.  IBus has already dispatched every
        # declaration it pushed for the focused context: the daemon sends
        # ContentType before it forwards a key, on the same ordered D-Bus
        # connection.  _switch_sensitivity keeps the stop armed for the reset
        # and releases it only if the reset succeeds; the key then goes to the
        # core like any key in an ordinary field.
        if (
            getattr(self, "_sensitive", False)
            and getattr(self, "_declared_ordinary", False)
            and not state & _MOD_RELEASE
            and not self._is_spurious_zero_key_event(keyval, keycode, state)
        ):
            self._switch_sensitivity(False)
            trace = getattr(self, "_trace", None)
            if not self._sensitive and trace is not None:
                trace.emit(
                    "hard_stop", seq=0, transition="released", cause="deferred_reset"
                )

        # Sensitive field: hard stop BEFORE anything reads the key — no trace, no
        # surrounding-text read, no core call, and therefore no composing, no
        # transliteration, no prediction and no learning.  Returning False
        # hands the untouched key straight back to IBus for the client.
        if getattr(self, "_sensitive", False):
            if (
                getattr(self, "_content_type_key", None) is None
                and not getattr(self, "_undeclared_bypass_logged", False)
            ):
                log.warning(
                    "input bypassed while waiting for an undeclared content type "
                    "(structural event; no key content logged)"
                )
                self._undeclared_bypass_logged = True
            return False

        if keyval == IBus.KEY_Escape:
            if state & _MOD_RELEASE and getattr(self, "_literal_toggle_down", False):
                self._literal_toggle_down = False
                return True
            if state & _MOD_SUPER and not state & _MOD_RELEASE:
                if state & ~(_MOD_SUPER | 2 | 16):
                    return False  # other modified Escape chords belong to the desktop
                if not getattr(self, "_literal_toggle_down", False):
                    self._literal_toggle_down = True
                    self._set_literal_english(not self._literal_english, same_field=True)
                return True
        if self._literal_english:
            return False
        if getattr(self, "_qt_literal", False) or getattr(self, "_qt_pending_word", False):
            # A focus lookup that completes during typing cannot split a word
            # between the client and the predictor. Only the boundary is tracked.
            if not state & _MOD_RELEASE and not (0xFFE1 <= keyval <= 0xFFEE):
                self._discard_ambiguous_composition()
                if keyval in (IBus.KEY_space, IBus.KEY_Return, IBus.KEY_Tab, IBus.KEY_Escape):
                    self._qt_pending_word = False
                elif getattr(self, "_qt_probe_pending", False):
                    self._qt_pending_word = True
            return False
        if (
            getattr(self, "_direct_mode_switch_source", None) is not None
            and not state & _MOD_RELEASE
            and not self._is_spurious_zero_key_event(keyval, keycode, state)
        ):
            self._apply_capabilities()  # a held mode switch lands before this key
        direct = getattr(self, "_direct_delivery", False)
        if (
            direct
            and keyval in _DIRECT_PASSTHROUGH_KEYS
            and not state & (_MOD_RELEASE | _MOD_CONTROL | _MOD_ALT | _MOD_SUPER)
        ):
            # The key belongs to the client: deliver the word as typed (never
            # the undisplayed ghost), end it, then let the client act.
            self._direct_deliver_pending()
            self.do_reset()
            return False
        if direct and keyval in _DIRECT_SHORTCUT_MODIFIERS and not state & _MOD_RELEASE:
            # A prior ordinary commit must not make Alt+Tab look like the
            # editor refocusing after that commit, even with no pending text.
            # A bare modifier may be released with no shortcut: it must not
            # fix the script or emit text that triggers a DOM refocus.
            self._direct_commit_at = None
        if (
            direct
            and state & (_MOD_CONTROL | _MOD_ALT | _MOD_SUPER)
            and not state & (_MOD_RELEASE | _MOD_LEVEL3)
            and keyval != 0
            and keyval != 0xFE03  # ISO_Level3_Shift (AltGr)
            and not 0xFFE1 <= keyval <= 0xFFEE  # pure modifier keyvals
            and not self._direct_event_inert(keyval, keycode)
        ):
            # The actual editing chord is a boundary. Deliver before the client
            # acts, then retire all token state so edits cannot continue it.
            self._direct_commit_at = None
            if callable(getattr(self._core, "handoff_preedit_for_delivery", None)):
                self._direct_deliver_early("shortcut")
            else:
                # An older core cannot keep an early token open safely, but
                # this actual chord ends the word immediately in either case.
                self._direct_deliver_pending()
            self._direct_end_word()
            # This chord belongs to the client. Do not ask the core to
            # reinterpret it as text after the token has already ended.
            return False
        self._direct_key_active = True
        self._direct_key_press = not state & _MOD_RELEASE
        self._direct_key_backspace = (
            self._direct_key_press
            and keyval == IBus.KEY_BackSpace
            and not state & (_MOD_CONTROL | _MOD_ALT | _MOD_SUPER)
        )
        self._direct_key_inert = self._direct_event_inert(keyval, keycode)
        self._direct_key_semantic_char = False
        try:
            return self._process_key_event_impl(keyval, keycode, state)
        finally:
            self._direct_key_active = False
            self._direct_key_press = False
            self._direct_key_backspace = False
            self._direct_key_inert = False
            self._direct_key_semantic_char = False
            if not self._is_spurious_zero_key_event(keyval, keycode, state):
                self._direct_idle_rearm()  # every real key event restarts the pause

    def _process_key_event_impl(self, keyval: int, keycode: int, state: int) -> bool:
        """Handle an IBus key event via the Rust core.

        When a valid hardware scancode is available (keycode > 0), the event
        is routed through ``process_keycode()`` which enables the dual-buffer
        engine for layout-agnostic input.  Falls back to the keyval path
        (``handle_key()``) when keycode is unavailable.
        """
        # An explicit KDE BG selection bypasses automatic interpretation,
        # prediction, learning and content tracing. Retire any old owned
        # preedit once before forwarding the first ordinary keyboard key.
        if (
            not self._is_spurious_zero_key_event(keyval, keycode, state)
            and self._manual_layout_for_key(state)
        ):
            return False

        log.debug("key: keyval=0x%04X keycode=%d state=0x%04X", keyval, keycode, state)

        trace = getattr(self, "_trace", None)
        tracing = trace is not None and trace.enabled
        if tracing:
            trace.begin_keystroke()
            # Privacy: a printable key IS the typed text.  At structural
            # level only its class + script class are logged; the raw
            # keyname/keyval/keycode (all reconstruct the keystream) are
            # reserved for special keys or level=full.
            keyname = self._keyname(keyval)
            is_printable = len(keyname) == 1
            fields: dict[str, object] = {
                "mods": state,
                "is_release": bool(state & _MOD_RELEASE),
                "cursor_pos": self._surrounding_cursor_pos,
                "surrounding_text": self._surrounding_text,
                "key_class": "char" if is_printable else "special",
                "key_lang": lang_class(keyname) if is_printable else "empty",
            }
            if not is_printable or trace.level >= LEVEL_FULL:
                fields.update(keycode=keycode, keyval=keyval, keyname=keyname)
            trace.emit("key_in", **fields)

        if self._is_spurious_zero_key_event(keyval, keycode, state):
            self._note_spurious_zero_key()
            if tracing:
                trace.emit("core", verdict="consume_spurious")
            return True

        has_keycode_api = callable(getattr(self._core, "process_keycode", None))
        is_space = (
            keycode == 57
            if keycode > 0 and _HAS_CORE and has_keycode_api
            else keyval == IBus.KEY_space
        )
        key_release = bool(state & _MOD_RELEASE)  # IBUS_RELEASE_MASK
        pure_modifier = (
            keycode in (29, 42, 54, 56, 58, 97, 100, 125, 126)
            if keycode > 0 and _HAS_CORE and has_keycode_api
            else 0xFFE1 <= keyval <= 0xFFEE
        )
        if not key_release and not pure_modifier:
            # IBus returns its latest cached report and requests another update;
            # this is not a synchronous client query. Reconcile only at a key,
            # before capturing any prediction or word-learning attribution.
            self._awaiting_focus_key = False
            self._refresh_surrounding_text()
            reconcile = getattr(self._core, "reconcile_native_completion_word", None)
            cursor = getattr(self, "_surrounding_cursor_pos", None)
            anchor = getattr(self, "_surrounding_anchor_pos", None)
            if (callable(reconcile) and not self._waiting_for_native_report()
                    and reconcile(cursor is not None and anchor == cursor)):
                self._clear_native_report_wait()
                self._clear_language_choice()
                self._active_prediction = None
                collector = getattr(self, "_o1", None)
                if collector is not None:
                    collector.on_abandon()

        # Native editor completion needs client-owned text, not a live IBus
        # preedit. Ctrl+Space hands off only the typed prefix before forwarding
        # the original shortcut. It is not acceptance or a word boundary.
        # Caps/NumLock are incidental; every other modifier, including release,
        # must retain its existing route. Older fallback cores keep forwarding.
        if is_space and state & ~(2 | 16) == _MOD_CONTROL:
            handoff = getattr(self._core, "handoff_preedit_for_native_completion", None)
            reconcile = getattr(self._core, "reconcile_native_completion_word", None)
            if callable(handoff) and callable(reconcile):
                owned_before = self._core_native_completion_owned()
                generation = getattr(self, "_surrounding_report_generation", 0)
                actions = handoff()
                new_scope = owned_before is not True and bool(self._core_current_word())
                if new_scope:
                    self._native_report_barrier = generation
                elif not self._core_current_word():
                    self._clear_native_report_wait()
                self._clear_language_choice()
                # Let logical token resolution clear the content-type marker;
                # handing text to the client still leaves this word in flight.
                self._execute_actions(actions)
                self._active_prediction = None
                if (owned_before is not True
                        and getattr(self, "_surrounding_report_generation", 0) == generation):
                    self._sync_surrounding_text(None, None)
                collector = getattr(self, "_o1", None)
                if collector is not None:
                    collector.on_abandon()
                if tracing:
                    self._trace_key_result(keyval, False, actions, False, delivery_only=True)
                return False

        if not key_release:
            # Fail-safe input for do_set_content_type: a content type that
            # changes after the user has started typing into this context is
            # treated as a mid-composition switch even when no preedit is
            # currently visible (the dual buffer can hold state without one).
            self._keys_since_content_type = (
                getattr(self, "_keys_since_content_type", 0) + 1
            )

        native_owned_before = self._core_native_completion_owned()
        native_word_before = self._core_current_word() if native_owned_before else ""
        # Capture the word before a key that can terminate composition. Its
        # post-core token state distinguishes a word ending from delivery only.
        o1_pre_word = ""
        if getattr(self, "_o1", None) is not None and not key_release:
            is_digit_boundary = 0x30 <= keyval <= 0x39
            if (
                keyval in (IBus.KEY_Tab, IBus.KEY_space, IBus.KEY_Return)
                or self._is_punctuation_boundary(keyval)
                or is_digit_boundary
            ):
                o1_pre_word = self._core_current_word()
        pending_prediction = (
            dict(self._active_prediction)
            if self._active_prediction is not None
            else None
        )
        if pending_prediction is not None:
            pending_prediction["pre_key_word"] = self._core_current_word()
        choice_result = self._language_choice_key(keyval, state)
        if choice_result is not None:
            return choice_result

        # v0.5.0: prefer raw scancode path for dual-buffer layout-agnostic input.
        # GTK/Qt IBus clients already convert XKB codes to evdev before IPC.
        # Engine launch environment does not change that protocol; subtracting
        # 8 here again corrupts letters and special keys after early startup.
        # A native module satisfying the mandatory rewrite-capability API may
        # still lack the optional raw-scancode API. Keep its keyval path usable
        # instead of raising/consuming the browser's key event.
        if keycode > 0 and _HAS_CORE and has_keycode_api:
            actions = self._core.process_keycode(keycode, state)
            log.debug("actions (keycode): %s", actions)
            self._prepare_native_delivery(actions, native_owned_before, native_word_before)
            result = self._execute_actions(actions)
            self._remember_typed_keys(keyval, state, result)
            self._finalize_prediction_outcome(
                keyval, key_release, actions, pending_prediction
            )
            self._o1_notify(
                keyval, key_release, actions, pending_prediction, o1_pre_word,
                native_owned_before=native_owned_before,
            )
            if not key_release:
                self._refresh_language_choice()
            if tracing:
                self._trace_key_result(
                    keyval, key_release, actions, result,
                    delivery_only=native_owned_before is not False,
                )
            # Honor the core's forward/consume decision uniformly.  ``result`` is
            # False exactly when the core emitted a ForwardKey (key not
            # consumed).  A composing-edit backspace already returns no
            # ForwardKey, so it never reaches the application; keying off
            # ``preedit_was_active`` instead swallowed a core-*forwarded*
            # backspace whenever an anticipatory next-word ghost was showing,
            # so committed text could not be deleted.
            return result

        # Fallback: keyval path (backward compat, or when keycode is 0).
        orig_keyval = keyval
        # Convert legacy X11 keysyms (e.g. Cyrillic 0x06xx) to Unicode
        # codepoints so the Rust core sees them as Key::Char.
        if _HAS_IBUS and hasattr(IBus, "keyval_to_unicode"):
            uni = IBus.keyval_to_unicode(keyval)
            if uni and uni != "\0" and ord(uni) >= 0x80:
                keyval = ord(uni)
        # Fallback: Unicode-encoded keysyms (0x0100xxxx → extract codepoint)
        if keyval >= 0x01000000 and keyval <= 0x0110FFFF:
            keyval = keyval & 0x00FFFFFF
        if keyval != orig_keyval:
            try:
                ch_repr = chr(keyval)
            except (ValueError, OverflowError):
                ch_repr = f"\\u{keyval:04X}"
            log.debug(
                "keysym converted: 0x%04X → 0x%04X (%s)", orig_keyval, keyval, ch_repr
            )
        # Match PyO3 keyval_to_key after the same keysym normalization.
        # A semantic Char is already typed by the client: its ForwardKey
        # continues the token rather than moving the caret. Space/Return and
        # unsupported symbols retain their own boundary/forwarding behavior.
        self._direct_key_semantic_char = (
            0x21 <= keyval <= 0x7E
            or 0xA0 <= keyval <= 0xEFFF and not 0xD800 <= keyval <= 0xDFFF
        )
        actions = self._core.handle_key(keyval, state)
        log.debug("actions: %s", actions)
        self._prepare_native_delivery(actions, native_owned_before, native_word_before)
        result = self._execute_actions(actions)
        self._remember_typed_keys(orig_keyval, state, result)
        self._finalize_prediction_outcome(
            keyval, key_release, actions, pending_prediction
        )
        self._o1_notify(
            keyval, key_release, actions, pending_prediction, o1_pre_word,
            native_owned_before=native_owned_before,
        )
        if not key_release:
            self._refresh_language_choice()
        if tracing:
            self._trace_key_result(
                keyval, key_release, actions, result,
                delivery_only=native_owned_before is not False,
            )
        # Honor the core's forward/consume decision uniformly (see the keycode
        # path above): return ``result`` rather than swallowing a
        # core-forwarded backspace on mere ``preedit_was_active``.
        return result

    # -----------------------------------------------------------------------
    # IBus lifecycle callbacks.
    # -----------------------------------------------------------------------
    def _cancel_qt_focus_lookup(self) -> None:
        cancel = getattr(self, "_cancel_konsole_probe", None)
        if cancel is not None:
            cancel()
        self._cancel_konsole_probe = None
        self._qt_probe_pending = False

    def _discard_ambiguous_composition(self) -> None:
        if not getattr(self, "_discard_on_ambiguous_input", False):
            return
        self._discard_on_ambiguous_input = False
        self._direct_mode_switch_cancel()
        was_sensitive = getattr(self, "_sensitive", False)
        self._switch_sensitivity(was_sensitive)
        if not was_sensitive and self._sensitive:
            self._declared_ordinary = True

    def _begin_focus(self, path: str | None, client: str | None) -> None:
        self._cancel_qt_focus_lookup()
        token = self._focus_token = object()
        self._focus_path = path
        self._anonymous_focus = not client
        self._anonymous_withdrew_surrounding = False
        # Cached caps are provisional until this focus sends its own report.
        self._client_owns_preedit_blur = client == "gtk3-im:chrome" or (
            self._anonymous_focus and getattr(self, "_caps_known", False)
            and not self._caps & _CAP_SURROUNDING_TEXT
        )
        self._update_completion_display()
        self._qt_literal = client in (None, "", "Qt", "QIBusInputContext")
        self._qt_pending_word = False
        self._discard_on_ambiguous_input = self._qt_literal and (
            self._composition_in_flight() or bool(getattr(self, "_direct_pending", ""))
        )
        if self._qt_literal:
            # The daemon can cache plain FocusIn for this engine name, even
            # after an engine replacement. Qt also reports only a toolkit ID.
            self._qt_probe_pending = True
            try:
                from ibus.konsole_focus import probe_konsole
            except ImportError:
                from konsole_focus import probe_konsole

            def resolved(active: bool | None) -> None:
                if getattr(self, "_focus_token", None) is token:
                    self._qt_probe_pending = False
                    self._qt_literal = active is not False
                    if self._qt_literal:
                        self._discard_ambiguous_composition()
                    else:
                        self._discard_on_ambiguous_input = False
                        if not self._input_bypassed():
                            self._update_language_choice_support()

            self._cancel_konsole_probe = probe_konsole(resolved)
        self._focus_in_common()

    def do_focus_in_id(self, object_path: str, client: str) -> None:
        self._begin_focus(object_path, client)

    def do_focus_out_id(self, object_path: str) -> None:
        if object_path == getattr(self, "_focus_path", None):
            self.do_focus_out()

    def do_focus_in(self) -> None:
        if getattr(self, "_has_session_bus", False):
            self._begin_focus(None, None)
        else:
            self._focus_in_common()

    def _focus_in_common(self) -> None:
        self._awaiting_fresh_surrounding = True
        self._awaiting_focus_key = True
        self._publish_literal_property()
        if getattr(self, "_direct_refocus_source", None) is not None:
            self._direct_refocus_cancel()  # the editor refocused: the word goes on
        self._clear_native_report_wait(lifecycle=True)
        self._init_kde_layout_observer()
        self._clear_language_choice()
        self._core.focus_gained()
        if self._input_bypassed():
            # Never pull a sensitive field's contents into the core.  Nor is
            # an owed release retried here: IBus sends FocusIn BEFORE the new
            # context's ContentType, so the declaration in hand may still be
            # the previous field's.
            return
        # FocusIn arrives before ContentType. The first ordinary key will
        # request current surrounding text once both declarations are settled.
        self._refresh_language_choice_route()
        self._update_language_choice_support()

    def do_focus_out(self) -> None:
        self._literal_spelling = ""
        self._focus_token = self._focus_path = None
        self._cancel_qt_focus_lookup()
        self._awaiting_focus_key = True
        self._literal_toggle_down = False
        self._clear_native_report_wait(lifecycle=True)
        self._clear_language_choice()
        # The sensitivity declaration deliberately SURVIVES focus-out, because a
        # sticky flag is the correct mirror of how IBus actually delivers
        # ContentType.
        #
        # `ibus_input_context_set_content_type` is deduplicated against the
        # proxy's cached property — verified by disassembling the installed
        # libibus-1.0.so.5, whose call sequence is
        # g_dbus_proxy_get_cached_property -> g_variant_new -> g_variant_equal
        # -> (only when unequal) g_dbus_proxy_call -> set_cached_property.  The
        # daemon does the same in bus/engineproxy.c, and libibus drops a Set
        # equal to the value this engine object last stored.  So the engine is
        # told the content type only when it CHANGES relative to what it was
        # last told.
        #
        # Clearing the flag here would desynchronise us from that cache and
        # re-open the exact hole this feature exists to close: leave a password
        # field, come back to the SAME field, the pushed (PASSWORD, 0) equals
        # the cache, the Set is suppressed, do_set_content_type never fires, and
        # the password flows into the dual buffer, the predictor,
        # learn()/learn_oov_word() and the trace.
        #
        # Stickiness does not strand correctly declaring clients either:
        # BusInputContext holds per-context purpose/hints defaulting to
        # FREE_FORM (0, 0) and pushes them at every focus-in, so an ordinary
        # field — even in a client that never declares — pushes a value that
        # DIFFERS from (PASSWORD, 0); do_set_content_type(0, 0) then clears
        # sensitivity.
        #
        # Only the in-flight keystroke counter is a genuinely per-context value.
        self._keys_since_content_type = 0
        if not self._input_bypassed():
            # Under the hard stop the core is never flushed.  focus_lost()
            # commits AND learns the in-flight word, and while the stop is
            # armed that word can only be residue a refused reset left behind:
            # the previous field's word, or keys typed into this secret field
            # before its declaration arrived.  It stays unflushed; the stop is
            # released only after a successful reset, which discards it.
            if getattr(self, "_direct_delivery", False):
                if not self._direct_refocus_hold():
                    # ibus-daemon has already moved its focus when this runs, so
                    # a flushed tail could land in the next window.  The
                    # delivered part stays; an undelivered hypothesis is dropped
                    # like a cleared preedit.
                    self._direct_trace_drop("focus_out")
                    self._direct_end_word()
            elif getattr(self, "_client_owns_preedit_blur", False):
                # Chrome finalizes its own composing range on a DOM focus
                # change. By the time IBus reports FocusOut, CommitText can
                # already target the next field, including a password field.
                # Retire the old composition without sending it or learning
                # a word whose completion the engine cannot confirm.
                self._preedit_active = False
                self._switch_sensitivity(False)
                if self._sensitive:  # Retry a refused reset before the next ordinary key.
                    self._declared_ordinary = True
            else:
                actions = self._core.focus_lost()
                self._execute_actions(actions)
        if getattr(self, "_direct_refocus_source", None) is None:
            self._direct_clear()  # the core's word has ended either way
        self._active_prediction = None
        collector = getattr(self, "_o1", None)
        if collector is not None:
            collector.on_abandon()
        self._sync_surrounding_text(None, None)
        # Idle point: flush any buffered trace events off the hot path.
        trace = getattr(self, "_trace", None)
        if trace is not None and trace.enabled:
            trace.flush()
        # Debounced auto-save: persist personal profile at most once per 60s.
        now = time.monotonic()
        if now - self._last_save >= 60.0:
            try:
                self._core.save_personal()
                self._last_save = now
            except OSError:
                log.warning("smartkey: failed to save personal profile", exc_info=True)

    @staticmethod
    def _cancel_safe(actions: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Strip text-producing actions from a CANCEL path.

        IBus ``Reset`` and ``Disable`` mean *discard the composition*. The
        preedit is rendered with ``PREEDIT_CLEAR``, so those characters were
        never in the application; a ``commit``/``replace`` here would turn the
        user's cancel into an insertion.

        The core is expected to return no such action on this path, and a
        regression test pins that. This filter is the second lock: the core and
        this adapter live in separate worktrees, and the defect this guards
        against was invisible to either one's test suite alone — it appeared
        only when both changes were replayed together. Neither side can
        reintroduce it on its own now.
        """
        dropped = [a for a in actions if a[0] in ("commit", "replace")]
        if dropped:
            log.warning(
                "smartkey: dropped %d text-producing action(s) on a cancel path; "
                "the core should not emit these from reset()",
                len(dropped),
            )
        return [a for a in actions if a[0] not in ("commit", "replace")]

    def do_reset(self) -> None:
        self._clear_native_report_wait(lifecycle=True)
        self._clear_language_choice()
        # Composition boundary, not a context boundary: the declared content
        # type survives (see do_focus_out).
        self._keys_since_content_type = 0
        self._direct_trace_drop("reset")
        actions = self._cancel_safe(self._core.reset())
        self._execute_actions(actions)
        self._direct_clear()  # the core's word has ended
        self._active_prediction = None
        collector = getattr(self, "_o1", None)
        if collector is not None:
            collector.on_abandon()
        self._sync_surrounding_text(None, None)
        trace = getattr(self, "_trace", None)
        if trace is not None and trace.enabled:
            trace.flush()

    def do_destroy(self) -> None:
        self._focus_token = None
        self._cancel_qt_focus_lookup()
        self._instances.discard(self)
        self._direct_idle_cancel()  # never type into a context after destroy
        self._direct_refocus_cancel()
        self._direct_mode_switch_cancel()
        observer = getattr(self, "_kde_layout", None)
        self._kde_layout = None
        if observer is not None:
            observer.close()
        destroy = getattr(super(), "do_destroy", None)
        if callable(destroy):
            destroy()

    def do_enable(self) -> None:
        pass  # Rust core handles enabled state via kill switch.

    def do_disable(self) -> None:
        self._clear_native_report_wait(lifecycle=True)
        self._clear_language_choice()
        # Same asymmetry as do_reset: an IME switch inside a password box must
        # not drop that box's declaration — and, like do_reset, this is a cancel
        # path, so no text may be produced from it.
        self._keys_since_content_type = 0
        self._direct_trace_drop("disable")
        actions = self._cancel_safe(self._core.reset())
        self._execute_actions(actions)
        self._direct_clear()  # the core's word has ended
        self._active_prediction = None
        collector = getattr(self, "_o1", None)
        if collector is not None:
            collector.on_abandon()
        self._sync_surrounding_text(None, None)
        trace = getattr(self, "_trace", None)
        if trace is not None and trace.enabled:
            trace.flush()
        # Save personal profile on engine disable (session end).
        try:
            self._core.save_personal()
        except OSError:
            log.warning("smartkey: failed to save personal profile", exc_info=True)

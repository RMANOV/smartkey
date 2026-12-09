# SmartKey

[![CI](https://github.com/RMANOV/smartkey/actions/workflows/ci.yml/badge.svg)](https://github.com/RMANOV/smartkey/actions/workflows/ci.yml)

**Rust-powered predictive keyboard engine with word-by-word smart suggestions, CVM streaming adaptation, and cross-platform input method integration.**

All prediction happens in pure Rust. Zero network. Zero cloud. Sub-millisecond predictions. Your typing patterns never leave your machine.

## Platform Support

| Platform | Framework | Status | Crate |
|----------|-----------|--------|-------|
| Linux | IBus | Production | `smartkey-py` (PyO3) |
| Windows | TSF (Text Services Framework) | In Development | `smartkey-win` |
| macOS | Input Method Kit | In Development | `smartkey-mac` |

### Windows pilot status

The Windows standalone package is an **experimental pre-release candidate**, not a daily-ready input method. An administrator explicitly installs the shared COM/TSF service once; the intended user then installs, enables, disables or removes their own setup without elevation. User setup copies only missing public starter data and adds a reversible login entry and Start menu commands. Personal data is preserved and never packaged. See the [Windows installation and removal instructions](crates/smartkey-win/packaging/README-WINDOWS.md).

The candidate includes the shared-core changes through 31 October 2026, while retaining its Windows composition and Unicode replacement handling. Native Windows CI checks the frozen payload, elevated machine setup/removal, and maintenance under an actual nonadministrator account. Those checks establish installation behavior only: interactive typing, Win+Space, real logon and application-specific behavior still require a Windows desktop pilot. A successful build alone does not establish those results.

The Rust core (`smartkey-core`) is platform-agnostic — all prediction logic and key event state machine are shared. Each platform crate is a thin adapter (~200-400 LoC) that bridges OS input events to the shared `InputMethodCore`.

---

## The Problem

Every predictive keyboard on desktop Linux falls into one of two traps:

1. **Copilot-style paragraph completion** — generates walls of text you didn't ask for, interrupts your flow, and hallucinates context. Great for boilerplate, terrible for actual writing.

2. **Dumb autocomplete** — matches prefixes against a static dictionary with no context awareness. Suggests "hello" when you clearly mean "helicopter" because you just typed "apache".

There's a gap: **word-by-word suggestions that understand context**, adapt to *your* vocabulary, and respond faster than you can blink.

---

## The Solution

SmartKey is a system-wide IBus input method engine that predicts the **next word** — not the next paragraph. It uses a 3-stage ensemble of classical statistical models, each contributing a different signal:

```
Keystroke → "hel"

Stage 1: N-gram Prefix Match ─────────────── ~140μs (1K corpus)
  └─ Character trie returns: ["hello", "help", "helmet", "helium"]

Stage 2: Markov Context Weighting ─────────── < 130ns
  └─ P(word | prev_words) via Katz backoff: λ₁·P₃ + λ₂·P₂ + λ₃·P₁

Stage 3: CVM Personal Boost ──────────────── < 200ns
  └─ Streaming cardinality estimator boosts YOUR frequent words

Final: α·corpus + β·markov + γ·personal ──── < 200μs (1K corpus)
  └─ "hello" (87%) → ghost text appears inline
```

---

## Architecture

```
┌─────────────────────────────────────────────────────┐
│                  smartkey-core (Apache 2.0)          │
│  ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌────────┐ │
│  │ NgramTrie│ │ Markov   │ │ CVM      │ │Ensemble│ │
│  └──────────┘ └──────────┘ └──────────┘ └────────┘ │
│  ┌────────────────────────────────────────────────┐ │
│  │ InputMethodCore                                │ │
│  │  - key event state machine                     │ │
│  │  - ghost text lifecycle                        │ │
│  │  - word commit + context tracking              │ │
│  │  - returns Action list (platform-neutral)      │ │
│  └────────────────────────────────────────────────┘ │
└─────────────┬──────────────┬──────────────┬─────────┘
              │              │              │
    ┌─────────▼───┐  ┌──────▼──────┐  ┌───▼──────────┐
    │ smartkey-py  │  │ smartkey-win│  │ smartkey-mac  │
    │ (PyO3+IBus)  │  │ (TSF/COM)  │  │ (IMK/Swift)  │
    │ GPL 3.0      │  │ GPL 3.0    │  │ GPL 3.0      │
    │ Linux        │  │ Windows    │  │ macOS         │
    └──────────────┘  └────────────┘  └───────────────┘
```

**5 layers, each independently testable:**

| Layer | Tech | Responsibility |
|---|---|---|
| InputMethodCore | Rust | Key dispatch, ghost text lifecycle, context tracking |
| Platform Adapters | PyO3 / COM / C FFI | Translate OS events ↔ Action list |
| Prediction Engine | Rust | N-gram lookup, Markov scoring, ensemble |
| Learning Layer | CVM (JSON persistence) | Personal vocabulary, adaptive memory |
| UI | IBus Panel / TSF / IMK | Ghost text overlay, floating popup |

---

## The Math

### N-gram Trie with Frequency Ranking

Character-level trie (not byte-level) for native UTF-8/Cyrillic support. Prefix search returns candidates sorted by corpus frequency in O(k) where k is the number of characters in the prefix.

### Markov Chain with Katz Backoff

Interpolated trigram language model:

```
score = λ₁ · P(word | w₋₂, w₋₁)     trigram
      + λ₂ · P(word | w₋₁)           bigram
      + λ₃ · P(word)                  unigram

where λ₁ = 0.6, λ₂ = 0.3, λ₃ = 0.1 (default, configurable)
```

When context is missing, weights are redistributed proportionally — no hard fallback discontinuities.

### CVM Streaming Cardinality Estimator

Based on the Chakraborty–Vinodchandran–Meel (CVM) algorithm for counting distinct elements in a stream using **O(log N) memory**.

The key insight: CVM's probabilistic coin-flip eviction is a natural **vocabulary decay mechanism**. Words you stop typing get probabilistically evicted during new rounds. Words you keep typing survive (higher frequency → more copies → harder to fully evict). This gives you **automatic vocabulary adaptation** without timestamps, TTLs, or explicit forgetting logic.

```rust
// After 1000 typing sessions:
cvm.frequency_score("function")   // → 64.0  (survived 6 rounds — you're a programmer)
cvm.frequency_score("synergy")    // → 0.0   (evicted — you stopped writing corporate email)
```

**Planned extension — zero-config language detection:** Per-language CVM counters could track vocabulary cardinality. The counter with the lowest round count (least memory pressure) would be the best language match — enabling automatic mid-sentence language switching.

### Ensemble Scorer

Three signals blended with configurable weights:

```
final_score = α · corpus_frequency   (how common in the language)
            + β · markov_context     (how likely given recent words)
            + γ · cvm_personal       (how often YOU type this word)
```

The γ weight is what makes SmartKey learn *you*. After a week of coding, "async" outranks "assistant" even though "assistant" is more common in English.

---

## Quick Start

### Build the Rust core

```bash
git clone https://github.com/RMANOV/smartkey.git
cd smartkey
cargo build --release
```

### Build a corpus

```bash
# From any text file (your emails, documents, code comments...)
python3 corpus/build_corpus.py ~/Documents/*.txt -o ~/.config/smartkey/corpus.json --min-freq 2
```

### Build the PyO3 wheel

```bash
repo_root="$(pwd -P)"
build_sha="$(git -C "$repo_root" rev-parse --verify HEAD)"
test -z "$(git -C "$repo_root" status --porcelain=v1 --untracked-files=normal)"
build_stage="$(mktemp -d /tmp/smartkey-build.XXXXXXXX)"
python3 -m venv "$build_stage/venv"
"$build_stage/venv/bin/python" -m pip install maturin
mkdir -p "$build_stage/wheels"

SMARTKEY_BUILD_GIT_SHA="$build_sha" \
SMARTKEY_BUILD_GIT_DIRTY=0 \
"$build_stage/venv/bin/maturin" build \
  --manifest-path "$repo_root/crates/smartkey-py/Cargo.toml" \
  --release --locked \
  --interpreter "$build_stage/venv/bin/python" \
  --out "$build_stage/wheels"
```

Do not use `maturin develop` against an environment used by a running
SmartKey engine, and never replace its native `.so` while a SmartKey process
maps it. A live upgrade must first select a verified fallback input engine,
stop and verify the old SmartKey PID is gone, preserve a rollback wheel,
install the isolated wheel, start a new PID, and verify that the wheel,
installed file, and mapped inode have the same SHA-256.

### Register with IBus (initial installation only)

```bash
mkdir -p ~/.local/share/ibus/component/
cp ibus/smartkey.xml ~/.local/share/ibus/component/
# Select "SmartKey Predictive" in IBus settings
```

For an upgrade, do not perform a global `ibus restart`; recycle only the
SmartKey engine after switching to a fallback keyboard so the native artifact
cannot be replaced underneath a live process.

---

## Interaction Model

**Ghost text** — the top prediction appears as dimmed text inline:

```
Ето така се пише ░hello░
                  ▲
                  │ Tab = accept entire word
                  │ → = accept one character
                  │ Esc = dismiss
```

**Language choices on Linux (IBus)** — when both whole-word readings are
ambiguous, the client or IBus panel offers the current reading first and the
alternate reading second. Use `↑`/`↓`, then `Tab`, to commit the selected word.
`Space` keeps the current reading; `Esc` hides the choices for that word.
Without an explicit row selection, `Tab` continues to accept the inline ghost
completion. This chooser uses keyboard selection and requires a usable lookup
panel and an ordinary text field.

**Alt-hold popup** (planned) — alternatives with confidence scores:

```
┌─────────────────────────┐
│ 1. hello    (87%)       │
│ 2. help     (62%)       │
│ 3. helmet   (31%)       │
│ 4. held     (28%)       │
│ 5. helium   (15%)       │
└─────────────────────────┘
```

**Literal English on Linux (IBus).** With the desktop keyboard layout set to US,
press `Super+Esc` in a regular text field, or check **Literal English** in the
SmartKey input-method menu. The mode lasts across windows in the running engine.
Letters, punctuation, shortcuts and surrounding text bypass prediction,
transliteration and learning. Press the shortcut again in a regular field, or
uncheck the menu item, to resume automatic English/Bulgarian typing. Switching
with the shortcut keeps the current typed prefix in the focused field. Text
already committed stays as shown. The desktop layout controls the characters
produced by the keyboard.

Terminals that report the IBus `TERMINAL` purpose automatically use literal
input. On Linux, Qt Konsole windows are also recognized through their own
window activation metadata when the session bus is available. While the
focused window is being identified, typing remains literal through the next
word boundary. Declared password, PIN and private fields always bypass
SmartKey. For other terminals or web-based consoles that present a generic
text field, select Literal English before entering commands or credentials.

**Chrome editors on Linux.** In Auto mode, SmartKey keeps English/Bulgarian
language detection. For Chrome's GTK 3 input context it keeps suggested
suffixes out of the editable text. An ordinary Tab navigates. A separate
language-choice menu, if enabled, still accepts a row you explicitly selected.
Chrome can finalize a visible composition when focus moves or a web app
recreates the editor. SmartKey discards its copy at that boundary, so an
unfinished word from the old field cannot be inserted into the next one.
If an older IBus session omits the client name, SmartKey applies this rule
when the client reports that it cannot supply surrounding text. An anonymous
client that consistently reports surrounding-text support follows the ordinary
editor behavior. Literal English passes each keystroke through immediately.

---

## Configuration

`~/.config/smartkey/smartkey.json`:

```json
{
    "enabled": true,
    "ghost_text": true,
    "max_candidates": 5,
    "min_prefix_length": 2,
    "kill_switch": "Super+Escape",
    "weights": {
        "corpus": 0.4,
        "markov": 0.4,
        "personal": 0.2
    },
    "languages": ["en", "bg"]
}
```

Changes require engine restart.

---

## Language Support

| Language | Status | Corpus Source |
|---|---|---|
| English | Built-in | Google Web 1T (planned) |
| Bulgarian | Built-in | BG web corpus (planned) |
| Any other | Auto-learn | CVM detects new languages automatically |

The engine is language-agnostic by design. The character-level trie handles any UTF-8 script. Adding a language is just adding a corpus file.

---

## Performance Targets

| Metric | Target | Actual (Criterion) |
|---|---|---|
| Full predict (1K corpus) | < 10ms | **137 µs** |
| Full predict (10K corpus) | < 10ms | **1.74 ms** |
| Markov trigram scoring | < 1μs | **125 ns** |
| CVM frequency score | < 100ns | **151 ns** |
| Fuzzy search (1K, 1-edit) | < 1ms | **505 µs** |
| Personal profile save/load | < 1ms | **62.5 µs** |
| Ghost text render latency | < 10ms | Platform-dependent |

---

## Test Suite

```
411 tests across 33 modules + integration suites:

  input              47 tests  (key dispatch, ghost text, kill switch, focus lifecycle)
  ensemble           28 tests  (4-signal scoring, personal boost, fuzzy discount, config)
  cvm                23 tests  (streaming counter, decay, snapshots, probabilistic eviction)
  ngram              22 tests  (trie operations, Cyrillic, prefix search, fuzzy matching)
  dual_buffer        18 tests  (layout-agnostic input, lock, flip detection, prior hints)
  lang_detect        18 tests  (trigram classifier, EMA, instant detection, momentum)
  frustration        13 tests  (rapid-delete, reject, abandon signals)
  caps               12 tests  (smart capitalisation, proper nouns)
  markov             11 tests  (bigram/trigram probability, Katz backoff)
  ffi_protocol       11 tests  (action encoding/decoding, composing, replace)
  light_profile      11 tests  (profile snapshots)
  tech_vocab         10 tests  (tech term scoring, FastCoding regime)
  typing_regime       9 tests  (regime detection: FastCoding/Normal/Chat)
  keymap              9 tests  (scancode mapping, QWERTY/BG Phonetic)
  correction_memory   9 tests  (correction tracking)
  calibration         8 tests  (confidence calibration, score→probability)
  kneser_ney          8 tests  (KN smoothing, discount estimation)
  ppm                 8 tests  (PPM character-level model)
  hedge               8 tests  (Exp3 adaptive weight mixer)
  bpe                 7 tests  (BPE tokenizer, OOV fallback)
  eval                7 tests  (prediction metrics, acceptance tracking)
  cache               7 tests  (prediction cache, invalidation)
  session_cache       6 tests  (burstiness tracking)
  context_sampler     6 tests  (context sampling, surrounding text)
  lang_cvm            5 tests  (per-language CVM tracks)
  bg_morphology       5 tests  (Bulgarian morphological grouping)
  personal            4 tests  (profile persistence, JSON round-trip)
  paths               4 tests  (cross-platform config/corpus path resolution)
  mac                 4 tests  (keycode mapping, FFI lifecycle, trigram, corpus)
  lang_model          3 tests  (per-language model bank)
  corpus              3 tests  (JSON round-trip, load into engine, dropped entries)
  collocation         3 tests  (collocation detection, PMI)
  integration        34 tests  (full pipeline, virtual typer, FFI contracts)
```

---

## Project Structure

```
smartkey/
├── Cargo.toml                    # Workspace root (4 crates)
├── crates/
│   ├── smartkey-core/            # Rust prediction engine + state machine
│   │   └── src/
│   │       ├── input.rs          # InputMethodCore (cross-platform state machine)
│   │       ├── paths.rs          # Platform-aware config/corpus paths
│   │       ├── cvm.rs            # CVM streaming counter
│   │       ├── ngram.rs          # N-gram trie + prefix search
│   │       ├── markov.rs         # Markov chain + Katz backoff
│   │       ├── prefix.rs         # Aho-Corasick prefix matcher
│   │       └── ensemble.rs       # SmartKeyEngine (ties it all together)
│   ├── smartkey-py/              # PyO3 Python bindings (Linux)
│   ├── smartkey-win/             # Windows TSF adapter
│   │   └── src/
│   │       ├── tsf.rs            # ITfTextInputProcessorEx + ITfKeyEventSink
│   │       ├── display.rs        # Ghost text display attributes
│   │       ├── config.rs         # Windows paths + COM GUIDs
│   │       └── register.rs       # COM/TIP registration helper
│   └── smartkey-mac/             # macOS IMK adapter
│       ├── src/lib.rs            # C FFI exports for Swift
│       └── swift/SmartKeyIME/    # Swift IMKInputController
├── ibus/                         # IBus engine (thin Python adapter)
│   ├── smartkey_engine.py        # IBus.Engine → InputMethodCore bridge
│   ├── main.py                   # Daemon entry point
│   └── smartkey.xml              # Component descriptor
├── corpus/                       # Corpus tools
│   └── build_corpus.py           # Text → JSON n-gram extractor
└── config/
    └── smartkey.json             # Default configuration
```

---

## Prior Art & Inspiration

SmartKey builds on algorithms proven in production across other projects:

- **Aho-Corasick multi-pattern matching** — from [rust_search_tools_for_linux](https://github.com/RMANOV/rust_search_tools_for_linux), where it powers grep-like text search across millions of files
- **Particle filter state estimation** — from [particle-filter-rs](https://github.com/RMANOV/particle-filter-rs), where sequential Bayesian inference tracks regime changes in financial data
- **CVM cardinality estimation** — from [Number-of-Unique-Elements-Prediction](https://github.com/RMANOV/Number-of-Unique-Elements-Prediction), adapted from streaming analytics to personal vocabulary tracking
- **Fuzzy string matching** — from [fuzzy-match-visual](https://github.com/RMANOV/fuzzy-match-visual), where Levenshtein distance and SequenceMatcher provide typo correction foundations
- **FTS5 BM25 search** — from [sqlite-memory-mcp](https://github.com/RMANOV/sqlite-memory-mcp), where tiered scoring ranks knowledge graph entities

---

## Roadmap

### Cross-platform
- [x] **InputMethodCore** — extract platform-agnostic state machine to Rust
- [x] **Windows TSF scaffold** — COM skeleton with ITfTextInputProcessorEx
- [x] **macOS IMK scaffold** — C FFI + Swift IMKInputController
- [ ] Windows TSF full implementation (composition, display attributes)
- [ ] macOS IMK full implementation (marked text, candidate window)
- [ ] Windows installer (MSI)
- [ ] macOS .app bundle + DMG

### Engine
- [x] Benchmark suite (Criterion) with latency targets
- [ ] Memory-mapped binary corpus format (mmap, no JSON parse at startup)
- [ ] GTK4 popup panel for Alt-hold alternatives
- [ ] SQLite persistence for CVM personal vocabulary
- [x] Pre-built English and Bulgarian corpus packages
- [x] Typo correction via Levenshtein distance (fuzzy prefix matching)
- [ ] Mobile port (Android IME via JNI)

---

## License

Dual-licensed:

- **`smartkey-core`** (Rust library) — [Apache 2.0](LICENSE-APACHE). Embed it in your own keyboard, IDE plugin, or WASM app.
- **Everything else** (IBus engine, corpus tools, PyO3 bridge) — [GPL 3.0](LICENSE-GPL). Derivative works must stay open.

See [LICENSE](LICENSE) for details.

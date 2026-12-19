# Anywhere v0.3.0 | Terminal design system

**Default · Prism**   /   Python 3.10+   /   Windows Terminal & PowerShell, Linux & Kali, macOS

The first question on screen is “Who can change this workspace?” The next is “Which step owns this file?” Keep permission, actor, target and outcome readable even in a copied transcript. These are proposed UI contracts. Sample IDs, models, paths and counts are illustrative.

## 01   Identity and rhythm

Use a dark canvas with one bright selection. Use the supplied faceted A as the app icon reference. Keep its sharp apex, triangular opening, folded crossbar, cyan-to-blue left leg and violet-to-magenta right leg on a rounded graphite tile. The icon stays consistent across themes. In the terminal use a single Λ in accent_brand or A in ASCII beside the name. No image protocols, custom fonts, gradients, blinking labels or decorative boot animation.

Use JetBrains Mono or Cascadia Code for previews, 16 px type on a 21 px baseline. In production inherit font, size, cursor and background. Bold only the product name, phase and selected command. Use sentence case for actions, uppercase for actors. Keep metadata quieter than results. Two spaces per nesting level, maximum two levels. Use one empty line between phases and none between tools, between prompt and menu, or inside a card. Remove empty lines first when short on space.

## 02   Color contract

256 values are xterm indices. 16 values are SGR parameters. Background entries use background parameters. Actual indexed colors follow the user's terminal palette.

| Token | sRGB | 256 | 16 | Use |
|---|---|---:|---:|---|
| bg_surface | #0B0C16 | 232 | 40 | Reference dark canvas |
| border_muted | #626B86 | 60 | 90 | Rules only |
| text_primary | #F2EFFF | 255 | 97 | Values, input |
| text_muted | #A7ACC2 | 146 | 37 | Hints, secondary details |
| accent_brand | #B39AFF | 141 | 95 | Mark, prompt |
| role_planner | #C69AFF | 177 | 95 | Investigation and plan |
| role_worker | #69E4F4 | 81 | 96 | Execution |
| role_reviewer | #FFD277 | 222 | 93 | Planner reviewing |
| status_ok | #85E6AD | 121 | 92 | Online, done, passed |
| status_warn | #FFB55C | 215 | 33 | Waiting, retry |
| status_err | #FF858F | 210 | 91 | Failed, blocked |
| steer_urgent | #FF78B6 | 211 | 95 | Urgent instruction |
| dropdown_selected | #332857 | 236 | 44 | Full selected row behind primary text |

Use ESC[38;2;R;G;Bm or ESC[38;5;Nm for foreground, 48 for background. Reset with ESC[0m before line end and before relinquishing the terminal. Prefer truecolor when COLORTERM advertises truecolor or 24bit, then TERM containing 256color, then 16 on a VT console. Inherit the canvas unless explicitly themed. On unknown light backgrounds prefer default foreground and reverse selection. Keep the pointer even with reverse video. Nonempty NO_COLOR disables all SGR including bold and inverse.

### Three bundled themes

Ship exactly three read-only presets. Prism is the first-run default. Preserve the same geometry, labels, healthy green indicator, warning and failure meanings across themes. A color change must never move the prompt. All presets use the preceding Prism table as a base. Each override below is hex / xterm index / SGR.

| Token | Prism · blue and violet | Frost · cool teal | Ember · warm amber |
|---|---|---|---|
| bg_surface | #0B0C16 / 232 / 40 | #06191E / 233 / 40 | #17110D / 233 / 40 |
| accent_brand | #B39AFF / 141 / 95 | #67E8EF / 87 / 96 | #FFD275 / 222 / 93 |
| border_muted | #626B86 / 60 / 90 | #47767C / 66 / 90 | #866649 / 95 / 90 |
| role_planner | #C69AFF / 177 / 95 | #A6BCFF / 147 / 94 | #E9ADFF / 183 / 95 |
| role_worker | #69E4F4 / 81 / 96 | #66EED4 / 86 / 96 | #83E4D1 / 116 / 96 |
| dropdown_selected | #332857 / 236 / 44 | #08474B / 23 / 46 | #503319 / 58 / 43 |

For SGR 46 or 43 use foreground 30 on the selected row. Use 97 on 44. Keep the pointer visible even if colors coincide. At startup and on exposure changes always show endpoint and tunnel.

### Theme picker and persistence

Register /theme in the existing slash registry. Its argument completion lists bundled IDs first and custom IDs alphabetically. Include a Theme field in setup step 5 above Save profiles. Stage it until setup commits.

```text
❯ /theme
  Theme                         Preview
❯ Prism    active · default     ◆ PLANNER   Investigate scope
  Frost                         ▶ WORKER    Run checks
  Ember                         ✓ 8 passed  ! retry 1/2
  ↑↓ preview · Enter apply · Esc cancel
```

- /theme opens the picker on the active ID. Up/Down wraps and previews immediately in the owned live rows. Tab completes a typed ID. Enter applies and saves. Esc or Ctrl+C restores the pre-preview palette and editor state. Under 80 columns stack the sample below the list. Under 40 show one option and position. Keep urgent events visible throughout.
- /theme frost applies and persists directly. /theme list prints IDs with active and saved labels. /theme reset selects prism and keeps custom files. /theme reload rereads the current theme from disk without changing the saved ID.
- /theme new dusk copies the current resolved colors into a new editable file, sets extends to the active preset or its bundled parent, and prints its path. Never overwrite an existing ID. Use /theme dusk to activate it. A hand-written sparse file follows parent updates for all omitted fields.
- anywhere --theme frost and ANYWHERE_THEME=ember are launch-only selectors. Resolve once at launch in this order: CLI flag, environment, saved preference, prism. Explicit unknown CLI ID exits 2 with valid choices. Invalid environment or saved IDs warn once and fall through. Interactive selection supersedes the running value. On save, warn if an environment override will take precedence next launch.
- Persist only the selection in ~/.anywhere/appearance.json using UTF-8 JSON, for example {"version":1,"theme":"prism"}. Use pathlib.Path.home() on all platforms. Write a sibling temporary file then os.replace. On write failure restore the previous selection and show the failing path. Do not touch provider credentials or project configuration.

### Custom JSON contract

Put the following in ~/.anywhere/themes/dusk.json. Python 3.10 requires only json, pathlib, re and os for loading and saving. No executable themes, external includes or automatic workspace discovery.

```json
{
  "version": 1,
  "extends": "prism",
  "colors": {
    "accent_brand": "#CEABFF",
    "role_worker": {"hex": "#72DBFF", "ansi256": 81, "ansi16": 96},
    "dropdown_selected": "#34275A"
  }
}
```

1. Derive the ID from the filename. Accept only [a-z][a-z0-9_-]{0,31} as a full match. Reserve bundled IDs and list, reset, reload, new. Reject symlinks, oversized files above 64 KiB, duplicate JSON keys and unknown fields. Require integer version 1, a bundled parent and a colors object. No parent chains.
2. Merge by token into a fresh immutable palette. Accept only the 13 semantic names above. A value is a six-digit #RRGGBB string or an object with required hex and optional integer ansi256 (0–255) and ansi16 (30–37 or 90–97 for foreground, 40–47 or 100–107 for the two backgrounds). Reject booleans as integers. Never interpolate user strings into escape codes.
3. For changed colors without an index, choose the nearest xterm entry 16–255 by squared RGB distance, lowest index wins. Use the standard cube levels 0,95,135,175,215,255 and gray ramp 8+10i for i=0…23. Inherit missing 16-color parameters from the parent. Preserve the base table for omitted tokens.
4. For truecolor, require text_primary and text_muted against bg_surface and text_primary against dropdown_selected to meet 4.5:1 using WCAG relative luminance. Validate the reference palette only. User terminal color remapping and inherited backgrounds can change actual contrast. Use reverse selection on low-contrast indexed pairs and the pointer alone under NO_COLOR.
5. Parse and validate before swapping. On invalid reload retain the previous palette and identify the file and field. On startup skip malformed custom entries. Show names and active markers in monochrome. NO_COLOR always wins. Plain streams support /theme list and direct selection without live preview.
6. Resolve tokens centrally through the renderer. Components request semantic names only. Queue a single redraw on the UI thread. Repaint the live region and future events, leave scrollback intact. Never restart workers, change permissions, drop locks or reset the draft on a palette change.

## 03   Character sets and geometry

| Meaning | Unicode | ASCII |
|---|---|---|
| Corners clockwise from upper left | ╭ ╮ ╯ ╰ | + + + + |
| Horizontal / vertical / split | ─ │ ┬ ┴ | - &#124; + + |
| Brand / online / offline | Λ ● ○ | A * o |
| Plan / execute / review | ◆ ▶ ◆ | # > # |
| Input / selected | ❯ | > |
| Success / failure / warning | ✓ ✗ ! | + x ! |
| Busy frames | ◐ ◓ ◑ ◒ | - / &#124; &#92; |
| Separator / count / clipping | · × … | . x ... |
| Navigation | ↑↓ | Up/Down |
| Scope / retry | lock / retry | lock / retry |

Use text presentation without variation selectors. Advance one spinner at 150 ms per frame for the foreground action only. Use static * for reduced motion. Badges remain literal bracketed words in both modes. Choose ASCII when encoding fails, glyphs are wide, or requested. Color capability is independent.

Measure columns with shutil.get_terminal_size((80,24)). Set W = min(120, columns - 1) to avoid delayed wrap. Left align. Frame width includes both edges. A plain row is vertical edge, one space, W−4 cells of padded content, one space and edge. Inset plan by two and subtract two from its width. Fill title rules to the right corner. Size unstyled spans before adding SGR. Never output tabs.

Use unicodedata to count W/F as two, combining marks as zero and ordinary characters as one. Keep base and marks together. Width of emoji sequences and ambiguous glyphs varies. Substitute a single ? for uncertain clusters in aligned fields and offer escaped ASCII for ambiguous names. Keep raw values for execution. Elide paths in the middle preserving the basename, descriptions at the end. Reserve space for exit code, mode and retry first. Scroll long input horizontally around the caret with clipping markers, retaining the complete buffer.

## 04   Startup

Templates use a 76-cell reference frame. Stretch the fill and padding to the actual W.

```text
╭──────────────────────────────────────────────────────────────────────────╮
│ Λ Anywhere v0.3.0                              ● MCP online              │
│ Workspace  ~/dev/anywhere                      Mode    full              │
│ Planner    reasoning · read-only               Worker  fast × 2          │
│ MCP        http://127.0.0.1:8787/mcp           Tunnel  off               │
╰──────────────────────────────────────────────────────────────────────────╯
```

Start right field at zero-based column floor(W × 0.64). Leave two cells between fields. Use profile aliases and actual connected worker count. Show disconnected roles as offline. Full describes workspace policy. Planner stays read-only by default. Strip credentials, query, fragments and secret path segments from endpoints. For an active tunnel show its exposure and sanitized host on a dedicated row if needed. Never truncate an exposure warning. Print once, then emit changes.

## 05   Command editor

```text
❯ /r
❯ /role     <agent> <role>    Assign an agent role
  /roles                      List active roles
  /revoke   <id|all>          Revoke access
  ↑↓ navigate · Tab complete · Enter submit · Esc close
```

The caret remains immediately after r. Pointer, command, arguments and description start at cells 0, 2, 12 and 30. Pad selection through W. Use primary text throughout selection, muted arguments and descriptions elsewhere. Grow fields for longer registered names before clipping descriptions. Never cut a command into another valid name.

Open on a leading slash. Filter permitted commands by case-insensitive literal prefix on every edit. Exact match first, then registry order. Keep selected ID if still present, otherwise select first. Show up to six rows, scroll within results and append position when clipped. With zero matches show “No matching command” and keep editing. Space after a valid name replaces the menu with one line. Example with a trailing space before the caret shown as ▏ below.

```text
❯ /role ▏
  Usage  /role <agent> <role>    Example  /role w1 worker
```

Validate argument count, role, target and permissions before dispatch. Keep invalid input with an inline error. Require explicit confirmation for /revoke all. Paste inserts text only, flatten line breaks and require a physical Enter.

## 06   Plan, ownership and review

```text
◆ PLANNER  reasoning · read-only
  ✓ repo_map
  ✓ read_file src/config.py
  ✓ plan_submit P-042 · 3 steps
  ╭─ P-042  Validate worker profiles ──────────────────────────────────────╮
  │ 01  [in_progress]  Validate provider settings                          │
  │ 02  [pending]      Add invalid profile tests                           │
  │ 03  [pending]      Update setup guide                                  │
  ╰────────────────────────────────────────────────────────────────────────╯

▶ WORKER  w1 · step 1/3 · lock src/config.py · retry 0/2
  ✓ worker_claim P-042/01
  ✓ edit_file src/config.py (+24/-3)
  ✓ run_python tests/test_config.py (8 passed)
  ✓ worker_step P-042/01 · reported

◆ REVIEW  plan_review · 1 file · +24 -3 · awaiting decision
  src/config.py  Reject incomplete provider profiles
  ✓ plan_decide P-042/01 · approved
```

Read each section as a successive snapshot. Keep step number, 13-cell status and title aligned. The planner submits ordered IDs, titles, dependencies, scoped files and acceptance checks. Render only acknowledged transitions. Review is a planner phase. Show changed paths, counts and check outcome before a decision. A passing test alone never means approved.

```text
01  [done]         Validate provider settings
02  [in_progress]  Add invalid profile tests   w2 · retry 1/2
03  [blocked]      Update setup guide          lock docs/setup.md by w3
```

Pending waits for eligibility. An acknowledged claim starts work. Show lock owner only after acquisition. Web UI MCP and local anywhere worker use identical rows. Prefix interleaved events with worker and step IDs. Disjoint scopes may run together. Lock contention waits without consuming a retry. Display initial 0/2, then 1/2 and 2/2 for corrective attempts. On final failure report blocked with last failure and next action. Show release only on confirmation. Keep reported work in progress until accepted, then done. On requested changes show the reason and await a fresh claim. On disconnect display ownership unknown until reconciled.

## 07   Tool output and live events

```text
  ✓ repo_map
  ✓ write_file src/app.py (+24/-3)
  ✗ exec_command pytest (exit 1)
    AssertionError in test_profile
    … 18 lines hidden · Ctrl+O expand
```

One summary per call. Replace busy with final status in the live region. Hide successful output by default. Show the last two meaningful error lines and omitted count on failure. Ctrl+O toggles the latest tool between compact and up to 12 detail rows, bounded by available height. Retain up to 200 sanitized lines per recent call in memory and distinguish discarded from hidden lines. Keep user input unchanged.

```text
12:04:10  MCP  w2 connected
12:04:11  FS   src/config.py changed × 3
! URGENT  /steer w1  Stop before modifying credentials · queued
────────────────────────────────────────────────────────────────────────────
❯ /r
❯ /role     <agent> <role>    Assign an agent role
  /roles                      List active roles
  /revoke   <id|all>          Revoke access
  ↑↓ navigate · Tab complete · Esc close
```

Only the UI loop writes. Producers queue structured events. Merge identical FS events over 250 ms. Flush ordinary batches at most ten times per second. Urgent messages bypass batching. Pin above divider until acknowledged or failed. Queued means delivery pending. Never imply execution stopped without confirmation. Keep failures visible. Strip control sequences, carriage returns, bidi overrides and secrets before rendering or caching external text.

Track previous live height and cursor row. Move to the live origin with CR and relative cursor-up, clear owned rows with EL2, return to origin, append complete log lines, then paint live rows including menu. Move up from last row to input and use horizontal absolute positioning for the measured caret. Write as one locked batch and flush. Preserve draft, caret, selection ID and scroll offset. Recompute after resize. If reflow invalidates the origin, start a fresh block below the old one. Never erase scrollback.

## 08   anywhere setup

```text
Λ Anywhere   setup 1/5   Planner provider
❯ OpenAI       key ******** configured
  Gemini       key missing
  Anthropic    key missing
  OpenRouter   key missing
  Ollama       local
  LM Studio    local
  DeepSeek     key missing
  Groq         key missing
  Custom       enter endpoint
  ↑↓ navigate · Enter select · Esc back
```

```text
2/5   Planner profile
      Provider  OpenAI
      Model     <model ID>
      Key       ******** configured
      Access    read-only

3/5   Worker provider
❯ Ollama       local
  LM Studio    local

4/5   Worker profile
      Provider  Ollama
      Model     <model ID>
      Key       optional
      Workers   2

5/5   Review
      Planner   OpenAI / <model ID>   read-only   key configured
      Worker    Ollama / <model ID>   × 2         local
❯ Save profiles
  Back
  Cancel
```

Step 3 reuses all nine options, shown here as a scrolled excerpt. Steps 2 and 4 accept typed model IDs or discovered choices. Require a positive worker count within runtime limits. Custom asks for protocol and base URL before model. Show destination host before using credentials. Distinguish configured, missing, optional and verification failed. Never infer validity from presence.

Use getpass with echo disabled and abort secret entry if unavailable. Display eight stars regardless of length. No history, logs, argv or plaintext profile secrets. Save environment variable references only. Label manually entered keys session-only. On verification failure keep fields and offer retry or back. Commit both profiles together with a temporary sibling and os.replace only on Save. Cancel leaves existing settings intact.

## 09   Interaction and degradation

| Input or condition | Contract |
|---|---|
| Up / Down | Menu or wizard moves one row, wraps at ends. Otherwise browse history and restore draft on return. |
| Tab | Complete highlighted name, add one space for arguments. Never execute. With no match leave input unchanged. Wizard advances a valid field. |
| Enter | Submit selected or exact command once if valid. On /r with /role highlighted insert /role plus space and show usage. /roles executes directly. Wizard selects or saves only at final confirmation. |
| Esc | Close menu, retain draft. Suppress reopening until next edit. Close detail view or return one wizard step when applicable. |
| Ctrl+C | Clear a nonempty draft first. In setup discard staged edits. At empty prompt request cancellation of foreground work and await status. When idle exit cleanly. Detaching never claims remote jobs stopped. |
| 80–120 columns | Full menu and two fields. For overflowing metadata move secondary field to next row. |
| 60–79 | Stack header fields, shorten footer, remove menu descriptions first. Keep ownership on a continuation row. |
| 40–59 | Drop frames. Show command and arguments only. Put selected usage under menu if needed. |
| Below 40 | Single selected match and position. Stack mode and lock. Below 20 use plain line mode. |
| Short viewport | Reserve input and urgent status first, reduce menu height, then hide footer. Below four rows use plain mode. |
| NO_COLOR | No SGR. Retain Unicode, labels, pointer and cursor movement on capable TTYs. |
| ASCII | Recalculate widths after substitution. Escape unencodable dynamic values. |
| Redirected input or output, TERM=dumb, VT unavailable | Plain complete lines, no escapes, animations or live dropdown. Accept complete commands. In noninteractive setup report missing fields and exit nonzero without prompting. Keep MCP protocol stdout free of UI. |

### Plain reference

```text
+--------------------------------------------------------+
| A Anywhere v0.3.0   * MCP online    Mode full          |
| Planner reasoning   Worker fast x 2                    |
+--------------------------------------------------------+
# PLANNER  P-042
  01  [in_progress]  Validate provider settings
> WORKER  w1 . lock src/config.py . retry 1/2
  + edit_file src/config.py (+24/-3)
  x exec_command pytest (exit 1)
# REVIEW  awaiting decision
! URGENT  /steer w1  Pause . queued
> /r
> /role     <agent> <role>    Assign an agent role
  /roles                      List active roles
  /revoke   <id|all>          Revoke access
  Up/Down navigate . Tab complete . Esc close
```

The final five rows illustrate ASCII on an interactive VT. A pipe receives only committed events.

### Platform adapters and release checks

Use termios, tty cbreak and selectors on Unix. Distinguish standalone Escape from arrow sequences with a short configurable timeout. On Windows use msvcrt.getwch with extended-key decoding and ctypes to enable virtual terminal processing, preserving original console mode. Handle resize via SIGWINCH or polling. Restore echo, cursor visibility, colors and modes in finally on every exit path.

- Snapshot 40, 60, 79, 80, 96, 120 and 121 columns with long Windows and POSIX paths, Thai combining marks and CJK text. Assert every measured row fits W.
- Inject FS bursts and urgent events while editing /r mid-buffer. Assert identical draft, selection and caret after resize.
- Exercise two workers on the same file, two retries, disconnect and review rejection. Verify owner and retry counts against events.
- Check all three themes with ASCII, no color, redirected streams and missing VT. Inspect transcripts for escape leakage and unmasked credentials.

- Test CLI/environment precedence, invalid parent, failed writes, Esc rollback, sparse inheritance and reload during a worker event. Verify the same caret and file owner after switching.

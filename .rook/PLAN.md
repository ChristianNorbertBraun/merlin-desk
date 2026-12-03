# Plan: Redesign the dashboard (issue #15)

Capture bar at the bottom, quiet task rows with one round tick, rarely used actions folded into `<details>`.
Only the rendered page, its CSS, the wording of the move notes and the tests change. Routes, form field names, the
access gate, notes/undo, manifest, icons and security headers stay as they are.

## Files to change

| File | Change |
|---|---|
| `merlin_desk/dashboard.py` | `render`, `_document`, `_add_form`, `_note`, `_tabs`, `_filter`, `_task`, the move/area note texts in `post_move`/`post_area`, new constants `SHORT_NAMES` and `EMPTY`, and a new `STYLE` |
| `tests/test_dashboard.py` | the `Html` helper learns about nesting and `aria-label`; new layout/CSS/copy tests; tests that pinned the old markup or note texts are adjusted |
| `merlin_desk/version.py` | `__version__ = "0.5.0"` (new feature, minor) |
| `README.md` | lines 37 and 79–80 say "input field at the top" / "per task buttons"; change them to the capture bar at the bottom and the tick plus "⋯" menu |

No other file. The store, the MCP endpoint, the digests and the routes are not touched.

## Markup (in `merlin_desk/dashboard.py`)

Every dynamic value still goes through `esc()`. No `style=` attribute, no script, no `on*` attribute.

### Page structure (`render`, `_document`)

```
<main>
  <header class="head">
    <h1>{LIST_NAMES[liste]}<span class="n">{counts[liste]}</span></h1>
    <nav class="seg" aria-label="Bereich">…</nav>
  </header>
  <nav class="lists" aria-label="Listen">…</nav>
  <ul class="tasks">…</ul>   or   <p class="empty">…</p>
  <nav class="pages">…</nav>   (only with more than one page, as today)
</main>
<div class="dock"><div class="in">[flash] <form class="add">…</form></div></div>
```

- `_document(title, body, dock="")` gets an optional `dock` string that is written after `</main>` inside `<body>`.
  `error_page` passes none (no dock on the error page, as today it has no add form).
- The `<title>` keeps `LIST_NAMES[liste]` (full name).
- `h1` uses the full German name from `LIST_NAMES` (Irgendwann/Vielleicht included); the count in `span.n`.
  The count is `counts[liste]`, i.e. filtered by the current area and, for Erledigt, the last 30 days (same numbers
  as the chips).

### Area filter (`_filter`)

`<nav class="seg" aria-label="Bereich">` with links Alle / one per configured area (`a.capitalize()`), current one
with `aria-current="page"`. Same hrefs as today (`page_url(back, area=…, page=1)`).

### List switcher (`_tabs`)

`<nav class="lists" aria-label="Listen">` with one `<a>` per entry of `TABS`:
`<a href="…"[ aria-current="page"]>{SHORT_NAMES[name]} <span>{count}</span></a>`.
New constant `SHORT_NAMES = {"eingang": "Eingang", "naechste": "Nächste Schritte", "warten": "Warten auf",
"irgendwann": "Irgendwann", "erledigt": "Erledigt"}`. The space before the span keeps the text readable for screen
readers ("Eingang 1"); the CSS `gap` does the visual spacing.

### Task row (`_task`)

```
<li class="task">
  <form method="post" action="/T/aufgabe/{id}/liste">{back fields}
    <button class="tick" type="submit" name="ziel" value="erledigt" aria-label="Erledigt"><i></i></button>
  </form>
     -- in the Erledigt list instead: <span class="tick done" aria-hidden="true"><i></i></span>
  <div class="body">
    <p class="title">…</p>
    <p class="meta">privat · wartet auf Frau Kern seit 3 Tagen</p>   (same meta text as today)
    <p class="note">…</p>                                            (only if there is a note)
  </div>
  <details>
    <summary aria-label="Mehr">⋯</summary>
    <div class="menu">
      <p>Verschieben nach</p>
      <form class="row" method="post" action="/T/aufgabe/{id}/liste">{back fields}
        <button class="chip" name="ziel" value="eingang">Eingang</button> …
        <button class="chip drop" name="ziel" value="verworfen">Verwerfen</button>
      </form>
      <p>Warten auf</p>                         (whole block omitted when t.list == "warten")
      <form class="wait" method="post" action="/T/aufgabe/{id}/liste">{back fields}
        <input type="hidden" name="ziel" value="warten">
        <input type="text" name="person" maxlength="100" autocomplete="off" placeholder="Auf wen?"
               aria-label="Auf wen wird gewartet?">
        <button class="chip" type="submit">Warten</button>
      </form>
      <p>Bereich</p>
      <form class="row" method="post" action="/T/aufgabe/{id}/bereich">{back fields}
        <button class="chip" name="bereich" value="beruflich">Beruflich</button> …   (the other areas)
      </form>
    </div>
  </details>
</li>
```

- Move chips: `eingang`, `naechste`, `irgendwann` except the task's own list, then `verworfen`; labels from
  `SHORT_NAMES` / "Verwerfen" (replaces `MOVE_LABELS`, which is removed). `erledigt` is not a chip: it is the tick
  (and in the Erledigt list the task is already there). Same targets as today.
- The area buttons move out of the move form into their own form posting to `aufgabe/{id}/bereich` (today they use
  `formaction`); field name `bereich` is unchanged. Labels are capitalised area names, matching the filter.
- Field names are unchanged: `ziel`, `person`, `bereich`, `zurueck_liste`, `zurueck_bereich`, `zurueck_seite`;
  `seit` and `trotzdem` stay in the note actions.

### Empty state

New constant `EMPTY = {"eingang": "Eingang ist leer", "naechste": "Keine nächsten Schritte", "warten": "Du wartest
auf niemanden", "irgendwann": "Nichts für irgendwann", "erledigt": "In den letzten 30 Tagen nichts erledigt"}`.
`<p class="empty">{EMPTY[liste]}</p>`. When `page > 1` and the list is not empty (`tasks.total > 0`), the text is
"Keine Aufgaben auf dieser Seite" instead, so `?seite=3` of a two-page Eingang does not claim it is empty.

### Dock (`_note`, `_add_form`)

- `_note` keeps its structure (`div.flash[.error]`, `role="status"`, `<p>` text, optional action form with
  hidden fields and one button); the action button gets no class (styled by `.flash button`).
- `_add_form`: `<form class="add" method="post" action="/T/neu">{back fields}<div class="compose"><input type="text"
  name="titel" required maxlength="200" enterkeyhint="done" autocomplete="off" placeholder="Neue Aufgabe"
  aria-label="Neue Aufgabe"><button class="primary" type="submit">Erfassen</button></div><fieldset class="areas">
  <legend class="sr">Bereich</legend><label><input type="radio" name="bereich" value="auto" checked>
  <span>Automatisch</span></label>…</fieldset></form>`.
- Order inside `div.dock > div.in`: the flash (if any), then the add form. The flash form and the add form are
  siblings, never nested.

### Note texts (`post_move`, `post_area`)

No final period, title instead of the id (as in the issue's example):
- closed: `„{title}“ erledigt` / `„{title}“ verworfen` (with the "Rückgängig" action as today)
- other moves: `„{title}“ steht jetzt in {LIST_NAMES[list]}`
- area: `„{title}“ ist jetzt {area}`

`post_add` texts already have no period. Error texts that come from the store (`StoreError`, e.g. "Der Titel ist
leer.") are shared with the MCP endpoint and stay unchanged.

## CSS (`STYLE`)

Replace `STYLE` with the base stylesheet from the issue, values kept, selectors matched to the markup above. Additions
needed for the real markup (all on the 4px grid, weights 400/500 only, accent only where the issue allows):

- `.head{flex-wrap:wrap}` and `h1{overflow-wrap:anywhere}` so "Irgendwann/Vielleicht" plus the segment control fit
  375px.
- Grid placement: `.task > form, .tick.done{grid-column:1}`, `.body{grid-column:2;min-width:0}`,
  `details{grid-column:3}`, `details[open]{grid-column:2/4}`, `details[open] summary{margin-left:auto}`; `.menu`
  loses `grid-column` (it lives inside `details`). Closed, the "⋯" stays in the right column; open, the details
  takes a row under the text with the summary right-aligned above the menu (the layout the issue suggests).
- `.tick.done i{background:var(--muted);border-color:var(--muted)}` for the static filled ring.
- `.task form{margin:0}`, `fieldset.areas{border:0;margin:8px 0 0;padding:0;min-width:0}`, `.sr` (visually hidden:
  `position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap`) for the legend.
- `.areas label:has(input:focus-visible){outline:2px solid var(--text)}` so the hidden radio stays visibly focusable.
- `.flash.error{background:none;border:1px solid var(--neg);color:var(--neg)}`, `.flash p{overflow-wrap:anywhere}`.
- `.pages{display:flex;justify-content:space-between;align-items:center;margin-top:16px}`,
  `.pages a{min-height:44px;display:inline-flex;align-items:center;padding:0 12px;color:var(--text-2)}`.
- Remove all old rules (`.tabs`, `.filter`, `button.main`, `font-weight:600` etc.).

Two off-grid values from the approved mockup are kept on purpose: `.body{padding:10px 0}` (centres the first text
line on the 44px tick) and `.meta{margin-top:2px}`. The issue says to keep the values; the plan does not add a
spacing-grid test that would forbid them.

`THEME`/`THEME_DARK`, manifest and icons stay unchanged.

## Tests (`tests/test_dashboard.py`)

All over the existing fake connection; no socket.

### Helper changes

- `Html` keeps a stack of open elements (ignoring void tags: `input`, `meta`, `link`, `br`, `img`) and records for
  every element and every form its ancestors as `(tag, class)` pairs, plus the index of the enclosing `li.task`.
- A button's label falls back to its `aria-label` when it has no text, so `form_with("Erledigt")` finds the tick.

### New tests

1. Layout: in the element order, `div.dock` comes after `ul.tasks` (and after `nav.pages` when paging); the form
   with action `/T/neu` is inside `div.dock`; after a POST with a note, `div.flash` is inside the dock and before the
   add form; without a note there is no `div.flash`.
2. Task rows in each open list (eingang, naechste, warten, irgendwann): each `li.task` has exactly one form outside
   `details`, its only button has class `tick`, `name=ziel`, `value=erledigt`; every other form of the row is inside
   its `details`; the `summary` has `aria-label="Mehr"` and text "⋯"; `div.menu` is inside `details`.
3. Erledigt list: no button with class `tick`, no button with `value=erledigt`; a `span.tick.done` per row.
4. Header and navigation: `h1` text is the list name and `span.n` the count; the area filter is `nav.seg` with one
   link per area plus Alle; `nav.lists` has five links with the short names and their counts; exactly one
   `aria-current="page"` inside `nav.lists` and one inside `nav.seg`.
5. Copy: each of the five empty-state texts appears on its empty list, and none ends with "."; the move notes
   (`„Brille abholen“ erledigt`, `… verworfen`, `… steht jetzt in Nächste Schritte`, `… ist jetzt beruflich`) have
   no final period; placeholder "Neue Aufgabe", button "Erfassen", wait button "Warten"; "Warten auf" block absent
   for a task in Warten auf.
6. CSS: every `font-weight` value is 400 or 500 and there is no `bold`; every `width`/`min-width`/`max-width` px
   value is at most 375; the `.lists a{…}` rule contains `flex:0 0 auto`, `.lists{…}` contains `overflow-x:auto`;
   `.tick{…}` and `summary{…}` contain `width:44px` and `height:44px`, `.primary{…}` `min-height:44px`; the chip and
   segment rules (`.lists a`, `.seg a`, `.chip`, `.areas label`, `.flash button`) have `min-height` of at least
   32px; the stylesheet has `prefers-color-scheme: dark`; `main` bottom padding is at least the dock height
   (`200px`); exactly one accent definition per scheme (`--accent:` twice).
7. No `style=` attribute and no script on every list page, with and without a flash (extends
   `test_no_script_on_any_page`).

### Adjusted tests (pinned the old markup or texts; security tests unchanged)

- `test_tabs_counts_filter_and_the_last_30_days`: "Irgendwann/Vielleicht 0" becomes "Irgendwann 0".
- `test_actions_per_task`: rewritten for tick form + move form (`Nächste Schritte`, `Irgendwann`, `Verwerfen`) +
  area form (`Beruflich` to `/bereich`) + wait form (`Warten`).
- `test_paging`: counts wait forms the same way; `?seite=3` expects "Keine Aufgaben auf dieser Seite".
- `test_tick_move_wait_and_area`, `test_a_closed_task_back_next_to_a_duplicate`, `UndoTests`: new labels
  (`Beruflich`, `Irgendwann`) and the new note texts without id and period.
- `test_mobile_first_css`: drops the `min-width:44px` check (covered by the new tap-target test).
- `test_tabs_keep_their_width_and_wrap`: becomes a check on `.lists`/`.lists a` (no wrap, sideways scroll,
  `flex:0 0 auto`), keeping the regression intent of #14.

Unchanged and must keep passing: `AccessTests`, header test, `test_task_text_is_escaped`, `NoteTests`, `AppTests`
manifest/icons, `LogTests`, `ThreadTests`.

## Out of scope

New features, JavaScript, a service worker, route or field-name changes, store changes, the MCP endpoint, the
digests, the manifest/icons, the security headers, error texts from the store, a spacing-grid lint.

## Verification

1. `python3 -m unittest discover -s tests` passes (all suites, no network).
2. `grep -n 'style=\|<script\|font-weight:600' merlin_desk/dashboard.py` finds nothing in the markup or CSS.
3. Manual check by rendering a page to a file with a test store (or in the browser through `tailscale serve`) at
   375px width in light and dark mode: header and filter fit, chips scroll sideways, the last task is not hidden by
   the dock, the "⋯" opens the menu below the text, the radio labels show the chosen area and keyboard focus.
4. `merlin_desk/version.py` says `0.5.0`.

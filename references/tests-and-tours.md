# Tests and tours on Odoo 20

Read this when the module has `tests/`, `static/tests/`, or any file that registers a tour, and
before writing a flow tour for the smoke test (step 6).

Everything here was checked against the Odoo 20 source:
- the tour schema: `addons/web_tour/static/src/tour_plugin.js`;
- the step runner: `addons/web_tour/static/src/tour_step.js`;
- the run helpers: `addons/web_tour/static/src/tour_helpers/`;
- Python: `odoo/tests/common.py` (`HttpCase.start_tour`, `browser_js`).

Odoo's online "Testing Odoo" page still shows `tour.register` and PhantomJS. **Trust the 20 source
over the doc.**

## Why tours break silently

Odoo 20 validates every tour with a **strict** schema. An unknown key logs
`Error in schema for TourStep` through `console.error`, and any console error fails the HttpCase.
Three changes break old tours without any error in the tour file itself:

- **Implicit click.** Up to Odoo 17, a step without `run` clicked its trigger (`actionHelper.auto()`,
  17's `tour_compilers.js`). Since 18, a step without `run` **only waits** for its trigger. An old
  tour then stalls on the next step and times out.
  - `scan.py` flags these steps (`tour-implicit-click`) when the source version is below 18.
  - Add `run: "click"` where the old tour relied on the click. Leave it out where the step was only
    a check.
- **Start page.** Up to 19, starting a tour redirected to the `url` it was registered with. In 20,
  a test tour starts on the page that `start_tour(url_path, name)` opens, and the registered `url`
  is ignored (`tour_plugin.js` only redirects to `options.url`). An old test with
  `start_tour("/web", "x")` now runs on the home screen and times out on its first step.
  - Move the tour's `url` into the Python call: `start_tour("/odoo/action-my_module.my_action", "x")`.
  - `scan.py` flags registered `url`s in `static/tests` (`tour-url-ignored`). Onboarding tours
    still use `url`.
- **`run` context.** A `run` function is called with `this = { anchor: Element }` and one argument,
  the `TourHelpers`. `this.$anchor` (jQuery) is gone. Use `this.anchor` or `helpers.click()`,
  `helpers.edit("x")` and so on.

## Registering a tour: old → 20

| Source version | Old | Odoo 20 |
|---|---|---|
| 14–16 | `odoo.define("x", function (require) { var tour = require("web_tour.tour"); tour.register("name", {test: true, url: "/web"}, [ ...steps ]); })` | ES module + registry (below) |
| 16 (ES) | `import tour from "web_tour.tour"; tour.register(...)` | same |
| 17 | `registry.category("web_tour.tours").add("name", {test: true, url, steps: () => [...]})` | drop `test` |
| 18–19 | registry form | check step keys and `run` helpers; the registered `url` no longer applies to test runs |

```js
import { registry } from "@web/core/registry";
import { stepUtils } from "@web_tour/tour_utils";

registry.category("web_tour.tours").add("my_module_flow", {
    // no url: the Python test chooses the start page
    steps: () => [                              // a FUNCTION returning the steps
        {
            content: "Create a record",         // logged: makes failures readable
            trigger: ".o_list_button_add",
            run: "click",
        },
        ...stepUtils.saveForm(),
    ],
});
```

- **Tour options:** only `steps` (a function) and `url` are allowed, and `url` is only used by
  onboarding runs. Remove `test`, `sequence`, `wait_for`, `checkDelay`, `rainbowMan` and `saveAs`.
  `timeout` belongs on a step, not on the tour.
- **Asset bundle:** test tours go in `'web.assets_tests': ['my_module/static/tests/tours/**/*']`.
  Onboarding tours (shown to users) go in `web.assets_backend`, plus a `web_tour.tour` record in data
  XML.
- **Website:**
  - `registerWebsitePreviewTour(name, {url, edition: true}, () => [...])` comes from
    `@website/js/tours/tour_utils`, and its `steps` argument must be a function too;
  - theme tours use `registerThemeHomepageTour` (see `website-builder-snippets.md`);
  - triggers inside the edited page use the `:iframe` prefix.

## Step keys (Odoo 20 schema)

Allowed keys:
- `trigger` (required), `run`, `content`, `isActive`, `id`, `tooltipPosition`, `timeout`
  (0–60000), and `expectUnloadPage` (set it on the step whose action loads a new page);
- in `debug=True` runs only: `pause` and `break`.

| Old key | Odoo 20 |
|---|---|
| `extra_trigger: X` | a separate step `{ trigger: X }` placed before, or a trigger folded with `:has()` or a parent selector |
| `in_modal: true` | scope the trigger: `.modal .btn-primary` |
| `position` | `tooltipPosition` |
| `edition: "enterprise"` | `isActive: ["enterprise"]` (or `"community"`) |
| `mobile: true` | `isActive: ["mobile"]` (or `"desktop"`) |
| `auto: true` | `isActive: ["auto"]` |
| `shadow_dom` | `:shadow` in the trigger |
| `isCheck: true` | delete: a step without `run` is a check |
| `allowInvisible` | `:not(:visible)` or `:hidden` in the trigger |
| `allowDisabled`, `consumeEvent`, `noPrepend`, `width` | delete |
| `run: function () {}` (empty) | delete `run`: the schema rejects empty functions |

## `run` helpers

String form: `run: "edit Agrolait"`. You can chain actions with `&&`, e.g.
`run: "click && edit 3"`. `scan.py` checks every name against the 20 helpers:
- `click`, `dblclick`, `hover`, `check`, `uncheck`, `clear`;
- `edit <text>` (clears first), `fill <text>` (appends), `editor <text>` (html fields), `press <key>`;
- `select <value>`, `selectByLabel <label>`, `selectByIndex <n>`, `range <n>`;
- `drag_and_drop <target selector>`, `scroll`, `goToUrl <url>`, `inputFiles`, `dragFiles`.

| Old | Odoo 20 |
|---|---|
| `run: "text foo"` | `run: "edit foo"` |
| `run: "text_blur foo"` | `run: "edit foo && click body"` |
| `run: "drag_and_drop_native X"` | `run: "drag_and_drop X"` |
| `run(actions) { actions.text("x") }` | `run(helpers) { await helpers.edit("x") }` |
| `this.$anchor.click()` | `this.anchor.click()` or `helpers.click()` |

## Selectors

Triggers are resolved by hoot-dom (`web/static/lib/hoot-dom/helpers/dom.js`), not jQuery:
- standard CSS works;
- Odoo's own pseudo-classes: `:contains()`, `:has()`, `:not()`, `:visible`, `:hidden`, `:first`,
  `:last`, `:eq()`, `:empty`, `:selected`, `:value()`, `:text()`, `:iframe`, `:shadow`, `:only`,
  `:displayed`, `:focusable`, `:interactive`, `:scrollable`, `:count()`;
- **jQuery-only ones fail:** `:input`, `:button`, `:checkbox`, `:radio`, `:submit`, `:odd`, `:even`,
  `:gt()`, `:lt()`, `:parent`, `:header` (`tour-jquery-selector`).

A trigger waits until its element is **visible** and, for actions, **enabled**. The failure message
tells you which one it waited for.

## Python side

```python
from odoo.tests import HttpCase, tagged

@tagged("post_install", "-at_install")
class TestMyModuleTour(HttpCase):
    def test_flow(self):
        self.start_tour("/odoo/action-my_module.my_action", "my_module_flow", login="admin")
```

The first argument is the page the tour starts on. `/odoo/action-<module>.<action_xmlid>` opens an
action directly.

- `start_tour(url_path, tour_name, step_delay=None, **browser_js_kwargs)`. Its default `ready` is
  `odoo.isTourReady(name)`: delete old `ready="odoo.__DEBUG__.services['web_tour.tour']..."`
  expressions (`py-tour-old-ready`).
- Removed: `phantom_js` / `phantom_run` (use `start_tour` or `browser_js`), and `SavepointCase` /
  `SingleTransactionCase` (use `TransactionCase`).
- Import `Form` from `odoo.tests`, not `odoo.tests.common`. `scan.py` checks every `odoo.*` import
  against a real Odoo 20 import (`py-odoo-import`).
- Public (website) tours: `self.start_tour("/shop", name)` without `login`.
- Performance regressions: `with self.assertQueryCount(N):` around a flow. Only use it when the
  source had it or the user asks; it is not a migration requirement.

## JS unit tests

QUnit is gone. Odoo 20 uses Hoot:
- `static/tests/**/*.test.js` in `web.assets_unit_tests`;
- imports come from `@odoo/hoot`, `@odoo/hoot-dom` and `@web/../tests/web_test_helpers`.

Rewriting a QUnit suite is real work. List it in the report as "to rewrite in Hoot" unless the user
asks for it. To run the Hoot suite in a browser, open `/web/tests?debug=assets` on a `--keep`
database.

## Flow tour for the smoke test (step 6)

The clickbot proves that pages load. A flow tour proves that the migrated code **works**: an Owl
widget saves, an Interaction reacts to a click, a website form submits. Write one per module when
it has backend JS, frontend JS, or a website flow. It lives in the throwaway smoke module and is not
shipped, unless the user wants it in the module's `static/tests/tours`.

1. Pick the module's main flow from its own code: the main menu action and its required fields, or
   a website route and its button or form. Take every selector from the module's 20 templates, or
   from core 20 widgets:
   - new record: `.o_list_button_add` (list) or `.o-kanban-button-new` (kanban);
   - char, integer and float fields: `.o_field_widget[name=x] input` with `run: "edit ..."`;
   - selection fields are a `SelectMenu` in 20, not a `<select>`: click
     `.o_field_widget[name=x] .o_select_menu_toggler`, then `.o_select_menu_item:contains(Label)`;
   - many2one: `edit` the `input`, then click `.o-autocomplete--dropdown-item:contains(Name)`;
   - save: `...stepUtils.saveForm()` from `@web_tour/tour_utils`.
2. Keep it short, 5–10 steps, and end in a stable state: saved form, no pending request.
3. Put `expectUnloadPage: true` on steps whose action navigates (`goToUrl`, a link, a form post).
4. Run it:
   ```bash
   eval "$(python3 $S/smoke_test.py <module> --tour-js /tmp/<module>_flow_tour.js --tour '<tour_name>@/odoo/action-<module>.<action_xmlid>' --out <tmpdir>)"
   $S/install_test.sh $MIG20_TARGET_ROOT/<project> <module>,$SMOKE_MODULE --tags /$SMOKE_MODULE:TestMigrationSmoke.test_03_flow_tours --extra-addons $SMOKE_ADDONS
   ```
   A public website tour uses `--tour '<name>@/<route>:public'`. Without `@URL`, the tour starts on
   `/odoo` (or `/` for public).

## When a tour or browser test fails

1. `install_test.sh` prints the failing step (`FAILED: [3/8] Tour x → Step …`) and the paths of
   the PNG screenshots Odoo took at that moment (`--screenshots`). **Open the images**: they
   usually show the reason at once (error dialog, wrong page, element hidden behind a modal).
2. Re-run only that test with `--tags /<module>:<Class>.<test_method>`.
3. `--screencast` records a video of the run (needs ffmpeg).
4. **Humans only (they open a real Chrome window):**
   - `self.start_tour(..., watch=True)` shows the run;
   - `debug=True` opens devtools with a breakpoint, and then honours step `break: true`, or
     `pause: true` (resume with `play()` in the console);
   - in any browser: `odoo.startTour("name")` in the console, or `?debug=tests` in the URL.

   Never leave `watch`, `debug`, `pause` or `break` in committed code.

## Compare the pages per role with the old version

Install, smoke, route and tour tests do not tell you that something visible disappeared. For portal
and website modules, snapshot the same pages for each role on the old and the new version
(headings, buttons, form fields, links, element ids, final URL) and explain every difference.
On a portal migration this found pages that had silently lost their breadcrumbs (`qweb-tcall-scope`)
while every test passed. Seed the same test users and records on both databases first.

The `edit` run helper does not handle `<input type="time">` (it throws `Cannot read properties of
null (reading 'toISOString')`); set the value in a `run() { this.anchor.value = ...; dispatchEvent(change) }`.

## Verify that browser tests actually ran

A clean installation is not evidence that tests ran. On an already installed test
addon, `-i` can produce `0 failed, 0 error(s) of 0 tests`; use a fresh disposable
database or explicitly `-u` the test addon with `--test-enable --test-tags`.
Require a nonzero final test count, the intended test-method start markers, and
actual `Open ... in browser` or tour execution markers. Core formats the counts
in `odoo/tests/result.py` and selects module tests during loading.

**Chrome that does not start is a skip, not a failure**: Odoo logs "Chrome headless failed to start" and
the run ends with 0 failed. `install_test.sh` reports it as a problem. One cause that leaves an empty
Chrome log: a long `TMPDIR` (seen with 61 characters: every start failed, and every start worked with
the default). Run with a short one (`TMPDIR=/tmp`). Count the pages that were opened
(`grep -c 'Open ".*" in browser' <log>`) and put the number in the report.

Addons that only inherit other addons' forms can have no menus or public routes
of their own. Generated clickbot coverage may then open no relevant page. Create
explicit temporary window actions for the inherited provider/model/wizard views
and open them in HttpCase. This complements, rather than replaces, flow tours.

`HttpCase.browser_js` readiness code must evaluate to a boolean. Use
`Boolean(document.querySelector(selector))`: a DOM node is a CDP remote object,
not a serialized boolean, and can time out while the form is visibly loaded.


### Patching a constraint in a test does not work once constraints are cached

The registry caches the list of constraint methods per model (`_constraint_methods`), so
`patch.object(Model, "_check_x", ...)` is ignored after the first validation in the process, and
constraints run at flush time, often after the `with patch(...)` block has ended. A flow test that
configured a payment provider this way only passed when an earlier run had already stored the same
values. Use values the constraint skips by design (e.g. a documented placeholder login), or patch
the external call the constraint makes, and `env.flush_all()` inside the patched block. Run each
check script on a fresh database and in more than one order before trusting it.

### Flow tests that miss the code they were written for

- **Create records in every variant the code branches on.** A flow test created contacts without
  the module's record-type field, so the type-specific part of `create()` never ran; a removed
  name used there (`odoo.models.NewId`) made every creation of a typed contact fail on 20, and only a
  later browser test with a typed contact found it.
- **Set the inputs of computed fields, not the field.** A stored compute (`compute=..., store=True`)
  is recomputed on create, so a fixture that writes the computed field directly tests nothing.
- **Rollback-only shell tests must not call methods that commit.** `mail.mail.process_email_queue`
  commits after each mail, and so do crons that batch with `self.env.cr.commit()`: call the method
  they wrap instead (e.g. `mails.send(...)` with `_send` patched).
- **Public pages load the Interactions lazily** (`web.assets_frontend_lazy` after
  `document.readyState === 'complete'`): a `browser_js` test that clicks right away clicks before
  the Interaction is attached and nothing happens. Retry the action inside the wait loop until the
  page reacts.
- **A login is a `res.users.log` row created by that user** (`login_date` is related to it):
  `env['res.users.log'].with_user(user).sudo().create({})`; `user.sudo()._update_last_login()` logs
  the current user instead.
- **Tracking values are written at commit time** in 20: in a rollback-only test check
  `record._track_get_fields()` rather than the chatter messages.

### More test lessons (Odoo 20)

- **Reports render HTML in test mode.** Assert `%PDF` only under
  `with_context(force_report_rendering=True)`.
- **HOOT:** its date mock is a class, so `Intl.DateTimeFormat()` without `new` breaks every unit
  test of the database; mail `Store` models are keyed by model name (`store["discuss.channel"]`).
- **Get registry entries by import, not by key at module top level:** a top-level
  `registry.category(...).get("X")` fails when another bundle (e.g. `web.assets_unit_tests`) loads
  files in another order. A wrapper class that only inherits a test method of `test_js.py` selects 0
  tests: redeclare the method.
- **`-u` runs only the tests of updated addons**: update earlier test addons explicitly.
- **Run checks as the user who will do it, not as the superuser.** `odoo-bin shell` is user 1 with all
  rights: there a dialog got its related fields from a `default_*` value whose field was missing in the
  view, and an administrator in the browser got an empty dialog (17 and 20 alike). Use
  `env(user=<id>, su=False)`, and for the real result open the form in a browser.
- **Requests from threads or a second browser need `with self.allow_requests():`** (`HttpCase`); without
  it the test server refuses them.
- **Code that skips work in tests** reads `odoo.modules.module.current_test` (python-orm.md).
- **Use the Odoo 20 revision of the target server.** The 20.0 branch still changes: copies of core
  templates and xpaths that pass on an older checkout break on a newer one. Compare
  `git -C $ODOO20_SERVER log -1` with the server before the final run.
- **Assert the database, not the cache:** `env.flush_all()` / `invalidate_all()` before checking
  stored computes or the effect of raw SQL.
- **Edge cases in flow tests:** zero quantity, negative amounts, another company, a deleted related
  record.

### Comparing flows with the old version (parity runner)

Page snapshots show structure; behaviour needs the outcome. Seed the same data on both versions with
XML IDs (ids differ between databases), drive each flow over HTTP as each role (login, CSRF form
posts, JSON-RPC as the pages do), then read the resulting records over XML-RPC and diff them. Classify
every difference: defect on 20 (fix), security fix, old-version bug, core behaviour change, or runner
artefact. It found defects no test covered (a checkout step no longer skipped, a cart given to the
wrong partner, a configurator price).

# Server-side QWeb (website pages, reports, portal) and mail templates

## `t-esc` / `t-raw` render NOTHING in 20 (silent)

- 20's `ir_qweb.py` has no `t-esc` or `t-raw` directive. A leftover only logs
  `Unknown directives or unused attributes` and the node **outputs nothing**: a blank report
  field, an empty page title, an empty price.
- `t-raw` has been deprecated since 16; `t-esc` still worked through 19.
- No upgrade script touches server templates (`views/`, `report/`, `data/`). The owl3 script only
  touches `static/`.

| Old | Odoo 20 |
|---|---|
| `<span t-esc="o.name"/>` | `<span t-out="o.name"/>` (escaped) |
| `<div t-raw="o.description"/>` | `<div t-out="o.description"/>`. `Html` fields and `Markup` values are rendered unescaped; a plain `str` containing HTML must be wrapped in `markupsafe.Markup(...)` in Python (only for trusted content) |
| `t-esc="x" t-options="{'widget': 'monetary', ...}"` | `t-out="x" t-options="..."` (t-options unchanged) |
| `t-field="o.x"` | unchanged |
| `t-att-*`, `t-attf-*`, `t-if`, `t-foreach` | unchanged |

Rewrite every `t-esc=` → `t-out=` and `t-raw=` → `t-out=` in all non-static XML. This is
mechanical and safe; the `scan.py --fix-tesc` option does it. For each `t-raw`, check whether the
value is HTML that is not already an Html field or Markup: if so, wrap it in Python with `Markup`
(trusted content only) or keep it escaped.

## `t-call` body `t-set` no longer reaches the callee (silent)

- 19 kept a deprecated path; 20 removed it.
- Old: `<t t-call="website.layout"><t t-set="pageName" t-value="'x'"/>...body...</t>`.
- New: pass values as attributes: `<t t-call="website.layout" pageName="'x'">...body...</t>`.
  Also `name.f="format {{x}}"` for format strings and `name.translate="Text"` for translatable
  literals.
- The body itself (`0`) still passes. Only `t-set`s used by the callee must move.
- `upgrade_code` `19.1-00-t-call` does most of it. It skips t-calls inside `<kanban>` and t-calls
  with non-`t-` attributes, and logs what it skipped, so fix those by hand.

## Reports

- `ir.actions.report` records: the `report_file` field is removed in 20; delete it.
  `report_name`, `report_type`, `binding_model_id`, `print_report_name` and `paperformat_id` are
  unchanged.
- `<report>` shortcut tag: removed in 17. Use `<record model="ir.actions.report">`.
- Layouts removed in 20: `web.external_layout_bold`, `web.external_layout_boxed`,
  `web.external_layout_striped` (14's `_background` and `_clean` earlier).
  - Kept: `web.external_layout_standard`, `bubble`, `folder`, `wave`.
  - New: `center`, `compact`, `dual`, `lines`.
  - An `inherit_id` on a removed layout blocks install; retarget to `web.external_layout_standard`
    or the layout-independent `web.external_layout`.
- `web.html_container`, `web.external_layout`, `web.internal_layout` and `web.basic_layout` still
  exist.
- Font Awesome icons in reports (`fa fa-check`) no longer render (see scss-bootstrap-icons.md).

## Mail templates (`mail.template` records)

- `auth_signup.reset_password_email` (a QWeb view) has no `<table>` on 20, only text under its
  root: an inheriting view that replaced `//table` (the whole 17 email) must replace `/t`, keeping
  `t-name`; its link is `object.partner_id._get_signup_url()`.

- **20 renders every mail template at install** (`mail.template._check_can_be_rendered`, with a
  sample record when demo data exist). A template that calls a removed API
  (`ir.config_parameter.get_param`) or `env.ref('<module>.<xmlid>')` of a module outside the
  `depends` closure stops the install. Use `env.ref('<xmlid>', False)` with a fallback when the
  target module is optional; a field of an optional module can be tested with
  `'field' in record._fields and record.field` (core reports do the same).

| Source | Odoo 20 |
|---|---|
| 14 Jinja/Mako `${object.name}` in `body_html` | QWeb: `<t t-out="object.name"/>` in `body_html` (`render_engine` qweb) |
| 14 `${object.name}` in `subject`, `email_to`, `partner_to` | inline_template: `{{ object.name }}` |
| `% if cond:` … `% endif` blocks | `<t t-if="cond">…</t>` |
| `report_template` field | `report_template_ids` (`[(4, ref('x'))]`) |
| `t-esc` inside `body_html` | `t-out` (same silent-blank rule) |

`${` is rendered literally in 15+, so the email shows `${object.name}`.

- **`email_to` and `partner_to` are ignored by default.** `mail.template.use_default_to` is True on 20
  unless the record says otherwise, and the mail then goes to the default recipients of the document.
  A template with its own recipients needs `<field name="use_default_to" eval="False"/>`; templates
  created in Python or by users too. Proven: a template with `email_to="fixed@example.com"` wrote to
  the partner. scan `mail-template-default-to`.
- **`t-field` on `<td>`, `<tr>`, `<table>`, `<li>`, ... fails when the template is rendered** (17 does
  the same, but a report that was never printed hides it): `<td><span t-field="o.x"/></td>`.
  scan `qweb-tfield-tag`.

## `t-call` attributes, scope and directives (server QWeb, Odoo 20)

- **Every plain attribute of a `t-call` is a Python expression passed to the callee.** A leftover
  `<t t-call="portal.portal_table" class="d-none d-md-block">` (ignored before) fails the whole
  page with `SyntaxError`. Use `name.f="text"` for text, `name.translate` for translated text, or
  drop the attribute. Scan rule `qweb-tcall-attr`.
- **The body of a `t-call` runs in the caller's scope.** The 19.1 converter turns
  `<t t-call="portal.portal_layout"><t t-set="breadcrumbs_searchbar" t-value="True"/>` into an
  attribute of the layout call; a template called inside the body (`portal.portal_searchbar`) no
  longer sees it, and the page silently loses its breadcrumbs. Pass the value to the inner call too,
  as core does (`account.portal_my_invoices`). Scan rule `qweb-tcall-scope` (it also finds one core
  leftover, `event.portal_my_events`). For other names, check what the inner templates read.
- **Owl-only and removed directives** (`t-key`, `t-nocache`) in server templates log
  "Unknown directives or unused attributes" at every render. Remove them. Scan rule
  `qweb-unknown-directive` (kanban `<templates>` are Owl and keep `t-key`).
- **Mail templates are rendered when they are saved** (`mail.template._check_can_be_rendered`). A
  module that writes a template body reading a field of another module must depend on it, or its
  install fails before that module loads ("object has no attribute").

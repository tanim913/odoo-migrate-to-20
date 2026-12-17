#!/usr/bin/env python3
"""Scan an Odoo module for code that breaks or silently misbehaves on Odoo 20.

Usage:
    scan.py <module_dir> [--json] [--area AREA] [--fix-tesc] [--icons]

Severity:
    BLOCKER  install/import fails, or code throws on load
    SILENT   installs but renders nothing / override never called / constraint dropped
    RUNTIME  fails when the code path runs
    WARN     deprecated, works in 20 with a warning, or cosmetic

Exit code: 1 if any BLOCKER or SILENT finding remains, else 0.
"""
import argparse
import ast
import bisect
import json
import re
import sys
from pathlib import Path

if sys.version_info < (3, 9):  # ast.unparse; run with the Odoo 20 venv python ($ODOO20_PYTHON)
    sys.exit("scan.py needs Python 3.9+: run it with $ODOO20_PYTHON (the Odoo 20 venv)")

PY, XML, JS, SCSS, CSV, MANIFEST = "py", "xml", "js", "scss", "csv", "manifest"

# (id, area, severity, kinds, where, regex, message, reference, auto)
#   where: "any" | "static" (only under static/) | "server" (outside static/)
#   auto: which tool fixes it ("" = manual)
RULES = [
    # ---- manifest / modules ------------------------------------------------
    ("manifest-qweb-key", "manifest", "SILENT", [MANIFEST], "any", r"""['"]qweb['"]\s*:""",
     "manifest 'qweb' key is ignored: move files into assets", "manifest-and-modules.md", ""),
    ("manifest-old-keys", "manifest", "SILENT", [MANIFEST], "any", r"""['"](demo_xml|init_xml|update_xml)['"]\s*:""",
     "ignored manifest key", "manifest-and-modules.md", ""),
    # ---- python / orm ------------------------------------------------------
    ("api-multi-one", "python", "BLOCKER", [PY], "any", r"@api\.(multi|one)\b", "@api.multi/@api.one removed", "python-orm.md", ""),
    ("api-returns", "python", "BLOCKER", [PY], "any", r"@api\.returns\b", "@api.returns removed", "python-orm.md", ""),
    ("api-model-create", "python", "RUNTIME", [PY], "any", r"@api\.model\s*\n\s*def create\(self,\s*vals\b",
     "@api.model create(vals): 20 passes a list -> @api.model_create_multi create(vals_list)", "python-orm.md", ""),
    ("osv-expression", "python", "BLOCKER", [PY], "any", r"\bodoo\.osv\b|from odoo\.osv import|\bexpression\.(AND|OR|normalize_domain|TRUE_DOMAIN|FALSE_DOMAIN)\b",
     "odoo.osv removed -> from odoo.fields import Domain", "python-orm.md", ""),
    ("name-get", "python", "SILENT", [PY], "any", r"def name_get\(", "name_get never called -> _compute_display_name", "python-orm.md", ""),
    ("name-search", "python", "SILENT", [PY], "any", r"def _name_search\(", "_name_search never called -> _search_display_name / _rec_names_search", "python-orm.md", ""),
    ("fields-view-get", "python", "SILENT", [PY], "any", r"\bfields_view_get\b", "fields_view_get removed -> _get_view / get_views", "python-orm.md", ""),
    ("sql-constraints", "python", "SILENT", [PY], "any", r"_sql_constraints\s*=", "_sql_constraints ignored -> models.Constraint/Index", "python-orm.md", "upgrade_code 18.1"),
    ("field-states", "python", "SILENT", [PY], "any", r"\bstates\s*=\s*\{", "field states= ignored -> view readonly= expression", "python-orm.md", ""),
    ("field-old-params", "python", "SILENT", [PY], "any", r"\b(track_visibility|group_operator|digits_compute)\s*=", "obsolete field parameter (tracking= / aggregator= / digits=)", "python-orm.md", ""),
    ("read-group", "python", "RUNTIME", [PY], "any", r"\.read_group\(", "read_group signature changed -> _read_group / formatted_read_group", "python-orm.md", ""),
    ("user-has-groups", "python", "RUNTIME", [PY], "any", r"\buser_has_groups\(", "user_has_groups removed -> env.user.has_group(s)", "python-orm.md", ""),
    ("check-access-old", "python", "RUNTIME", [PY], "any", r"check_access_(rights|rule)\(|_filter_access_rules\(", "-> check_access / has_access / _filtered_access", "python-orm.md", ""),
    ("private-env-props", "python", "WARN", [PY], "any", r"\bself\._(cr|uid|context)\b|\brequest\.(cr|uid|context)\b", "-> self.env.cr/uid/context (request.env.*)", "python-orm.md", "upgrade_code 18.5 (self only)"),
    ("ormcache-old", "python", "BLOCKER", [PY], "any", r"\bormcache_context\b|skiparg\s*=", "ormcache_context / skiparg removed", "python-orm.md", ""),
    ("clear-caches", "python", "RUNTIME", [PY], "any", r"\bclear_caches?\(\)", "-> env.transaction.invalidate_ormcache()", "python-orm.md", ""),
    ("toggle-active", "python", "RUNTIME", [PY], "any", r"\btoggle_active\(|_check_recursion\(|\blazy_property\b", "removed API (action_archive / _has_cycle / cached_property)", "python-orm.md", ""),
    ("tools-removed", "python", "BLOCKER", [PY], "any", r"\bpycompat\b|\bustr\(|odoo\.tools\.query\b|from odoo\.tools import[^\n]*\b(mod10r|street_split|ustr|pycompat)\b",
     "removed odoo.tools helper", "python-orm.md", ""),
    ("odoo-registry", "python", "RUNTIME", [PY], "any", r"\bodoo\.registry\(", "odoo.registry() removed -> Registry(db)", "python-orm.md", ""),
    ("tools-ormcache", "python", "WARN", [PY], "any", r"\btools\.(ormcache|cache)\b|from odoo\.tools import[^\n]*\bormcache\b",
     "deprecated since 20 (DeprecationWarning at load): @api.ormcache / from odoo.api import ormcache", "python-orm.md", ""),
    ("env-clear", "python", "WARN", [PY], "any", r"\benv\.clear\(\)",
     "env.clear() deprecated since 20 -> env.transaction.clear() (or env.transaction.reset())", "python-orm.md", ""),
    ("pg-concurrency-codes", "python", "BLOCKER", [PY], "any", r"\bPG_CONCURRENCY_ERRORS_TO_RETRY\b",
     "pgcode tuple removed in 20 -> isinstance(err, odoo.sql_db.PG_CONCURRENCY_EXCEPTIONS_TO_RETRY)", "python-orm.md", ""),
    ("http-request-class", "python", "BLOCKER", [PY], "any", r"\bhttp\.Request\b",
     "odoo.http no longer exports Request -> odoo.http.requestlib.Request", "controllers-http.md", ""),
    ("payment-notification-api", "python", "BLOCKER", [PY], "any", r"\b_handle_notification_data\(|\b_process_notification_data\(|\b_get_tx_from_notification_data\(",
     "removed in 20: provider data go through tx._record(payment_data) (queued) -> _apply_updates / _extract_reference", "python-orm.md", ""),
    ("payment-finalize-cron", "python", "BLOCKER", [PY], "any", r"\b_(cron_)?finalize_post_processing\(",
     "removed in 20 -> _cron_post_process / _post_process / tx._try_post_process()", "python-orm.md", ""),
    ("payment-compatible-api", "python", "BLOCKER", [PY], "any", r"\b_get_compatible_(payment_methods|providers)\(",
     "removed in 20 -> payment.provider._find_available_payment_methods / _find_available_providers / _find_available_tokens", "python-orm.md", ""),
    ("uom-rounding", "renames", "RUNTIME", [PY, XML], "any", r"\b\w*uom\w*\.rounding\b",
     "uom.uom.rounding removed in 20 -> uom.compare(a, b) / uom.is_zero(a) / uom.round(a) ('Product Unit' precision)", "field-model-renames.md", ""),
    ("renamed-lot-producing", "renames", "BLOCKER", [PY, XML, JS], "any", r"\blot_producing_id\b",
     "mrp.production.lot_producing_id -> lot_producing_ids (Many2many)", "field-model-renames.md", ""),
    ("binary-domain", "python", "RUNTIME", [PY], "any", r"^\s*\w*domain\w*\s*=\s*fields\.Binary\(",
     "a computed domain in a Binary field raises TypeError in 20 ('use BinaryValue instead of list') -> fields.Json", "python-orm.md", ""),
    ("escape-psql", "python", "WARN", [PY], "any", r"\bescape_psql\b", "deprecated in 20 -> odoo.tools.sql.escape_like_value", "python-orm.md", ""),
    ("thread-testing", "python", "SILENT", [PY], "any", r"[tT]hread\(\)[^\n]*\btesting\b",
     "the thread has no 'testing' attribute in 20: getattr(..., 'testing', False) is always False, so a guarded commit runs in tests "
     "-> odoo.modules.module.current_test", "python-orm.md", ""),
    ("message-post-with", "python", "RUNTIME", [PY], "any", r"message_post_with_(view|template)\(", "-> message_post_with_source", "python-orm.md", ""),
    ("track-hooks", "python", "SILENT", [PY], "any", r"def _track_(subtype|template)\(", "renamed: _track_log_get_default_subtype / _track_template_parameters", "python-orm.md", ""),
    ("test-classes", "python", "BLOCKER", [PY], "any", r"\b(SavepointCase|SingleTransactionCase)\b", "removed test base class -> TransactionCase", "python-orm.md", ""),
    ("py-libs", "python", "BLOCKER", [PY], "any", r"^\s*(import (xlwt|imp|distutils|pkg_resources)|from (xlwt|imp|distutils|pkg_resources)\b)",
     "library not available in 20 env / py3.12", "python-orm.md", ""),
    ("pytz", "python", "WARN", [PY], "any", r"^\s*(import pytz|from pytz\b)",
     "pytz is no longer an Odoo 20 requirement (core uses zoneinfo): declare it in external_dependencies or move to zoneinfo", "python-orm.md", ""),
    ("config-param", "python", "RUNTIME", [PY, XML], "any",
     r"""ir\.config_parameter['"]\]\s*(?:\.sudo\(\))?\s*\.(?:get|set)_param\(|\b\w*(?:ICP|IrConfig\w*|config_param\w*|params?)\.(?:get|set)_param\(""",
     "ir.config_parameter get_param/set_param removed -> get_str/get_bool/get_int/get_float, set_str/set_bool/... (also in QWeb templates)", "python-orm.md", ""),
    ("signup-url", "python", "RUNTIME", [PY, XML], "any", r"\.signup_url\b",
     "res.users/res.partner signup_url field removed in 20 -> partner._get_signup_url()", "field-model-renames.md", ""),
    ("portal-removed-hooks", "website-sale", "WARN", [PY], "any",
     r"def (details_form_validate|checkout_form_validate|_get_mandatory_fields_(billing|shipping)|values_postprocess|_checkout_form_save)\(|\.get_website_sale_(states|countries)\(|\bcan_edit_vat\(",
     "portal/website_sale account and checkout form hooks removed in 20 (core no longer calls them; /my/account and "
     "/shop/address use the address form + _parse_form_data/_validate_address_values); can_edit_vat -> "
     "not _has_confirmed_documents()", "website-sale-portal.md", ""),
    ("country-zip-required", "python", "RUNTIME", [PY, XML], "any", r"\.zip_required\b",
     "res.country.zip_required removed in 20 -> zip_applicability == 'required'", "field-model-renames.md", ""),
    ("partner-title", "python", "RUNTIME", [PY, XML, JS], "any",
     r"['\"]res\.partner\.title['\"]|\bpartner\w*\.title\b(?!\s*\()|name=['\"]title['\"][^>]*model=['\"]res\.partner",
     "res.partner.title model and res.partner.title field removed in Odoo 19: declare them in a module "
     "(same names keep the data of an upgraded database) or use another field", "field-model-renames.md", ""),
    ("get-view-tree", "python", "SILENT", [PY], "server", r"""view_type\s*(==|!=)\s*['"]tree['"]|view_type\s+(not\s+)?in\s+[\[(][^\])]*['"]tree['"]|xpath\(\s*['"]/{1,2}tree\b""",
     "list views are view_type 'list' with a <list> root in 20: this get_view branch never runs", "views-xml-data.md", ""),
    ("precision-uom", "python", "RUNTIME", [PY], "any", r"""(digits\s*=\s*|precision_get\(\s*|get_precision\(\s*)['"]Product Unit of Measure['"]""",
     "decimal precision 'Product Unit of Measure' renamed 'Product Unit'", "field-model-renames.md", ""),
    ("field-unaccent", "python", "WARN", [PY], "any", r"fields\.\w+\([^)]*\bunaccent\s*=",
     "field parameter unaccent removed in 20 (ignored with a warning)", "python-orm.md", ""),
    ("ir-property", "python", "RUNTIME", [PY], "any", r"['\"]ir\.property['\"]", "ir.property model removed", "python-orm.md", ""),
    # ---- renamed fields (py + xml + js) -------------------------------------
    ("renamed-groups-id", "renames", "BLOCKER", [PY, XML, JS], "any", r"\bgroups_id\b", "groups_id -> group_ids", "field-model-renames.md", ""),
    ("renamed-group-category", "renames", "BLOCKER", [XML], "server", r"model=\"res\.groups\"[\s\S]{0,400}?name=\"(category_id|users)\"",
     "res.groups category_id -> privilege_id, users -> user_ids", "security-ir-access.md", ""),
    ("renamed-stock-qty", "renames", "BLOCKER", [PY, XML, JS], "any", r"\b(qty_done|quantity_done|reserved_availability|move_lines)\b", "stock field renamed (quantity / move_ids)", "field-model-renames.md", ""),
    ("renamed-detailed-type", "renames", "BLOCKER", [PY, XML, JS], "any", r"\bdetailed_type\b", "detailed_type -> type + is_storable", "field-model-renames.md", ""),
    ("renamed-cron", "renames", "BLOCKER", [XML, PY], "any", r"\b(numbercall|doall)\b", "ir.cron numbercall/doall removed", "field-model-renames.md", ""),
    ("renamed-report-file", "renames", "BLOCKER", [XML, PY], "any", r"name=\"report_file\"|['\"]report_file['\"]", "ir.actions.report report_file removed", "field-model-renames.md", ""),
    ("renamed-line-tax", "renames", "BLOCKER", [PY, XML, JS], "any", r"\btax_id\b|(?<!product_id\.)(?<!product\.)\btaxes_id\b", "sale/purchase line tax_id/taxes_id -> tax_ids (check model! product taxes_id is unchanged)", "field-model-renames.md", ""),
    ("renamed-product-uom", "renames", "BLOCKER", [PY, XML, JS], "any", r"\bproduct_uom\b(?!_)", "product_uom -> product_uom_id (sale.order.line) / uom_id (purchase.order.line, stock.move)", "field-model-renames.md", ""),
    ("renamed-partner", "renames", "RUNTIME", [PY, XML, JS], "any", r"\bdefault_company_type\b|\b\w*(?:partner|patient|customer)\w*\.(?:company_type|mobile)\b(?![-.\w])|\baddress_home_id\b",
     "res.partner company_type/mobile (and hr address_home_id) removed in 20: use is_company / phone", "field-model-renames.md", ""),
    ("view-company-type", "renames", "BLOCKER", [XML], "server", r"<field name=\"company_type\"",
     "res.partner.company_type removed in 20: the view does not load (use is_company)", "field-model-renames.md", ""),
    ("renamed-analytic", "renames", "BLOCKER", [PY, XML], "any", r"\banalytic_tag_ids\b|\banalytic_account_id\b", "analytic fields -> analytic_distribution (check model)", "field-model-renames.md", ""),
    ("renamed-mail-template", "renames", "BLOCKER", [XML, PY], "any", r"name=\"report_template\"", "report_template -> report_template_ids", "field-model-renames.md", ""),
    # ---- removed in 18-20 (checked: 0 hits on 20 core + enterprise) ----------
    ("checkout-express", "website-sale", "SILENT", [PY, XML, JS], "any", r"[?&]express=1",
     "/shop/checkout ignores express=1 in 20: use try_skip_step=true", "website-sale-portal.md", ""),
    ("template-sanitize-vals", "python", "RUNTIME", [PY], "any", r"product_tmpl_id\._sanitize_vals\(",
     "product.template._sanitize_vals removed (copied 17 core write): delete the call", "python-orm.md", ""),
    ("action-target-inline", "views", "BLOCKER", [XML, PY], "any", r"""name="target">\s*inline\s*<|['"]target['"]\s*:\s*['"]inline['"]""",
     "act_window target 'inline' removed: use 'current'", "views-xml-data.md", ""),
    ("message-format", "python", "RUNTIME", [PY], "any", r"\.message_format\(",
     "mail.message.message_format() removed: return a Store payload", "python-orm.md", ""),
    ("session-logout", "controllers", "RUNTIME", [PY], "any", r"request\.session\.logout\(",
     "Session.logout() removed: odoo.http.session.logout(request.session, keep_db=True)", "controllers-http.md", ""),
    ("compute-author-raise", "python", "RUNTIME", [PY], "any", r"\braise_on_email\b",
     "_message_compute_author() lost raise_on_email (19)", "python-orm.md", ""),
    ("livechat-active", "renames", "RUNTIME", [PY, XML, JS], "any", r"\blivechat_active\b",
     "discuss.channel.livechat_active removed: use livechat_end_dt", "python-orm.md", ""),
    ("return-picking-wizard", "python", "BLOCKER", [PY, XML], "any", r"""['"]stock\.return\.picking(?:\.line)?['"]|act_stock_return_picking""",
     "stock.return.picking wizards removed: stock.picking action_return / _create_return", "python-orm.md", ""),
    ("helpdesk-ticket-type", "renames", "BLOCKER", [PY, XML, JS], "any", r"\bticket_type_id\b|helpdesk\.ticket\.type\b",
     "helpdesk.ticket.type / ticket_type_id removed in 20", "python-orm.md", ""),
    ("attachment-datas", "python", "SILENT", [PY, XML], "any", r"""\.datas\b|name="datas"|['"]datas['"]\s*:\s*(?:base64|b64|data|pdf|content|file|attach)""",
     "ir.attachment datas removed: create() drops it (empty file); use raw, read .raw.content", "python-orm.md", ""),
    # ---- controllers ------------------------------------------------------
    ("route-json", "controllers", "WARN", [PY], "any", r"type\s*=\s*['\"]json['\"]", "type='json' -> 'jsonrpc'", "controllers-http.md", "upgrade_code 18.1 (controllers/ only)"),
    ("http-imports", "controllers", "BLOCKER", [PY], "any", r"from odoo\.http import[^\n]*\b(content_disposition|Stream|STATIC_CACHE|serialize_exception|SessionExpiredException|Session\b|db_list|db_filter|dispatch_rpc|root)\b",
     "name no longer exported by odoo.http -> import from submodule", "controllers-http.md", ""),
    ("web-controllers-main", "controllers", "BLOCKER", [PY], "any", r"odoo\.addons\.web\.controllers\.main\b", "web.controllers.main split", "controllers-http.md", ""),
    ("jsonrequest", "controllers", "RUNTIME", [PY], "any", r"request\.jsonrequest", "-> request.get_json_data()", "controllers-http.md", ""),
    ("request-website", "controllers", "RUNTIME", [PY, XML], "any", r"\brequest\.website\b|get_current_website\(", "request.website removed -> request.env.website", "controllers-http.md", ""),
    ("sale-get-order", "website-sale", "RUNTIME", [PY, XML], "any", r"sale_get_order\(|\b_cart_update\(", "-> request.cart / _cart_add / _cart_update_line_quantity", "website-sale-portal.md", ""),
    ("portal-home-values", "website-sale", "SILENT", [PY], "any", r"def _prepare_home_portal_values\(", "-> _prepare_portal_counter_values + portal.entry records", "website-sale-portal.md", ""),
    # ---- views / xml ------------------------------------------------------
    ("xml-attrs", "views", "BLOCKER", [XML], "server", r"\battrs\s*=\s*\"", "attrs removed -> invisible/readonly/required expressions", "views-xml-data.md", ""),
    ("xml-states", "views", "BLOCKER", [XML], "server", r"<(button|field)\b[^>]*\bstates\s*=\s*\"", "states= removed -> invisible expression", "views-xml-data.md", ""),
    ("xml-tree", "views", "BLOCKER", [XML, PY, JS], "any", r"<tree\b|</tree>|view_mode[^\n]*\btree\b|tree_view_ref|['\"]tree['\"]\s*\)", "tree -> list", "views-xml-data.md", "upgrade_code 17.5"),
    ("xml-search-group-string", "views", "BLOCKER", [XML], "server", r"<search\b(?:(?!</search>)[\s\S])*?<group\b[^>]*\b(string|expand)\s*=",
     "<group string=/expand=> not allowed in a search view (RNG): use plain filters + <separator/>, or <group> without attributes", "views-xml-data.md", ""),
    ("xml-report-tag", "views", "BLOCKER", [XML], "server", r"<(report|act_window)\b", "<report>/<act_window> tags removed", "views-xml-data.md", ""),
    ("xml-oe-chatter", "views", "SILENT", [XML], "server", r"class=\"oe_chatter\"", "oe_chatter div vanishes -> <chatter/>", "views-xml-data.md", ""),
    ("xml-kanban-box", "views", "BLOCKER", [XML], "server", r"t-name=\"kanban-box\"|kanban_image\(|kanban_getcolor", "kanban-box -> card template", "views-xml-data.md", ""),
    ("xml-settings-block", "views", "WARN", [XML], "server", r"app_settings_block|o_setting_box", "old settings layout -> <app>/<block>/<setting>", "views-xml-data.md", ""),
    ("xml-base64", "views", "WARN", [XML], "server", r"type=\"base64\"", "type=base64 -> bytes", "views-xml-data.md", "upgrade_code 19.3"),
    ("xml-widget-renamed", "views", "RUNTIME", [XML], "any", r"widget=\"(remaining_days|selection_badge|many2many_tags_avatar_popover|boolean_toggle_labeled|section_and_note_text|iban)\"", "widget renamed/removed in 20", "backend-js-owl3.md", ""),
    ("xml-removed-layout", "views", "BLOCKER", [XML], "server", r"web\.external_layout_(bold|boxed|striped|background|clean)\b", "report layout removed in 20", "qweb-reports-mail.md", ""),
    ("portal-category-xpath", "website-sale", "BLOCKER", [XML], "server", r"portal_(client|service|vendor|common)_category|portal\.portal_docs_entry", "portal home category divs gone -> portal.entry records", "website-sale-portal.md", ""),
    ("website-sale-removed-tmpl", "website-sale", "BLOCKER", [XML], "server",
     r"inherit_id=\"website_sale\.(cart_popover|cart_summary|short_cart_summary|extra_info_option|payment_footer|payment_sale_note|cart_delivery|payment_delivery|payment_delivery_methods|products_fiscal_position|row_addresses|address_kanban|address_on_payment|address_row|billing_address_row|delivery_address_row|add_to_cart_redirect|products_add_to_cart|product_variants|product_custom_text|product_share_buttons|products_description|products_design_\w+|products_thumb_\w+|product_picture_magnify_\w+|o_wsale_offcanvas_color_attribute|s_add_to_cart_options|add_grid_or_list_option|pricelist_list|products_list_view|product_category_extra_link)\"",
     "inherits a website_sale template removed by 20", "website-sale-portal.md", ""),
    ("website-sale-inherit", "website-sale", "WARN", [XML], "server", r"inherit_id=\"website_sale\.", "website_sale override: re-diff xpaths against the 20 template", "website-sale-portal.md", ""),
    ("website-header-removed", "website", "BLOCKER", [XML, PY], "any", r"website\.(template_header_(centered_logo|contact|hamburger_full|image|magazine|slogan\w*)|option_header_off_canvas\w*|header_search_box_input)\b", "website header template removed", "website-builder-snippets.md", ""),
    ("snippet-options-old", "website", "BLOCKER", [XML, JS], "any", r"website\.snippet_options|snippet_options\"|options\.registry|@web_editor|web_editor\.|data-js=\"|builder_options\s*:|_selector\s*:\s*\[",
     "old snippet options / web_editor / 19 builder_options", "website-builder-snippets.md", ""),
    ("snippet-structure-old", "website", "BLOCKER", [XML], "server", r"snippet_structure'\]/div|hasclass\('o_panel_body'\)|t-thumbnail=", "old snippet panel registration", "website-builder-snippets.md", ""),
    # ---- server qweb -------------------------------------------------------
    ("qweb-tesc", "qweb", "SILENT", [XML], "server", r"\bt-esc\s*=", "t-esc renders NOTHING in 20 -> t-out", "qweb-reports-mail.md", "scan.py --fix-tesc"),
    ("qweb-traw", "qweb", "SILENT", [XML], "server", r"\bt-raw\s*=", "t-raw renders NOTHING in 20 -> t-out (+Markup for trusted html)", "qweb-reports-mail.md", "scan.py --fix-tesc"),
    ("qweb-tcall-tset", "qweb", "SILENT", [XML], "server", r"<t\s+t-call=\"[^\"]+\"\s*>\s*<t\s+t-set=", "t-set in t-call body no longer reaches callee -> attributes", "qweb-reports-mail.md", "upgrade_code 19.1"),
    ("mail-jinja", "qweb", "SILENT", [XML], "server", r"\$\{object\.|^\s*%\s*(if|for|endif|endfor)\b", "Jinja/Mako mail syntax -> qweb / {{ }}", "qweb-reports-mail.md", ""),
    # ---- security ---------------------------------------------------------
    ("secret-in-source", "security", "BLOCKER", [PY, XML, JS, CSV, MANIFEST, SCSS], "any",
     r"\bsk-(proj-)?[A-Za-z0-9_-]{20,}|\bglpat-[A-Za-z0-9_.-]{20,}|\bgh[pousr]_[A-Za-z0-9]{30,}|\bAKIA[0-9A-Z]{16}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----|\bxox[baprs]-[A-Za-z0-9-]{10,}",
     "credential/API key in source: remove it from the migrated copy and tell the user to revoke it", "security-ir-access.md", ""),
    ("acl-csv", "security", "BLOCKER", [CSV], "any", r"^id,", "ir.model.access.csv -> security/ir.access.csv", "security-ir-access.md", "upgrade_code 19.4"),
    ("acl-xml", "security", "BLOCKER", [XML], "server", r"model=\"(ir\.model\.access|ir\.rule)\"", "ir.model.access / ir.rule records -> ir.access", "security-ir-access.md", "upgrade_code 19.4"),
    # ---- backend js / owl --------------------------------------------------
    ("owl-static-props", "backend-js", "BLOCKER", [JS], "static", r"static\s+(props|defaultProps)\s*=", "static props THROWS in Owl 3 -> props = useProps({...})", "backend-js-owl3.md", ""),
    ("owl-removed-hooks", "backend-js", "BLOCKER", [JS], "static", r"\b(useState|useRef|useExternalListener|useChildSubEnv|onRendered)\s*\(", "Owl 2 hook removed (proxy / signal.ref / useListener)", "backend-js-owl3.md", "owl3 (partial)"),
    ("owl-custom-directive", "backend-js", "BLOCKER", [XML, JS], "static", r"t-custom-(ref|model)\b", "t-custom-ref/model undefined in 20 -> signal.ref()/signal()", "upgrade-code-tool.md", ""),
    ("owl-tmodel-tref", "backend-js", "RUNTIME", [XML, JS], "static", r"t-(model|ref)=\"(?!this\.)", "t-model/t-ref must target a signal on this", "backend-js-owl3.md", ""),
    ("owl-env-debug", "backend-js", "BLOCKER", [JS, XML], "static", r"env\.(debug|isSmall)\b", "env.debug / env.isSmall throw in 20", "backend-js-owl3.md", ""),
    ("owl-input-refname", "backend-js", "RUNTIME", [JS], "static", r"\brefName\s*:", "useInputField needs ref: signal", "backend-js-owl3.md", ""),
    ("js-odoo-define", "backend-js", "BLOCKER", [JS], "static", r"odoo\.define\s*\(", "odoo.define legacy module -> ES module rewrite", "backend-js-owl3.md", ""),
    ("js-legacy-widget", "backend-js", "BLOCKER", [JS], "static", r"\b(Widget\.extend|AbstractField|AbstractAction|AbstractController|AbstractRenderer|BasicModel|FieldRegistry|\.include\(\{)|require\(\s*['\"]web\.", "legacy widget framework removed", "backend-js-owl3.md", ""),
    ("js-patch-3arg", "backend-js", "BLOCKER", [JS], "static", r"\bpatch\(\s*[\w.]+\s*,\s*[\"']", "3-arg patch throws since 17", "backend-js-owl3.md", ""),
    ("js-old-services", "backend-js", "RUNTIME", [JS], "static", r"useService\(\s*[\"'](rpc|user|company)[\"']\s*\)|\b_lt\(|rpc_service", "service removed -> rpc / user imports", "backend-js-owl3.md", ""),
    ("js-owl-global", "backend-js", "BLOCKER", [JS], "static", r"=\s*owl\s*;|owl\.(Component|hooks|tags)\b", "global owl destructuring -> import from @odoo/owl", "backend-js-owl3.md", ""),
    ("js-kanban-widget", "backend-js", "SILENT", [JS], "static", r"\.add\(\s*[\"']kanban\.", "kanban.* field widget ignored in 20 -> card.*", "backend-js-owl3.md", ""),
    ("tmpl-owl1", "backend-js", "WARN", [XML], "static", r"owl=\"1\"", "owl=\"1\" obsolete", "backend-js-owl3.md", ""),
    ("tmpl-tesc-static", "backend-js", "WARN", [XML, JS], "static", r"\bt-(esc|raw)\s*=", "t-esc/t-raw in Owl template -> t-out", "backend-js-owl3.md", "owl3 (t-esc)"),
    ("tmpl-tslot-portal", "backend-js", "WARN", [XML, JS], "static", r"\bt-(slot|portal)\s*=", "t-slot -> t-call-slot, t-portal -> Portal", "backend-js-owl3.md", "owl3"),
    ("qunit-tests", "backend-js", "WARN", [JS], "static", r"QUnit\.(module|test)|web\.qunit_suite_tests", "QUnit removed in 20 (Hoot)", "tests-and-tours.md", ""),
    # ---- tests / tours (step keys, run helpers and tour options are checked by tour_checks) ------
    ("tour-legacy-register", "tests", "RUNTIME", [JS], "static", r"\btour\.register\(|['\"]web_tour\.tour['\"]|\bweb_tour\.tour_utils\b",
     "legacy tour.register -> registry.category(\"web_tour.tours\").add(name, {url, steps: () => [...]})", "tests-and-tours.md", ""),
    ("tour-anchor-jquery", "tests", "RUNTIME", [JS], "static", r"this\.\$anchor\b|\bactions\.(auto|text|text_blur|remove_text|drag_and_drop_native)\(",
     "run() gets {anchor: Element} + TourHelpers in 20: this.$anchor / actions.text / actions.auto are gone", "tests-and-tours.md", ""),
    ("py-phantom-js", "tests", "BLOCKER", [PY], "any", r"\bphantom_(js|run)\(", "phantom_js removed -> start_tour / browser_js", "tests-and-tours.md", ""),
    ("py-tour-old-ready", "tests", "RUNTIME", [PY], "any", r"odoo\.__DEBUG__|web_tour\.tour['\"]\]|\.tours\.\w+\.ready",
     "old tour ready= expression: drop ready= (start_tour waits on odoo.isTourReady(name))", "tests-and-tours.md", ""),
    # ---- website / public js ----------------------------------------------
    ("public-widget", "website-js", "BLOCKER", [JS], "static", r"publicWidget|public_widget|web\.public\.widget", "publicWidget removed -> Interaction", "website-interactions.md", ""),
    ("jquery", "website-js", "BLOCKER", [JS], "static", r"(?<![\w$])\$\(|\bjQuery\b|\.\$el\b|\$target\b|\$\.ajax|\$\.fn\b", "jQuery removed in 20", "website-interactions.md", ""),
    ("frontend-rpc", "website-js", "BLOCKER", [JS], "static", r"web\.ajax|ajax\.jsonRpc|this\._rpc\(|\btrigger_up\(", "legacy rpc/event bus -> rpc() / CustomEvent", "website-interactions.md", ""),
    # ---- assets / scss / icons --------------------------------------------
    ("assets-removed-bundle", "assets", "BLOCKER", [MANIFEST, XML], "any", r"web\.assets_(common|qweb)\b|web\._assets_jquery|web\.qunit_suite_tests|website\.assets_(all_wysiwyg|wysiwyg_inside)|web_editor\.assets", "asset bundle removed", "backend-js-owl3.md", ""),
    ("assets-xml-inherit", "assets", "SILENT", [XML], "server", r"inherit_id=\"(web|website|point_of_sale)\.assets_", "XML asset template inherit -> manifest assets", "backend-js-owl3.md", ""),
    ("bs4-classes", "scss", "WARN", [XML, JS, SCSS], "any", r"data-(toggle|target|dismiss|ride|slide)=|\b(ml|mr|pl|pr)-(sm-|md-|lg-|xl-)?[0-5]\b|\bfloat-(left|right)\b|\btext-(left|right)\b|\bform-group\b|\bcustom-(select|control|checkbox)\b|\bbadge-(primary|secondary|success|danger|warning|info|light|dark|pill)\b|\bsr-only\b|\bbtn-block\b|\bno-gutters\b|\bfont-weight-\w+|\bform-row\b|\bjumbotron\b|\bcard-deck\b",
     "Bootstrap 4 class/attribute", "scss-bootstrap-icons.md", ""),
    ("fa-icons", "scss", "WARN", [XML, JS, SCSS, PY], "any", r"\bfa fa-[\w-]+|icon=\"fa-[\w-]+\"|['\"]fa-[\w-]+['\"]", "Font Awesome removed in 20 -> oi/Material Symbols", "scss-bootstrap-icons.md", ""),
    ("pdfjs-classic-script", "backend-js", "RUNTIME", [XML, JS], "any", r"<script(?![^>]*type=.module)[^>]*web/static/lib/pdfjs",
     "pdf.js is an ES module in 20: type=\"module\", and use window.pdfjsLib only after it has loaded", "backend-js-owl3.md", ""),
    ("scss-removed-vars", "scss", "BLOCKER", [SCSS], "any", r"\$o-social-colors", "SCSS variable removed in 20", "scss-bootstrap-icons.md", ""),
]

def _load_config():
    """Resolve paths through env.sh (config file + auto-detection), so scan.py and the shell scripts agree."""
    import os
    import subprocess
    keys = ["ODOO20_SERVER", "ODOO20_ENTERPRISE", "ODOO20_PYTHON"]
    env_sh = Path(__file__).with_name("env.sh")
    try:
        out = subprocess.run(["bash", "-c", f'source "{env_sh}" >/dev/null 2>&1; ' + "; ".join(f'echo "${k}"' for k in keys)],
                             capture_output=True, text=True, timeout=60).stdout.splitlines()
    except Exception:  # noqa: BLE001
        out = []
    cfg = dict(zip(keys, out + [""] * len(keys)))
    for k in keys:
        cfg[k] = os.environ.get(k) or cfg.get(k, "")
    return cfg


CFG = _load_config()
SERVER20 = Path(CFG["ODOO20_SERVER"]) if CFG["ODOO20_SERVER"] else None
ENTERPRISE20 = Path(CFG["ODOO20_ENTERPRISE"]) if CFG["ODOO20_ENTERPRISE"] else None
PY20 = CFG["ODOO20_PYTHON"]
CORE20_ADDONS = [p for p in ([p for p in ([SERVER20 / "addons", SERVER20 / "odoo" / "addons"] if SERVER20 else []) + ([ENTERPRISE20] if ENTERPRISE20 else [])]) if p.is_dir()]
CORE_PY_DIRS = [p for p in ([SERVER20 / "odoo", SERVER20 / "addons"] if SERVER20 else []) + ([ENTERPRISE20] if ENTERPRISE20 else [])]


TEXT_EXT = {".py": PY, ".xml": XML, ".js": JS, ".scss": SCSS, ".css": SCSS, ".csv": CSV}
SEVERITY_ORDER = {"BLOCKER": 0, "SILENT": 1, "RUNTIME": 2, "WARN": 3}


def file_kind(path: Path):
    if path.name == "__manifest__.py":
        return MANIFEST
    if path.suffix == ".csv" and path.name != "ir.model.access.csv":
        return None
    return TEXT_EXT.get(path.suffix)


def iter_files(module: Path):
    for path in sorted(module.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or "node_modules" in path.parts:
            continue
        rel = path.relative_to(module)
        if rel.parts[:2] == ("static", "lib"):  # vendored libraries
            continue
        if file_kind(path):
            yield path


def manifest_checks(module: Path):
    findings = []
    mpath = module / "__manifest__.py"
    if not mpath.exists():
        return [dict(rule="no-manifest", area="manifest", severity="BLOCKER", file="__manifest__.py", line=0,
                     text="", message="no __manifest__.py", ref="manifest-and-modules.md", auto="")]
    try:
        manifest = ast.literal_eval(mpath.read_text())
    except Exception as e:  # noqa: BLE001
        return [dict(rule="manifest-parse", area="manifest", severity="BLOCKER", file="__manifest__.py", line=0,
                     text=str(e), message="manifest is not a literal dict", ref="manifest-and-modules.md", auto="")]
    version = str(manifest.get("version", ""))
    parts = version.split(".")
    if not (len(parts) >= 4 and parts[0] == "20") and not (2 <= len(parts) <= 3 and version):
        findings.append(("manifest-version", "BLOCKER", f"version '{version}' -> '20.0.x.y.z' (else module silently uninstallable)"))
    elif 2 <= len(parts) <= 3:
        findings.append(("manifest-version", "WARN", f"version '{version}' gets 20.0. prefixed; write it explicitly"))
    if "license" not in manifest:
        findings.append(("manifest-license", "WARN", "no license key (defaults to LGPL-3)"))
    search = CORE20_ADDONS
    siblings = module.parent
    for dep in manifest.get("depends", []) if search else []:
        if not any((p / dep / "__manifest__.py").exists() for p in search):
            sib = siblings / dep / "__manifest__.py"
            if sib.exists() and re.search(r"""['"]version['"]\s*:\s*['"]20\.""", sib.read_text(errors="replace")):
                continue  # sibling already migrated to 20
            where = "custom module: migrate it first" if sib.exists() else \
                "not in Odoo 20 core/enterprise: removed/merged or third-party (see manifest-and-modules.md)"
            findings.append((f"depends-{dep}", "BLOCKER", f"depends '{dep}': {where}"))
    for key in ("data", "demo"):
        for f in manifest.get(key, []):
            if not (module / f).exists():
                findings.append((f"missing-{key}", "BLOCKER", f"{key} file listed but missing: {f}"))
    for bundle, items in (manifest.get("assets") or {}).items():
        for item in items:
            paths = [item] if isinstance(item, str) else [p for p in item[1:] if isinstance(p, str)]
            for p in paths:
                if p.startswith(("http://", "https://")) or "*" in p or "/" not in p:
                    continue
                mod, _, rest = p.partition("/")
                if mod == module.name and not (module / rest).exists():
                    findings.append(("missing-asset", "BLOCKER", f"asset in {bundle} missing on disk: {p}"))
            if isinstance(item, str) and item.startswith(("http://", "https://")):
                findings.append(("external-asset", "WARN", f"external URL in {bundle}: {item} (vendor under static/lib/)"))
    return [dict(rule=r, area="manifest", severity=s, file="__manifest__.py", line=0, text="", message=m,
                 ref="manifest-and-modules.md", auto="") for r, s, m in findings]


STDLIB = set(getattr(sys, "stdlib_module_names", ()))


def python_import_checks(module: Path):
    """Third-party imports that the Odoo 20 venv cannot import (install blocker)."""
    import subprocess
    names = {}
    for path in module.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(errors="replace"))
        except SyntaxError as e:
            names.setdefault("__syntax__", []).append((path, e.lineno or 0, str(e)))
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods = [node.module]
            else:
                continue
            for m in mods:
                top = m.split(".")[0]
                if top in STDLIB or top in ("odoo", "__future__") or (module.parent / top).exists():
                    continue
                names.setdefault(top, []).append((path, node.lineno, m))
    findings = []
    for path, line, msg in names.pop("__syntax__", []):
        findings.append(dict(rule="py-syntax", area="python", severity="BLOCKER", file=str(path.relative_to(module)),
                             line=line, text="", message=f"syntax error: {msg}", ref="python-orm.md", auto=""))
    if not names or not PY20 or not Path(PY20).exists():
        return findings
    code = "import importlib.util,sys\nfor n in sys.argv[1:]:\n    print(n, importlib.util.find_spec(n) is not None)"
    out = subprocess.run([PY20, "-c", code, *names], capture_output=True, text=True).stdout.split()
    ok = dict(zip(out[::2], out[1::2]))
    for top, uses in sorted(names.items()):
        if ok.get(top) == "True":
            continue
        path, line, full = uses[0]
        findings.append(dict(rule="py-missing-lib", area="python", severity="BLOCKER",
                             file=str(path.relative_to(module)), line=line, text=f"import {full}",
                             message=f"'{top}' not importable in {PY20} ({len(uses)} use(s)): pip install it into the "
                                     "Odoo 20 venv and declare it in external_dependencies, or port the code",
                             ref="python-orm.md", auto=""))
    return findings


_CORE_DEFS = None


def _core_defs():
    """name -> ["file:line:    def name(args...", ...] for every method defined in Odoo 20 core/enterprise (one grep)."""
    global _CORE_DEFS
    if _CORE_DEFS is None:
        import subprocess
        _CORE_DEFS = {}
        out = subprocess.run(["grep", "-rnE", "--include=*.py", r"^\s+def [A-Za-z_]\w*\(", *map(str, CORE_PY_DIRS)],
                             capture_output=True, text=True).stdout if CORE_PY_DIRS else ""
        for line in out.splitlines():
            m = re.search(r"def ([A-Za-z_]\w*)\(", line)
            if m:
                _CORE_DEFS.setdefault(m.group(1), []).append(line)
    return _CORE_DEFS


_SIBLING_DEFS = {}


def _sibling_defs(module: Path):
    """Method names defined by the other custom modules next to this one (possible super() targets)."""
    key = str(module.parent)
    if key not in _SIBLING_DEFS:
        names = set()
        for p in module.parent.glob("*/**/*.py"):
            if module in p.parents or "__pycache__" in p.parts:
                continue
            names.update(re.findall(r"^\s+def (\w+)\(", p.read_text(errors="replace"), re.M))
        _SIBLING_DEFS[key] = names
    return _SIBLING_DEFS[key]


def _calls_super_same(fn) -> bool:
    for node in ast.walk(fn):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == fn.name
                and isinstance(node.func.value, ast.Call) and getattr(node.func.value.func, "id", "") == "super"):
            return True
    return False


_FILE_TEXT = {}


def _file_mentions(path, model):
    """True if a class of the core file is the model: `_name = 'model'`, or `_inherit = 'model'` (a single
    string: a model whose _inherit is a list of mixins is another model)."""
    if path not in _FILE_TEXT:
        try:
            _FILE_TEXT[path] = Path(path).read_text(errors="replace")
        except OSError:
            _FILE_TEXT[path] = ""
    return re.search(rf"""_(inherit|name)\s*=\s*['"]{re.escape(model)}['"]""", _FILE_TEXT[path]) is not None


def override_signature_checks(module: Path):
    """Methods overriding an Odoo 20 core method with a different positional signature."""
    import subprocess
    findings = []
    if not CORE_PY_DIRS:
        return findings
    # methods the module calls itself (other than through super()) are its own helpers, not core hooks
    called = set()
    for p in module.rglob("*.py"):
        if "__pycache__" not in p.parts:
            txt = re.sub(r"super\([^)]*\)\.\w+\(", "", p.read_text(errors="replace"))
            called.update(re.findall(r"\.(\w+)\(", txt))
            called.update(re.findall(r"""["'](_\w+)["']""", txt))  # getattr(self, "_name") dispatch
    for p in module.rglob("*.xml"):
        xml = p.read_text(errors="replace")
        called.update(re.findall(r'name="(\w+)"', xml))
        called.update(re.findall(r"\.(\w+)\(", xml))  # server actions / cron code: model._cron_x()
    for path in module.rglob("*.py"):
        if "__pycache__" in path.parts or "tests" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(errors="replace"))
        except SyntaxError:
            continue
        for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
            new_model = any(isinstance(st, ast.Assign) and any(getattr(t, "id", "") == "_name" for t in st.targets)
                            for st in cls.body)
            inherits = []
            for stmt in cls.body:
                if isinstance(stmt, ast.Assign) and any(getattr(t, "id", "") == "_inherit" for t in stmt.targets):
                    try:
                        v = ast.literal_eval(stmt.value)
                    except Exception:  # noqa: BLE001
                        continue
                    inherits = [v] if isinstance(v, str) else list(v)
            if not inherits:
                continue
            for fn in [b for b in cls.body if isinstance(b, ast.FunctionDef)]:
                if fn.name.startswith("__"):
                    continue
                ours = [a.arg for a in fn.args.posonlyargs + fn.args.args]
                hits = _core_defs().get(fn.name, [])
                if not hits:
                    if new_model:
                        continue
                    if _calls_super_same(fn) and fn.name not in _sibling_defs(module):
                        # an override that calls super() of a method nobody defines any more: dead hook,
                        # whatever its name prefix (e.g. _get_compatible_payment_methods)
                        findings.append(dict(rule="override-gone", area="python", severity="RUNTIME",
                                             file=str(path.relative_to(module)), line=fn.lineno, text=f"def {fn.name}",
                                             message=f"'{fn.name}' calls super() but no Odoo 20 module (nor a sibling custom module) defines it: the hook was renamed or removed, so this override is never called and its super() would fail",
                                             ref="python-orm.md", auto=""))
                        continue
                    if fn.name in called:
                        continue
                    if fn.name.startswith("_") and not any(fn.name.startswith(p) for p in ("_compute_", "_inverse_", "_search_", "_onchange_", "_check_", "_get_", "_prepare_", "_default_")):
                        findings.append(dict(rule="override-gone", area="python", severity="WARN",
                                             file=str(path.relative_to(module)), line=fn.lineno, text=f"def {fn.name}",
                                             message=f"'{fn.name}' is not defined anywhere in Odoo 20: if it overrode a core hook, that hook was renamed/removed (override never called)",
                                             ref="python-orm.md", auto=""))
                    continue
                # keep the definitions that can be in this model's MRO: the ORM base classes, or files
                # that name one of the inherited models (a same-named method of another model is not a
                # super() target, e.g. sign.request._schedule_activity vs a sale.order helper)
                related = [h for h in hits if "/odoo/orm/" in h or "/odoo/models" in h
                           or any(_file_mentions(h.split(":", 1)[0], model) for model in inherits)]
                if not related:
                    continue
                hits = related
                sigs = set()
                multiline = False
                for h in hits[:40]:
                    m = re.search(rf"def {re.escape(fn.name)}\((.*)", h)
                    if not m or ")" not in m.group(1):
                        multiline = True  # multi-line definition: signature not comparable from one line
                        continue
                    params = []
                    for p in m.group(1).split(")")[0].split(","):
                        p = p.strip().split(":")[0].split("=")[0].strip()
                        if p.startswith("*"):
                            break  # keyword-only / varargs from here on: not positional
                        if p and p != "/":
                            params.append(p)
                    sigs.add(tuple(params))
                ours_t = tuple(ours)
                if sigs and not multiline and len(ours_t) not in {len(s) for s in sigs}:
                    best = min(sigs, key=lambda s: abs(len(s) - len(ours_t)))
                    if True:
                        findings.append(dict(rule="override-signature", area="python", severity="RUNTIME",
                                             file=str(path.relative_to(module)), line=fn.lineno,
                                             text=f"def {fn.name}({', '.join(ours)})",
                                             message=f"Odoo 20 defines {fn.name}({', '.join(best)}): align the override signature and super() call",
                                             ref="python-orm.md", auto=""))
    return findings


XMLID_RX = re.compile(
    r"""(?:\bref|inherit_id|action|t-call|parent|groups|t-snippet)\s*=\s*"([^"]+)"|ref\(\s*['"]([a-z0-9_]+\.[\w.]+)['"]\s*\)|\bid\s*=\s*"([a-z0-9_]+\.[\w]+)\"""")
_XMLID_CACHE = {}


def _module_dir20(mod):
    for base in CORE20_ADDONS:
        if (base / mod / "__manifest__.py").exists():
            return base / mod
    return None


def _xmlid_exists(mod, name):
    """True/False, or None when the module itself is not in Odoo 20 (the depends check reports that)."""
    import subprocess
    key = (mod, name)
    if key not in _XMLID_CACHE:
        d = _module_dir20(mod)
        if d is None:
            _XMLID_CACHE[key] = None
        elif name.startswith(("model_", "field_", "module_", "access_")):
            _XMLID_CACHE[key] = True  # generated xmlids
        else:
            pat = rf'id="({re.escape(mod)}\.)?{re.escape(name)}"|^{re.escape(name)},'
            r = subprocess.run(["grep", "-rlE", "--include=*.xml", "--include=*.csv", pat, str(d)], capture_output=True, text=True)
            ok = bool(r.stdout.strip())
            if not ok:  # defined with its full name by another module (e.g. base.default_website lives in website)
                roots = [str(p) for p in CORE20_ADDONS]
                r = subprocess.run(["grep", "-rlE", "--include=*.xml", "--include=*.csv",
                                    rf'id="{re.escape(mod)}\.{re.escape(name)}"|^{re.escape(mod)}\.{re.escape(name)},', *roots],
                                   capture_output=True, text=True)
                ok = bool(r.stdout.strip())
            _XMLID_CACHE[key] = ok
    return _XMLID_CACHE[key]


def xmlid_checks(module: Path):
    """External xmlids (other modules) referenced by this module's XML that do not exist in Odoo 20."""
    findings, seen = [], set()
    for path in sorted(module.rglob("*.xml")):
        if path.relative_to(module).parts[0] == "static":
            continue
        text = path.read_text(errors="replace")
        # commented-out markup is not code: blank it, keeping line numbers
        text = re.sub(r"<!--.*?-->", lambda m: re.sub(r"[^\n]", " ", m.group(0)), text, flags=re.S)
        for i, line in enumerate(text.splitlines(), 1):
            for m in XMLID_RX.finditer(line):
                raw = next(g for g in m.groups() if g)
                for ref in raw.split(","):
                    ref = ref.strip()
                    if not re.fullmatch(r"[a-z0-9_]+\.[a-zA-Z0-9_.]+", ref):
                        continue
                    mod, _, name = ref.partition(".")
                    if mod == module.name or (module.parent / mod).exists():
                        continue
                    if (ref, path) in seen:
                        continue
                    seen.add((ref, path))
                    if _xmlid_exists(mod, name) is False:
                        findings.append(dict(rule="xmlid-missing", area="views", severity="BLOCKER",
                                             file=str(path.relative_to(module)), line=i, text=line.strip()[:160],
                                             message=f"'{ref}' does not exist in Odoo 20 (renamed/removed): find its replacement in the 20 module",
                                             ref="views-xml-data.md", auto=""))
    return findings


CRUD_OPERATIONS = {"c", "r", "u", "d", "cr", "cu", "cd", "ru", "rd", "ud", "cru", "crd", "cud", "rud", "crud"}


def misc_checks(module: Path):
    """Checks that need file context: CSS Color 4 syntax in SCSS, ir.access operation values,
    payment.provider state in code that deals with payment providers."""
    import csv
    findings = []

    def add(rule, area, sev, path, line, text, msg, ref):
        findings.append(dict(rule=rule, area=area, severity=sev, file=str(path.relative_to(module)), line=line,
                             text=text.strip()[:160], message=msg, ref=ref, auto=""))

    css4 = re.compile(r"\b(rgba?|hsla?)\(\s*[0-9.]+(%|deg)?\s+[0-9.]+%?\s+[0-9.]+%?\s*(/|\))")
    state_rx = re.compile(r"""\(\s*['"]state['"]\s*,\s*['"](!=|=|in|not in)['"]\s*,\s*[\[(]?\s*['"](disabled|enabled|test)['"]"""
                          r"""|\.state\s*(==|!=)\s*['"](disabled|enabled|test)['"]""")
    for path in module.rglob("*"):
        if not path.is_file() or "__pycache__" in path.parts or "/lib/" in str(path):
            continue
        if path.suffix == ".scss":  # .css is served as is; only SCSS goes through libsass
            for i, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                if css4.search(line) and not line.lstrip().startswith("//"):
                    add("scss-css4-color", "scss", "BLOCKER", path, i, line,
                        "libsass (Odoo's SCSS compiler) rejects the CSS Color 4 space syntax, e.g. rgb(0 0 0 / 15%): "
                        "the whole bundle fails to compile -> rgba(0, 0, 0, 0.15)", "scss-bootstrap-icons.md")
        elif path.name == "ir.access.csv":
            try:
                rows = list(csv.DictReader(path.read_text(errors="replace").splitlines()))
            except csv.Error:
                continue
            for i, row in enumerate(rows, 2):
                op = (row.get("operation") or "").strip()
                if op not in CRUD_OPERATIONS:
                    add("ir-access-operation", "security", "BLOCKER", path, i, ",".join(v or "" for v in row.values()),
                        f"operation '{op}' is not a valid value: letters in 'crud' order (e.g. 'cr', not 'rc'); "
                        "an invalid value is inserted as NULL and the install fails", "security-ir-access.md")
        elif path.suffix == ".xml" and path.relative_to(module).parts[0] != "static":
            findings += _qweb_xml_checks(module, path)
            findings += _mail_template_checks(module, path)
        elif path.suffix == ".py":
            text = path.read_text(errors="replace")
            findings += _binary_bytes_checks(module, path, text)
            if not re.search(r"payment\.provider|payment_provider|from odoo\.addons\.payment", text):
                continue
            if re.search(r"^\s+state\s*=\s*fields\.", text, re.M):
                continue  # the file's own models have a state field: these lines are about them
            for i, line in enumerate(text.splitlines(), 1):
                if state_rx.search(line) and not line.lstrip().startswith("#"):
                    add("payment-provider-state", "python", "BLOCKER", path, i, line,
                        "payment.provider.state removed in 20: 'disabled' -> active=False, 'enabled' -> is_live=True, "
                        "'test' -> is_live=False (check the model this line is about)", "python-orm.md")
    return findings


def _finding(module, path, line, text, rule, area, sev, msg, ref):
    return dict(rule=rule, area=area, severity=sev, file=str(path.relative_to(module)), line=line,
                text=text.strip()[:160], message=msg, ref=ref, auto="")


def _binary_bytes_checks(module, path, text):
    """base64.b64encode(...) written as a value (dict value, item or attribute assignment) without
    .decode(): Odoo 20 binary fields reject bytes (TypeError 'use BinaryValue instead of bytes')."""
    findings = []
    lines = text.splitlines()
    for m in re.finditer(r"base64\.(b64encode|encodebytes)\(", text):
        depth, i = 1, m.end()
        while i < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        if text[i:i + 7] == ".decode":
            continue
        before = text[text.rfind("\n", 0, m.start()) + 1:m.start()]
        if before.lstrip().startswith("#"):
            continue
        # value written to a binary field: 'datas' / image* keys of a dict or subscript, or a record attribute
        if re.search(r"""(['"](datas|image\w*)['"]\s*(:|\]\s*=)\s*|\b(self|rec|record|\w+_id|\w*partner\w*|\w*attachment\w*)\.\w+\s*=\s*)$""", before):
            line = text.count("\n", 0, m.start()) + 1
            findings.append(_finding(module, path, line, lines[line - 1], "binary-bytes", "python", "RUNTIME",
                                     "Odoo 20 binary fields reject bytes: write base64 text (b64encode(...).decode()), "
                                     "odoo.tools.BinaryBytes(raw), or ir.attachment 'raw' with the raw bytes", "python-orm.md"))
    return findings


def _qweb_xml_checks(module, path):
    """Server QWeb: t-call attributes are Python expressions in Odoo 20; Owl-only / removed
    directives; layout parameters a nested template no longer sees after the 19.1 t-call conversion."""
    import ast
    from lxml import etree
    findings = []
    try:
        root = etree.parse(str(path)).getroot()
    except (etree.XMLSyntaxError, OSError):
        return findings
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        # client-side (Owl) templates of backend views (kanban <templates>, list/form archs) accept t-key
        if any(a.tag in ("templates", "kanban", "list", "form") for a in el.iterancestors() if isinstance(a.tag, str)):
            continue
        if "t-field" in el.attrib and el.tag in ("table", "tbody", "thead", "tfoot", "tr", "td", "li", "ul", "ol", "dl", "dt", "dd"):
            findings.append(_finding(module, path, el.sourceline, etree.tostring(el).decode()[:160].split("\n")[0],
                                     "qweb-tfield-tag", "qweb", "RUNTIME",
                                     f"t-field on <{el.tag}> fails when the template is rendered: put a <span t-field=...> inside it",
                                     "qweb-reports-mail.md"))
        for attr in ("t-key", "t-nocache"):
            if attr in el.attrib:
                findings.append(_finding(module, path, el.sourceline, etree.tostring(el).decode()[:160].split("\n")[0],
                                         "qweb-unknown-directive", "qweb", "WARN",
                                         f"{attr} is not a server QWeb directive in 20 (warning 'Unknown directives' at "
                                         "every render): remove it", "qweb-reports-mail.md"))
        call = el.get("t-call")
        if not call:
            continue
        for key, value in el.attrib.items():
            if key.startswith("t-") or key.endswith((".f", ".translate")) or key.startswith("{") or not value.strip():
                continue
            try:
                ast.parse(value.strip(), mode="eval")
            except SyntaxError:
                findings.append(_finding(module, path, el.sourceline, f'<t t-call="{call}" {key}="{value}">',
                                         "qweb-tcall-attr", "qweb", "BLOCKER",
                                         f"attribute {key} of a t-call is evaluated as a Python expression in 20: the "
                                         "page fails to render (use name.f for text, or drop it)", "qweb-reports-mail.md"))
        if call == "portal.portal_layout" and "breadcrumbs_searchbar" in el.attrib:
            for inner in el.iter():
                if inner is not el and inner.get("t-call") == "portal.portal_searchbar" and "breadcrumbs_searchbar" not in inner.attrib:
                    findings.append(_finding(module, path, inner.sourceline, f'<t t-call="portal.portal_searchbar" ...>',
                                             "qweb-tcall-scope", "qweb", "SILENT",
                                             "breadcrumbs_searchbar is given to portal.portal_layout only: the searchbar "
                                             "called in its body does not see it and the page loses its breadcrumbs "
                                             "(19.1 t-call conversion) -> pass it to the searchbar call too, as core does",
                                             "qweb-reports-mail.md"))
    return findings


def _mail_template_checks(module, path):
    """mail.template data that set recipients: use_default_to defaults to True in 20 and ignores them."""
    from lxml import etree
    findings = []
    try:
        root = etree.parse(str(path)).getroot()
    except (etree.XMLSyntaxError, OSError):
        return findings
    for rec in root.iter("record"):
        if rec.get("model") != "mail.template":
            continue
        fields = {f.get("name"): f for f in rec.iter("field")}
        given = [n for n in ("email_to", "partner_to") if n in fields and (fields[n].text or fields[n].get("eval") or "").strip() not in ("", "False")]
        if given and "use_default_to" not in fields:
            findings.append(_finding(module, path, rec.sourceline, f'<record id="{rec.get("id")}" model="mail.template">',
                                     "mail-template-default-to", "qweb", "SILENT",
                                     f"use_default_to defaults to True in 20 and ignores {' / '.join(given)}: add "
                                     '<field name="use_default_to" eval="False"/>', "qweb-reports-mail.md"))
    return findings


def _core_lines(pattern, *globs):
    """Lines of Odoo 20 core/enterprise that match (grep -E), without file names."""
    import subprocess
    if not CORE_PY_DIRS:
        return []
    return subprocess.run(["grep", "-rhE", *(f"--include={g}" for g in globs), pattern, *map(str, CORE_PY_DIRS)],
                          capture_output=True, text=True).stdout.splitlines()


_MODEL_NAME_RX = re.compile(r"""\b_name\s*(?::\s*\w+\s*)?=\s*(?:_\w+\s*=\s*)?['"]([a-z][\w.]*)['"]""")
_CORE_MODELS = None
_SIBLING_MODELS = {}


def _known_models(module: Path):
    """Model names defined in Odoo 20 and in the custom modules next to this one."""
    global _CORE_MODELS
    if _CORE_MODELS is None:
        _CORE_MODELS = {m for line in _core_lines(r"\b_name\s*(:\s*\w+\s*)?=", "*.py") for m in _MODEL_NAME_RX.findall(line)}
    key = str(module.parent)
    if key not in _SIBLING_MODELS:
        _SIBLING_MODELS[key] = {m for p in module.parent.glob("*/**/*.py") if "__pycache__" not in p.parts
                                for m in _MODEL_NAME_RX.findall(p.read_text(errors="replace"))}
    return _CORE_MODELS | _SIBLING_MODELS[key]


def model_missing_checks(module: Path):
    """Models this module uses that neither Odoo 20 nor a custom module defines (removed or merged in 20)."""
    if not CORE_PY_DIRS:
        return []
    known, findings = _known_models(module), []

    def check(path, line, text, model, sev):
        # only names of the form a.b: a single word is too often something else
        if re.fullmatch(r"[a-z_]\w*(\.\w+)+", model) and model not in known:
            findings.append(_finding(module, path, line, text, "model-missing", "renames", sev,
                                     f"model '{model}' does not exist in Odoo 20 (removed or merged into another model): "
                                     "find its replacement, or the module that has to be migrated first", "field-model-renames.md"))

    for path in sorted(module.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(errors="replace")
        lines = text.splitlines()
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_inherit" for t in node.targets):
                names = node.value.elts if isinstance(node.value, (ast.List, ast.Tuple)) else [node.value]
                sev = "BLOCKER"
            elif isinstance(node, ast.Subscript) and (getattr(node.value, "attr", "") == "env" or getattr(node.value, "id", "") == "env"):
                names, sev = [node.slice], "RUNTIME"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("Many2one", "One2many", "Many2many") \
                    and getattr(node.func.value, "id", "") == "fields":
                names = node.args[:1] + [k.value for k in node.keywords if k.arg == "comodel_name"]
                sev = "BLOCKER"
            else:
                continue
            for n in names:
                if isinstance(n, ast.Constant) and isinstance(n.value, str):
                    check(path, n.lineno, lines[n.lineno - 1], n.value, sev)
    from lxml import etree
    for path in sorted(module.rglob("*.xml")):
        if path.relative_to(module).parts[0] == "static":
            continue
        try:
            root = etree.parse(str(path)).getroot()
        except (etree.XMLSyntaxError, OSError):
            continue
        for rec in root.iter("record"):
            check(path, rec.sourceline, f'<record id="{rec.get("id")}" model="{rec.get("model")}">', rec.get("model") or "", "BLOCKER")
            for f in rec.iterchildren("field"):
                if f.get("name") in ("model", "res_model") and (f.text or "").strip():
                    check(path, f.sourceline, f'<field name="{f.get("name")}">{f.text.strip()}</field>', f.text.strip(), "BLOCKER")
    return findings


def _imported_names(tree):
    """local name -> (module, original name) of the `from x import y as z` lines."""
    return {a.asname or a.name: (n.module, a.name) for n in ast.walk(tree)
            if isinstance(n, ast.ImportFrom) and n.module and not n.level for a in n.names}


def monkeypatch_checks(module: Path):
    """CoreClass.method = my_function where Odoo 20 does not know the method any more: the patch never runs."""
    import subprocess
    findings = []
    for path in sorted(module.rglob("*.py")):
        if "__pycache__" in path.parts or "tests" in path.parts or not CORE_PY_DIRS:
            continue
        try:
            tree = ast.parse(path.read_text(errors="replace"))
        except SyntaxError:
            continue
        imported = _imported_names(tree)
        for node in tree.body:
            if not (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Attribute) and isinstance(node.value, (ast.Name, ast.Lambda))):
                continue
            cls, attr = getattr(node.targets[0].value, "id", ""), node.targets[0].attr
            mod = imported.get(cls, ("",))[0]
            if not mod.startswith("odoo.") or (mod.startswith("odoo.addons.") and (module.parent / mod.split(".")[2]).is_dir()):
                continue  # not core code
            if not subprocess.run(["grep", "-rlwF", "-m1", "--include=*.py", attr, *map(str, CORE_PY_DIRS)], capture_output=True, text=True).stdout:
                findings.append(_finding(module, path, node.lineno, f"{cls}.{attr} = ...", "monkeypatch-gone", "python", "SILENT",
                                         f"Odoo 20 never uses '{attr}': this patch of {cls} raises nothing and never runs -> "
                                         "override the method that replaced it (_inherit or a controller subclass)", "python-orm.md"))
    return findings


def _routes(path: Path):
    """(url, class, method, type, auth, has readonly, function node) of every @route in the file."""
    try:
        text = path.read_text(errors="replace")
        if "route(" not in text:
            return
        tree = ast.parse(text)
    except (SyntaxError, OSError):
        return
    for cls in [n for n in tree.body if isinstance(n, ast.ClassDef)]:
        for fn in [n for n in cls.body if isinstance(n, ast.FunctionDef)]:
            for dec in fn.decorator_list:
                if not (isinstance(dec, ast.Call) and getattr(dec.func, "attr", getattr(dec.func, "id", "")) == "route"):
                    continue
                kw = {k.arg: k.value for k in dec.keywords}
                urls = [a for a in [*dec.args, kw.get("route")] if a is not None]
                urls = [e for a in urls for e in (a.elts if isinstance(a, (ast.List, ast.Tuple)) else [a])]
                for url in urls or [None]:
                    if url is None or isinstance(url, ast.Constant) and isinstance(url.value, str):
                        yield (url.value if url else None, cls.name, fn.name, getattr(kw.get("type"), "value", None),
                               getattr(kw.get("auth"), "value", None), "readonly" in kw, fn)


_CORE_ROUTES = None


def _core_routes():
    """url -> [(addon, class, method, type)] for the controllers of Odoo 20."""
    global _CORE_ROUTES
    if _CORE_ROUTES is None:
        _CORE_ROUTES = {}
        for root in CORE20_ADDONS:
            for path in root.glob("*/controllers/**/*.py"):
                for url, cls, method, rtype, *_rest in _routes(path):
                    if url:
                        _CORE_ROUTES.setdefault(url, []).append((path.relative_to(root).parts[0], cls, method, rtype))
    return _CORE_ROUTES


def route_checks(module: Path):
    """URLs that Odoo 20 core owns but this module serves without overriding the core method, and
    auth='none' routes that write without readonly=False."""
    findings = []
    for path in sorted(module.rglob("*.py")):
        if "__pycache__" in path.parts or "tests" in path.parts:
            continue
        for url, _cls, method, _rtype, auth, has_readonly, fn in _routes(path):
            core = [c for c in _core_routes().get(url, ()) if c[0] != module.name] if url else []
            if core and all(c[2] != method for c in core):  # an override keeps the method name
                addon, ccls, cmethod, ctype = core[0]
                findings.append(_finding(module, path, fn.lineno, f"@route('{url}') def {method}", "route-shadow", "controllers", "SILENT",
                                         f"Odoo 20 serves {url} in {addon} {ccls}.{cmethod} (type {ctype or 'http'}) and this method does not "
                                         "override it: only one of the two answers -> give it its own URL, or override the core method",
                                         "controllers-http.md"))
            if auth == "none" and not has_readonly and "env" in {getattr(n, "attr", "") for n in ast.walk(fn)} and any(
                    isinstance(n, ast.Call) and getattr(n.func, "attr", "") in ("create", "write", "unlink") for n in ast.walk(fn)):
                findings.append(_finding(module, path, fn.lineno, f"auth='none' def {method}", "route-none-readonly", "controllers", "WARN",
                                         "auth='none' routes are readonly unless told otherwise: with a database replica (and in tests) "
                                         "the write fails, and a broad except hides the retry -> readonly=False", "controllers-http.md"))
    return findings


def identity_checked_calls(module: Path):
    """Calls to core methods decorated with @check_identity in Odoo 20: from server code they return an
    identity-check action (or raise outside HTTP) instead of doing the work."""
    import subprocess
    if not CORE_PY_DIRS:
        return []
    out = subprocess.run(["grep", "-rn", "-A3", "--include=*.py", "@check_identity", *map(str, CORE_PY_DIRS)],
                         capture_output=True, text=True).stdout
    names = set(re.findall(r"def (\w+)\(", out))
    if not names:
        return []
    rx = re.compile(r"\.(" + "|".join(sorted(names)) + r")\(")
    # names that are also everyday list/set/object methods: only flag them in an auth context,
    # otherwise every list.remove() is reported
    ambiguous = {"remove", "enable", "revoke"}
    auth_ctx = re.compile(r"env\[|res\.users|api_?key|device|totp|passkey|password", re.I)
    findings = []
    for path in module.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        for i, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            m = rx.search(line)
            if m and m.group(1) in ambiguous and not auth_ctx.search(line):
                continue
            if m and not line.lstrip().startswith(("def ", "#", ">>>")):
                findings.append(dict(rule="identity-checked-call", area="python", severity="RUNTIME",
                                     file=str(path.relative_to(module)), line=i, text=line.strip()[:160],
                                     message=f"{m.group(1)}() is @check_identity in Odoo 20: called from code it returns an identity popup "
                                             "action and does nothing (or raises outside HTTP). Use the underlying API (e.g. write 'password' / _change_password)",
                                     ref="python-orm.md", auto=""))
    return findings


def _static_js(module: Path):
    for path in sorted((module / "static").rglob("*.js")) if (module / "static").is_dir() else []:
        rel = path.relative_to(module)
        if rel.parts[:2] != ("static", "lib") and "node_modules" not in rel.parts:
            yield path, rel


def js_objects(src: str):
    """Rough JS scan: every {...} with its top-level keys, e.g. {"start": 10, "keys": {"trigger": (pos, next_char)}}.
    Skips strings, template literals and comments; good enough for tour step objects."""
    objs, stack, i, n = [], [], 0, len(src)
    while i < n:
        c = src[i]
        if c in "\"'`":
            j = i + 1
            while j < n and src[j] != c:
                j += 2 if src[j] == "\\" else 1
            i = j + 1
            continue
        if src.startswith("//", i):
            i = src.find("\n", i) if src.find("\n", i) != -1 else n
            continue
        if src.startswith("/*", i):
            i = src.find("*/", i + 2) + 2 if src.find("*/", i + 2) != -1 else n
            continue
        top = stack[-1] if stack else None
        if c in "{[(":
            frame = {"kind": c, "start": i, "keys": {}, "expect": c == "{", "parent": top["kind"] if top else ""}
            stack.append(frame)
            if c == "{":
                objs.append(frame)
        elif c in "}])":
            if stack:
                stack.pop()
        elif c == "," and top and top["kind"] == "{":
            top["expect"] = True
        elif top and top["kind"] == "{" and top["expect"] and (c.isalpha() or c in "_$"):
            m = re.compile(r"(?:async\s+)?([A-Za-z_$][\w$]*)\s*([:(])").match(src, i)
            if m:
                top["keys"][m.group(1)] = (i, src[m.end():m.end() + 40].lstrip()[:1], src[m.end():m.end() + 200])
            top["expect"] = False
        elif not c.isspace():
            if top and top["kind"] == "{":
                top["expect"] = False
        i += 1
    return objs


_TOUR_SCHEMA = None


def _tour_schema():
    """Allowed tour-step keys, tour option keys and run helpers, read from Odoo 20's web_tour."""
    global _TOUR_SCHEMA
    if _TOUR_SCHEMA is None:
        steps, tour, helpers = set(), set(), set()
        base = SERVER20 / "addons/web_tour/static/src" if SERVER20 else None
        plugin = base / "tour_plugin.js" if base else None
        if plugin and plugin.exists():
            text = plugin.read_text()
            for m in re.finditer(r"const stepSchema\w*\s*=\s*\{(.*?)\n\};", text, re.S):
                steps |= set(re.findall(r"^\s{4}(\w+)\s*:", m.group(1), re.M))
            m = re.search(r"const tourSchema\s*=\s*\{(.*?)\n\};", text, re.S)
            tour = set(re.findall(r"^\s{4}(\w+)\s*:", m.group(1), re.M)) if m else set()
            for f in (base / "tour_helpers").glob("*.js"):
                helpers |= set(re.findall(r"^\s{4}(?:async\s+)?([a-zA-Z]\w*)\s*\(", f.read_text(), re.M))
            helpers -= {"constructor", "get", "if", "for", "while", "switch"}
        _TOUR_SCHEMA = (steps, tour, helpers)
    return _TOUR_SCHEMA


TOUR_KEY_HINTS = {
    "extra_trigger": "make it a separate step (trigger only) before this one, or fold it into the trigger (:has(), parent selector)",
    "in_modal": "scope the trigger: '.modal ...'",
    "position": "rename to tooltipPosition",
    "edition": "isActive: ['community'] or ['enterprise']",
    "mobile": "isActive: ['mobile'] or ['desktop']",
    "auto": "isActive: ['auto']",
    "shadow_dom": "use the :shadow pseudo-selector in the trigger",
    "isCheck": "drop it: a step without run only waits for its trigger",
    "allowInvisible": "use :not(:visible) or :hidden in the trigger",
    "allowDisabled": "drop it (or wait with :enabled)",
    "consumeEvent": "drop it",
    "noPrepend": "drop it",
    "width": "drop it",
}


def tour_checks(module: Path):
    """Odoo 20 validates tours strictly (web_tour/static/src/tour_plugin.js): unknown step/tour keys log a
    console.error, which fails the HttpCase. Also flags string run helpers that no longer exist and steps
    that relied on the pre-18 implicit click."""
    steps_ok, tour_ok, helpers = _tour_schema()
    if not steps_ok:
        return []
    dom_js = SERVER20 / "addons/web/static/lib/hoot-dom/helpers/dom.js"
    hoot_pseudo = set(re.findall(r'\.set\("([\w-]+)"', dom_js.read_text())) if dom_js.exists() else set()
    from_file = module.parent / ".migration" / f"{module.name}.from"
    src_ver = from_file.read_text().strip() if from_file.exists() else ""
    if not src_ver:  # not prepared by prepare.sh: 16.0.1.0.0 style manifest version
        m = re.search(r"""['"]version['"]\s*:\s*['"](1[0-9])\.0\.""", (module / "__manifest__.py").read_text(errors="replace")) \
            if (module / "__manifest__.py").exists() else None
        src_ver = f"{m.group(1)}.0" if m else ""
    if not src_ver:  # /x/odoo16_custom/..., /x/odoo-17/..., /x/16.0/... (same heuristic as prepare.sh)
        m = re.search(r"(?:odoo[_-]?|v|/)(1[0-9])(?:[._-]0)?(?:[_/-]|$)", str(module))
        src_ver = f"{m.group(1)}.0" if m else ""
    implicit_click = bool(src_ver) and float(src_ver) < 18
    findings = []

    def add(path, src, pos, sev, rule, msg):
        line = src.count("\n", 0, pos) + 1
        findings.append(dict(rule=rule, area="tests", severity=sev, file=str(path), line=line,
                             text=src.splitlines()[line - 1].strip()[:160], message=msg, ref="tests-and-tours.md", auto=""))

    for path, rel in _static_js(module):
        src = path.read_text(errors="replace")
        if not ("web_tour" in src or "tour" in str(rel).lower()):
            continue
        for obj in js_objects(src):
            keys = obj["keys"]
            if "trigger" in keys and obj["parent"] != "(" and "steps" not in keys:
                for k, (pos, _, _) in keys.items():
                    if k not in steps_ok:
                        hint = TOUR_KEY_HINTS.get(k, "not a tour step key in 20")
                        add(rel, src, pos, "RUNTIME", "tour-step-key", f"step key '{k}' fails the 20 step schema: {hint}")
                tpos, _, trest = keys["trigger"]
                tm = re.match(r"\s*([\"'`])(.*?)\1", trest)
                if tm:
                    bad = [b for b in re.findall(r":(input|button|text|odd|even|gt\(|lt\(|parent|header|animated|image|file|password|radio|checkbox|submit|reset)(?![\w-])", re.sub(r"\[[^\]]*\]|'[^']*'|\"[^\"]*\"", "", tm.group(2)))
                           if b.rstrip("(") not in hoot_pseudo]
                    if bad:
                        add(rel, src, tpos, "RUNTIME", "tour-jquery-selector",
                            f"jQuery-only selector :{bad[0].rstrip('(')} in trigger: 20 tours use hoot-dom selectors (CSS + :contains :has :visible :hidden :first :last :eq :iframe :shadow :empty :selected :value)")
                if "run" in keys:
                    pos, nxt, rest = keys["run"]
                    if re.match(r"\s*(function\s*\(\s*\)\s*\{\s*\}|\(\s*\)\s*=>\s*\{\s*\}|\)\s*\{\s*\})", rest):
                        add(rel, src, pos, "RUNTIME", "tour-empty-run",
                            "empty run function fails the 20 step schema: delete run (a step without run only waits for its trigger)")
                    m = re.match(r"\s*([\"'`])(.*?)\1", rest)
                    if m:
                        for todo in m.group(2).split("&&"):
                            action = re.match(r"\s*(\w*)", todo).group(1)
                            if action and action not in helpers:
                                new = {"text": "edit", "text_blur": "edit … && click body", "auto": "click", "drag_and_drop_native": "drag_and_drop"}.get(action)
                                add(rel, src, pos, "RUNTIME", "tour-run-helper",
                                    f"run helper '{action}' does not exist in 20" + (f" -> '{new}'" if new else ""))
                elif implicit_click:
                    add(rel, src, keys["trigger"][0], "WARN", "tour-implicit-click",
                        f"no run: on Odoo {src_ver} this step clicked its trigger; since 18 it only waits. Add run: \"click\" if the tour needs it")
            if "steps" in keys:
                pos, nxt, _ = keys["steps"]
                if nxt == "[" and "web_tour.tours" in src[max(0, obj["start"] - 300):obj["start"]]:
                    add(rel, src, pos, "RUNTIME", "tour-steps-array", "steps must be a function in 20: steps: () => [...]")
                if "url" in keys and rel.parts[:2] == ("static", "tests") and "web_tour.tours" in src[max(0, obj["start"] - 300):obj["start"]]:
                    add(rel, src, keys["url"][0], "RUNTIME", "tour-url-ignored",
                        "Odoo 20 ignores the tour's url when a test starts it (up to 19 it redirected there): "
                        "pass that url to start_tour(url, name) in the Python test")
                if tour_ok and "web_tour.tours" in src[max(0, obj["start"] - 300):obj["start"]]:
                    for k, (kpos, _, _) in keys.items():
                        if k not in tour_ok:
                            add(rel, src, kpos, "RUNTIME", "tour-option-key",
                                f"tour option '{k}' fails the 20 tour schema (only {', '.join(sorted(tour_ok))}): "
                                + ("drop it" if k in ("test", "sequence", "wait_for", "checkDelay", "rainbowMan", "saveAs") else "move it"))
    return findings


# ---- import resolution --------------------------------------------------------------------------

_JS_DEFINED = None
_JS_ALIASES = None
_JS_EXPORTS = {}


def _js_defined_names():
    """Module names declared with odoo.define(...) in core libs (e.g. @odoo/owl)."""
    global _JS_DEFINED
    if _JS_DEFINED is None:
        import subprocess
        roots = [str(p) for p in CORE20_ADDONS]
        out = subprocess.run(["grep", "-rhoE", "--include=*.js", r"odoo\.define\(\s*[\"'][^\"']+[\"']", *roots],
                             capture_output=True, text=True).stdout if roots else ""
        _JS_DEFINED = set(re.findall(r"[\"']([^\"']+)[\"']", out))
    return _JS_DEFINED


def _js_aliases():
    """`/** @odoo-module alias=@odoo/hoot */` headers: alias -> file (e.g. @odoo/hoot, @odoo/hoot-dom)."""
    global _JS_ALIASES
    if _JS_ALIASES is None:
        import subprocess
        roots = [str(p) for p in CORE20_ADDONS]
        out = subprocess.run(["grep", "-rnoE", "--include=*.js", r"@odoo-module\s+alias=[^ *]+", *roots],
                             capture_output=True, text=True).stdout if roots else ""
        _JS_ALIASES = {}
        for line in out.splitlines():
            path, _, rest = line.partition(":")
            _JS_ALIASES.setdefault(rest.split("alias=")[-1].strip(), Path(path))
    return _JS_ALIASES


def _resolve_js(spec: str, module: Path, importer: Path):
    """Path of the file an import points to, None if it cannot exist, "?" if it is not a file we can check."""
    if spec in _js_aliases():
        return _js_aliases()[spec]
    if spec.startswith("."):
        base = (importer.parent / spec).resolve()
    elif spec.startswith("@"):
        addon, _, rest = spec[1:].partition("/")
        roots = [module.parent] + CORE20_ADDONS
        adir = next((r / addon for r in roots if (r / addon / "__manifest__.py").exists()), None)
        if adir is None:
            return "?" if spec in _js_defined_names() or not CORE20_ADDONS else None
        if rest.startswith("../"):
            base = adir / "static" / rest[3:]
        else:
            base = adir / "static" / "src" / rest
    else:
        return "?"  # bare specifiers (luxon, chart.js...) come from odoo.define'd libs
    for cand in (base.with_name(base.name + ".js"), base / "index.js", base):
        if cand.is_file():
            return cand
    return "?" if spec in _js_defined_names() else None


def _js_exports(path: Path, module: Path, depth=0):
    """Names a JS module exports, or None when unknown (re-export chains, odoo.define)."""
    key = str(path)
    if key in _JS_EXPORTS:
        return _JS_EXPORTS[key]
    src = path.read_text(errors="replace")
    names = set(re.findall(r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function\*?|class|const|let|var)\s+([\w$]+)", src, re.M))
    for block in re.findall(r"export\s*\{([^}]*)\}", src):
        for part in block.split(","):
            part = part.strip()
            if part:
                names.add(part.split(" as ")[-1].strip())
    for m in re.finditer(r"export\s+(?:const|let|var)\s+([\w$]+)\s*=.*?,\s*([\w$]+)\s*=", src):
        names.update(m.groups())
    for star in re.findall(r"export\s*\*\s*from\s*[\"']([^\"']+)[\"']", src):
        target = _resolve_js(star, module, path)
        sub = _js_exports(target, module, depth + 1) if isinstance(target, Path) and depth < 4 else None
        if sub is None:
            _JS_EXPORTS[key] = None
            return None
        names |= sub
    if path.name == "owl.js":  # esbuild bundle: __export(index_exports, { App: () => App, ... })
        m = re.search(r"__export\(index_exports,\s*\{(.*?)\}\);", src, re.S)
        names = set(re.findall(r"^\s*([\w$]+):\s*\(\)\s*=>", m.group(1), re.M)) if m else None
        compat = path.parents[2] / "src" / "owl2"  # web/static/src/owl2: Owl 2 names put back on `owl`
        if names is not None and compat.is_dir():
            for f in compat.glob("*.js"):
                names |= set(re.findall(r"^owl\.([\w$]+)\s*=", f.read_text(errors="replace"), re.M))
    if "odoo.define(" in src and not names:
        names = None
    _JS_EXPORTS[key] = names
    return names


def js_import_checks(module: Path):
    """Every import in the module's JS must resolve to a file that exists in Odoo 20 (or in this project), and
    every named import must be exported there. A missing file breaks the whole asset bundle
    ("missing dependencies"); a missing name is undefined at runtime."""
    if not CORE20_ADDONS:
        return []
    owl_js = next((p / "web/static/lib/owl/owl.js" for p in CORE20_ADDONS if (p / "web/static/lib/owl/owl.js").exists()), None)
    rx = re.compile(r"^\s*(?:import|export)\s+([^;]*?)\s*from\s*[\"']([^\"']+)[\"']|^\s*import\s*[\"']([^\"']+)[\"']", re.M | re.S)
    findings = []
    for path, rel in _static_js(module):
        src = path.read_text(errors="replace")
        for m in rx.finditer(src):
            what, spec = (m.group(1) or ""), (m.group(2) or m.group(3))
            line = src.count("\n", 0, m.start(2) if m.group(2) else m.start(3)) + 1
            text = src.splitlines()[line - 1].strip()[:160]
            target = owl_js if spec == "@odoo/owl" and owl_js else _resolve_js(spec, module, path)
            if target is None:
                findings.append(dict(rule="js-import-missing", area="backend-js", severity="BLOCKER", file=str(rel), line=line,
                                     text=text, message=f"'{spec}' does not exist in Odoo 20: the whole asset bundle fails to load. Find where it moved",
                                     ref="backend-js-owl3.md", auto=""))
                continue
            if not isinstance(target, Path):
                continue
            named = re.search(r"\{([^}]*)\}", what)
            if not named or what.lstrip().startswith("*"):
                continue
            exports = _js_exports(target, module)
            if exports is None:
                continue
            missing, named_as = [], {}
            for part in named.group(1).split(","):
                name = part.strip().split(" as ")[0].strip()
                named_as[name] = part.strip().split(" as ")[-1].strip()
                if name and name != "default" and name not in exports:
                    missing.append(name)
            if missing:
                body = src[:m.start()] + src[m.end():]
                used = [n for n in missing
                        if re.search(rf"(?<![\w$.]){re.escape(named_as.get(n, n))}(?![\w$])", body)]
                if used:
                    findings.append(dict(rule="js-import-name", area="backend-js", severity="BLOCKER", file=str(rel), line=line,
                                         text=text, message=f"'{spec}' does not export {', '.join(used)} in Odoo 20 (undefined at runtime): "
                                                           "grep the 20 source for the new name/location", ref="backend-js-owl3.md", auto=""))
                else:
                    findings.append(dict(rule="js-import-name", area="backend-js", severity="WARN", file=str(rel), line=line,
                                         text=text, message=f"'{spec}' does not export {', '.join(missing)} in Odoo 20; unused here: delete the import",
                                         ref="backend-js-owl3.md", auto=""))
    return findings


ODOO_MODULE_ALIASES = {"models", "fields", "api", "tools", "http", "exceptions", "osv", "service", "release", "modules", "tests"}
ODOO_ATTR_HINTS = {
    "fields.datetime": "odoo.fields no longer re-exports Python's datetime: fields.Datetime.now() or `from datetime import datetime`",
    "fields.date": "odoo.fields no longer re-exports Python's date: fields.Date.today() / fields.Date.context_today(rec)",
    "models.NewId": "moved: `from odoo.api import NewId`",
    "models.ValidationError": "import it from odoo.exceptions",
    "api.returns": "@api.returns was removed: drop the decorator",
    "exceptions.Warning": "-> UserError",
    "tools.ustr": "removed: use str()",
}


def _odoo_module_attributes(tree):
    """(module alias target, attribute, line) for `X.attr` where X comes from `from odoo import X` at module
    level and is not rebound in the enclosing function (a `fields` argument is not odoo.fields)."""
    bound = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "odoo" and node.level == 0:
            for a in node.names:
                if a.name in ODOO_MODULE_ALIASES:
                    bound[a.asname or a.name] = a.name
    if not bound:
        return []
    found = []

    def local_names(fn):
        if isinstance(fn, ast.Lambda):
            return {a.arg for a in fn.args.args}
        names = {a.arg for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs}
        names |= {x.arg for x in (fn.args.vararg, fn.args.kwarg) if x}
        for node in ast.walk(fn):
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                names.add(node.id)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names.update(a.asname or a.name.split(".")[0] for a in node.names)
        return names

    def visit(node, hidden):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            hidden = hidden | local_names(node)
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id in bound and node.value.id not in hidden):
            found.append((bound[node.value.id], node.attr, node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, hidden)

    module_level = {t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
    visit(tree, module_level)
    return found


_CORE_PATCHES = None


def _core_module_patches():
    """(module, attribute) that core addons add to odoo modules at load time, e.g. fields.Serialized."""
    global _CORE_PATCHES
    if _CORE_PATCHES is None:
        import subprocess
        _CORE_PATCHES = set()
        out = subprocess.run(["grep", "-rhoE", "--include=*.py", r"^\s*(" + "|".join(sorted(ODOO_MODULE_ALIASES)) + r")\.\w+\s*=",
                              *map(str, CORE_PY_DIRS)], capture_output=True, text=True).stdout if CORE_PY_DIRS else ""
        for m in re.finditer(r"(\w+)\.(\w+)\s*=", out):
            _CORE_PATCHES.add((m.group(1), m.group(2)))
    return _CORE_PATCHES


def py_odoo_import_checks(module: Path):
    """Every `odoo.*` import must work on Odoo 20: really imported with ODOO20_PYTHON, so re-exports count."""
    import subprocess
    if not SERVER20 or not PY20 or not Path(PY20).exists():
        return []
    own = {module.name} | {p.name for p in module.parent.iterdir() if (p / "__manifest__.py").exists()}
    wanted = {}  # (modname, name or None) -> first (file, line, guarded)
    attr_uses = {}  # ("odoo.fields", "datetime") -> first (file, line, False): `fields.datetime` after `from odoo import fields`
    attr_count = {}
    for path in module.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(errors="replace"))
        except SyntaxError:
            continue
        guarded = set()  # imports inside `try: ... except ImportError` (or broader)
        for t in ast.walk(tree):
            if isinstance(t, ast.Try) and any(h.type is None or any(
                    getattr(n, "id", "") in ("ImportError", "ModuleNotFoundError", "Exception")
                    for n in ast.walk(h.type)) for h in t.handlers):
                guarded |= {id(n) for stmt in t.body for n in ast.walk(stmt)}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module and node.module.split(".")[0] == "odoo":
                items = [(node.module, a.name) for a in node.names if a.name != "*"]
            elif isinstance(node, ast.Import):
                items = [(a.name, None) for a in node.names if a.name.split(".")[0] == "odoo"]
            else:
                continue
            for mod, name in items:
                parts = mod.split(".")
                if len(parts) > 2 and parts[1] == "addons" and parts[2] in own:
                    continue
                wanted.setdefault((mod, name), (path.relative_to(module), node.lineno, id(node) in guarded))
        for attr_mod, attr, line in _odoo_module_attributes(tree):
            attr_uses.setdefault((f"odoo.{attr_mod}", attr), (path.relative_to(module), line, False))
            attr_count[(f"odoo.{attr_mod}", attr)] = attr_count.get((f"odoo.{attr_mod}", attr), 0) + 1
    patched = _core_module_patches()
    attr_uses = {k: v for k, v in attr_uses.items() if (k[0].split(".", 1)[1], k[1]) not in patched}
    for key, value in attr_uses.items():
        wanted.setdefault(key, value)
    if not wanted:
        return []
    probe = r'''
import importlib, json, sys
import odoo.init  # sets odoo._, odoo._lt, odoo.SUPERUSER_ID, odoo.Command like a running server
import odoo.addons
for p in json.loads(sys.argv[1]):
    if p not in odoo.addons.__path__:
        odoo.addons.__path__.append(p)
res = {}
for mod, name in json.loads(sys.argv[2]):
    key = f"{mod}|{name or ''}"
    try:
        m = importlib.import_module(mod)
    except ModuleNotFoundError as e:
        res[key] = "nomodule" if e.name and mod.startswith(e.name) or (e.name or "").startswith(mod) else f"error: {e}"
        continue
    except Exception as e:
        res[key] = f"error: {type(e).__name__}: {e}"
        continue
    if name and not hasattr(m, name):
        try:
            importlib.import_module(f"{mod}.{name}")
        except ModuleNotFoundError:
            res[key] = "noname"
            continue
        except Exception as e:
            res[key] = f"error: {type(e).__name__}: {e}"
            continue
    res[key] = "ok"
print(json.dumps(res))
'''
    addon_roots = [str(p) for p in CORE20_ADDONS]
    import os
    env = dict(os.environ, PYTHONPATH=str(SERVER20))
    try:
        out = subprocess.run([PY20, "-c", probe, json.dumps(addon_roots), json.dumps(list(wanted))],
                             capture_output=True, text=True, env=env, cwd=str(SERVER20), timeout=600).stdout
        res = json.loads(out.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        return []
    findings = []
    for (mod, name), (rel, line, is_guarded) in sorted(wanted.items(), key=lambda x: (str(x[1][0]), x[1][1])):
        status = res.get(f"{mod}|{name or ''}", "ok")
        if status == "ok":
            continue
        full = f"{mod}.{name}" if name else mod
        if (mod, name) in attr_uses and status == "noname":
            short = f"{mod.split('.', 1)[1]}.{name}"
            hint = ODOO_ATTR_HINTS.get(short, "grep the Odoo 20 source for its new name or location")
            findings.append(dict(rule="odoo-attr-missing", area="python", severity="RUNTIME", file=str(rel), line=line,
                                 text=short, message=f"'{short}' does not exist in Odoo 20 ({mod} has no '{name}'): "
                                 f"AttributeError when the line runs. {hint}"
                                 + (f" ({attr_count[(mod, name)]} uses in the module: grep them all)" if attr_count.get((mod, name), 0) > 1 else ""),
                                 ref="python-orm.md", auto=""))
            continue
        if (mod, name) in attr_uses:
            continue  # the module itself is reported by its import line
        if is_guarded and status in ("nomodule", "noname"):
            sev, msg = "SILENT", (f"'{full}' does not exist in Odoo 20 and the import is inside try/except ImportError: "
                                  "on 20 the except branch always runs, so the feature is silently off. Import the new name")
        elif status == "nomodule":
            sev, msg = "BLOCKER", f"'{mod}' does not exist in Odoo 20: the module fails to import. Grep the 20 source for its new location"
        elif status == "noname":
            sev, msg = "BLOCKER", f"'{name}' is not importable from '{mod}' in Odoo 20: find where it moved or what replaced it"
        else:
            sev, msg = "WARN", f"could not verify import of '{full}' ({status[:120]})"
        findings.append(dict(rule="py-odoo-import", area="python", severity=sev, file=str(rel), line=line,
                             text=f"import {full}", message=msg, ref="python-orm.md", auto=""))
    return findings


def class_structure_checks(module: Path):
    """AST/XML checks that need more than one line: duplicate methods, overrides that drop super(),
    group_expand signatures, origin-only computes, views written under another module's XML ID."""
    findings = []

    def add(rule, severity, path, line, text, message, ref):
        findings.append(dict(rule=rule, area="python" if path.suffix == ".py" else "views", severity=severity,
                             file=str(path.relative_to(module)), line=line, text=text, message=message,
                             ref=ref, auto=""))

    for path in module.rglob("*.py"):
        if "__pycache__" in path.parts or "tests" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(errors="replace"))
        except SyntaxError:
            continue
        for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
            assigns = {}
            for st in cls.body:
                if isinstance(st, ast.Assign):
                    for t in st.targets:
                        if isinstance(t, ast.Name):
                            try:
                                assigns[t.id] = ast.literal_eval(st.value)
                            except Exception:  # noqa: BLE001
                                assigns[t.id] = None
            inherit = assigns.get("_inherit")
            inherits = [inherit] if isinstance(inherit, str) else list(inherit or [])
            fns = [b for b in cls.body if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef))]
            # 1. same method defined twice in one class: Python keeps the last one only
            seen = {}
            for fn in fns:
                decos = [ast.unparse(d) for d in fn.decorator_list]
                if any(d.endswith((".setter", ".getter", ".deleter")) or "overload" in d for d in decos):
                    continue
                if fn.name in seen:
                    add("duplicate-method", "SILENT", path, fn.lineno, f"def {fn.name}",
                        f"'{fn.name}' is defined twice in {cls.name} (first at line {seen[fn.name]}): only this one exists. "
                        "Typical after renaming _name_search -> name_search or name_get -> _compute_display_name; merge them",
                        "python-orm.md")
                else:
                    seen[fn.name] = fn.lineno
            # 2. res.users._login override that does not call super(): skips auth_passkey/auth_ldap
            if "res.users" in inherits and "_name" not in assigns:
                for fn in fns:
                    if fn.name == "_login" and not _calls_super_same(fn):
                        add("login-no-super", "RUNTIME", path, fn.lineno, "def _login",
                            "_login replaces the core login without super(): auth_passkey (auto-installed) and "
                            "other _login overrides are skipped; call super() and adjust around it", "python-orm.md")
            # 3. group_expand methods are called with (values, domain) in 20
            expand = set()
            for node in ast.walk(cls):
                if isinstance(node, ast.keyword) and node.arg == "group_expand" and isinstance(node.value, ast.Constant) \
                        and isinstance(node.value.value, str):
                    expand.add(node.value.value)
            for fn in fns:
                npos = len(fn.args.posonlyargs + fn.args.args)
                if fn.name in expand and npos > 3 and not fn.args.vararg:
                    add("group-expand-signature", "RUNTIME", path, fn.lineno, f"def {fn.name}",
                        "group_expand methods are called as method(values, domain) in 20 (no order): "
                        "TypeError when grouping", "python-orm.md")
            # 4. computes that only assign self._origin: new records stay unassigned
            for fn in fns:
                if not fn.name.startswith("_compute"):
                    continue
                for node in ast.walk(fn):
                    if isinstance(node, ast.For) and ast.unparse(node.iter) == "self._origin":
                        add("compute-origin-only", "RUNTIME", path, node.lineno, "for ... in self._origin",
                            "the compute assigns self._origin only: the 20 form onchange computes new records too and "
                            "fails with 'Compute method failed to assign'; loop over self and read rec._origin",
                            "python-orm.md")
                        break
    # 5. view records written under another module's XML ID: validated with that module's fields
    for path in module.rglob("*.xml"):
        if "static" in path.relative_to(module).parts:
            continue
        txt = path.read_text(errors="replace")
        for m in re.finditer(r'<record\s+id="([a-z0-9_]+)\.([a-z0-9_]+)"\s+model="ir\.ui\.view"\s*>(.*?)</record>', txt, re.S):
            if m.group(1) != module.name and 'name="arch"' in m.group(3):
                add("foreign-view-arch", "RUNTIME", path, txt.count("\n", 0, m.start()) + 1, f'record id="{m.group(1)}.{m.group(2)}"',
                    f"view arch written under {m.group(1)}'s XML ID: it is validated when {m.group(1)} loads, before this "
                    f"module's fields exist, so updating {m.group(1)} fails. Make it a view of this module and switch the "
                    "original off (active False)", "views-xml-data.md")
    return findings


def scan(module: Path, area=None):
    findings = (manifest_checks(module) + python_import_checks(module) + py_odoo_import_checks(module)
                + js_import_checks(module) + tour_checks(module)
                + override_signature_checks(module) + xmlid_checks(module) + identity_checked_calls(module)
                + misc_checks(module) + class_structure_checks(module) + model_missing_checks(module)
                + monkeypatch_checks(module) + route_checks(module))
    compiled = [(r, re.compile(r[5], re.M)) for r in RULES]
    for path in iter_files(module):
        kind = file_kind(path)
        rel = path.relative_to(module)
        in_static = rel.parts[0] == "static"
        try:
            content = path.read_text(errors="replace")
        except OSError:
            continue
        if path.suffix == ".xml":  # commented-out markup is not code: blank it, keeping offsets/line numbers
            content = re.sub(r"<!--.*?-->", lambda m: re.sub(r"[^\n]", " ", m.group(0)), content, flags=re.S)
        elif path.suffix == ".py":  # same for Python comments and docstrings
            content = _blank_py_comments(content)
        elif path.suffix == ".js":  # and for JS comments: whole-line // comments and /* ... */ blocks
            content = re.sub(r"(?m)^[ \t]*//.*$", lambda m: " " * len(m.group(0)), content)
            content = re.sub(r"(?m)^[ \t]*/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), content, flags=re.S)
        line_starts = [0] + [m.end() for m in re.finditer(r"\n", content)]
        lines = content.splitlines()
        for rule, rx in compiled:
            rid, rarea, sev, kinds, where, _, msg, ref, auto = rule
            if area and rarea != area:
                continue
            if kind not in kinds:
                continue
            if where == "static" and not in_static or where == "server" and in_static:
                continue
            if rid == "acl-csv" and path.name != "ir.model.access.csv":
                continue
            for m in rx.finditer(content):
                # ^\s* may start on the blank lines above: report the line of the first real character
                lineno = bisect.bisect_right(line_starts, m.start() + len(m.group(0)) - len(m.group(0).lstrip()))
                line = lines[lineno - 1].strip() if lineno - 1 < len(lines) else ""
                findings.append(dict(rule=rid, area=rarea, severity=sev, file=str(rel), line=lineno,
                                     text=line[:160], message=msg, ref=ref, auto=auto))
    # a specific rule already explains this line: drop the generic import finding
    specific = {(f["file"], f["line"]) for f in findings if f["rule"] not in ("js-import-name", "js-import-missing", "py-odoo-import")}
    findings = [f for f in findings if f["rule"] not in ("js-import-name", "js-import-missing", "py-odoo-import")
                or (f["file"], f["line"]) not in specific]
    if area:
        findings = [f for f in findings if f["area"] == area]
    findings.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], f["area"], f["file"], f["line"]))
    return findings


def _blank_py_comments(text):
    """The text with comments and docstrings replaced by spaces, offsets and line numbers kept."""
    import io
    import tokenize
    starts = [0] + [m.end() for m in re.finditer(r"\n", text)]
    out, at_start = text, True  # at_start: the next token begins a statement
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text, newline="").readline))
    except (tokenize.TokenError, SyntaxError):  # e.g. Python 2 code
        return re.sub(r"(?m)^[ \t]*#.*$", lambda m: " " * len(m.group(0)), text)
    for tok, after in zip(tokens, tokens[1:] + [None]):
        docstring = tok.type == tokenize.STRING and at_start and after and after.type in (tokenize.NEWLINE, tokenize.COMMENT)
        if tok.type == tokenize.COMMENT or docstring:
            a, b = starts[tok.start[0] - 1] + tok.start[1], starts[tok.end[0] - 1] + tok.end[1]
            out = out[:a] + re.sub(r"[^\r\n]", " ", out[a:b]) + out[b:]
        if tok.type not in (tokenize.COMMENT, tokenize.NL):
            at_start = tok.type in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT)
    return out


def fix_tesc(module: Path):
    """Mechanical t-esc/t-raw -> t-out in every XML file (server and static)."""
    changed = []
    for path in module.rglob("*.xml"):
        if "static/lib" in str(path):
            continue
        text = path.read_text()
        new = re.sub(r"\bt-(esc|raw)(\s*=)", r"t-out\2", text)
        if new != text:
            path.write_text(new)
            changed.append(str(path.relative_to(module)))
    return changed


def fa_icons(module: Path):
    names = {}
    for path in iter_files(module):
        for m in re.finditer(r"\bfa-([a-z0-9-]+)", path.read_text(errors="replace")):
            n = m.group(1)
            if n in {"fw", "lg", "2x", "3x", "4x", "5x", "spin", "pulse", "stack", "inverse", "border", "li", "ul"}:
                continue
            names[n] = names.get(n, 0) + 1
    wishlist = SERVER20 / "addons/web/tooling/icons/icons_wishlist.txt" if SERVER20 else None
    available = set(wishlist.read_text().split()) if wishlist and wishlist.exists() else set()
    return names, available


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("module")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--area")
    ap.add_argument("--fix-tesc", action="store_true", help="rewrite t-esc/t-raw to t-out, then scan")
    ap.add_argument("--icons", action="store_true", help="list fa-* icon names used and exit")
    ap.add_argument("--summary", action="store_true", help="counts only")
    args = ap.parse_args()
    module = Path(args.module).resolve()

    if args.icons:
        names, available = fa_icons(module)
        for n, c in sorted(names.items(), key=lambda x: -x[1]):
            print(f"{c:4d}  fa-{n}")
        if not available:
            print("(ODOO20_SERVER not configured: cannot list the available icon names)")
        print(f"\n{len(names)} distinct fa icons; pick replacements from {len(available)} names in icons_wishlist.txt")
        return 0
    if args.fix_tesc:
        for f in fix_tesc(module):
            print(f"t-out: {f}")

    findings = scan(module, args.area)
    if args.json:
        print(json.dumps(findings, indent=1))
    else:
        counts = {}
        for f in findings:
            counts.setdefault(f["severity"], {}).setdefault(f["area"], 0)
            counts[f["severity"]][f["area"]] += 1
        if not args.summary:
            cur = None
            for f in findings:
                key = (f["severity"], f["area"])
                if key != cur:
                    print(f"\n== {f['severity']} / {f['area']}")
                    cur = key
                auto = f"  [auto: {f['auto']}]" if f["auto"] else ""
                loc = f"{f['file']}:{f['line']}" if f["line"] else f["file"]
                print(f"  {loc}  {f['rule']}: {f['message']}{auto}")
                if f["text"]:
                    print(f"      {f['text']}")
        print("\nSUMMARY " + module.name)
        for sev in sorted(counts, key=SEVERITY_ORDER.get):
            print(f"  {sev:8s} " + ", ".join(f"{a}={n}" for a, n in sorted(counts[sev].items())))
        if not findings:
            print("  clean")
    return 1 if any(f["severity"] in ("BLOCKER", "SILENT") for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())

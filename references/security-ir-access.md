# Security to Odoo 20 (`ir.access` replaces ACLs and record rules)

## What changed (install blocker)

- **Odoo 20 has no `ir.model.access` and no `ir.rule` model.** One model, `ir.access`
  (`odoo/addons/base/models/ir_access.py`), holds both.
- A leftover `ir.model.access.csv` fails, because the CSV model is taken from the file name. XML
  `<record model="ir.rule">` records fail the same way.
- Access is **default deny**. Every model the module defines needs at least one row.

`security/ir.access.csv`:

```csv
id,name,model_id,group_id/id,operation,domain
access_property_user,property user,bay.vista.property,base.group_user,crud,
access_property_public,property public read,bay.vista.property,base.group_everyone,r,"[('website_published', '=', True)]"
rule_property_company,property multi-company,bay.vista.property,,crud,"[('company_id', 'in', company_ids + [False])]"
```

- `model_id` is the **model name** (`sale.order`), not `model_sale_order`.
- `operation` is a subset of `crud`.
- `domain` empty means all records. Its eval context: `user`, `time`, `company_ids`, `company_id`.
- A row **with** a group grants: rows for the same group are OR-ed.
- A row **without** a group is a restriction AND-ed for everybody. This is how a global `ir.rule`
  (multi-company) becomes one row.
- Grant to everyone, including public/portal: `base.group_everyone`. Internal users:
  `base.group_user`. Portal: `base.group_portal`. Public: `base.group_public`.

## Converting

1. `run_upgrade_code.sh` runs `19.4-00-ir-access` with core on the path, so implied groups resolve.
2. Review every WARNING/ERROR it printed. Common ones:
   - An old ACL row with an empty `group_id` gave access to **everyone, including public users**.
     The script maps it to `base.group_everyone` with the same permissions.
     - If the model is internal-only data, **narrow it to `base.group_user`** (or the module's
       groups) instead of keeping public write access.
     - Keep `base.group_everyone` only where the website/portal really reads it, and give those
       rows only `r` plus a published/ownership domain.
     - Record the decision in the report.
   - Rules without a group become group-less restriction rows. Check the domain still makes sense
     as an AND restriction.
   - Rules with `perm_*` flags map to `operation` letters. Check the letters.
3. Delete any leftover `ir.model.access.csv` / `ir.rule` records and make sure the manifest lists
   `security/ir.access.csv` after the group XML.

## Groups (19+)

- `res.groups.category_id` no longer exists. Groups hang from a **privilege**
  (`res.groups.privilege`, fields `name`, `category_id`, `sequence`, `description`). The privilege
  hangs from an `ir.module.category`.
- `users` → `user_ids` on res.groups.
- `groups_id` → `group_ids` on res.users, views, menus and actions.

Old:

```xml
<record id="module_category_x" model="ir.module.category"><field name="name">X</field></record>
<record id="group_x_admin" model="res.groups">
    <field name="name">Admin</field>
    <field name="category_id" ref="module_category_x"/>
    <field name="implied_ids" eval="[(4, ref('base.group_user'))]"/>
    <field name="users" eval="[(4, ref('base.user_admin'))]"/>
</record>
```

Odoo 20 (pattern from `odoo/addons/base/security/base_groups.xml`):

```xml
<record id="module_category_x" model="ir.module.category"><field name="name">X</field></record>
<record id="res_groups_privilege_x" model="res.groups.privilege">
    <field name="name">X</field>
    <field name="category_id" ref="module_category_x"/>
</record>
<record id="group_x_admin" model="res.groups">
    <field name="name">Admin</field>
    <field name="privilege_id" ref="res_groups_privilege_x"/>
    <field name="implied_ids" eval="[(4, ref('base.group_user'))]"/>
    <field name="user_ids" eval="[(4, ref('base.user_admin'))]"/>
</record>
```

## Also check

- `groups="..."` attributes in views, fields and menus: every group xmlid must exist in 20.
  Grep for it in core and enterprise.
- `sudo()` in public controllers: keep it minimal, and never trust request params in domains.
  Run the `odoo-security` skill checklist on controllers.


### Preserve the combined rule semantics

Adding an own-record group grant beside an unrestricted internal-user grant
does not restrict that user: applicable grants are OR-ed. Compare the entire
source ACL/rule combination, including implied groups and administrator
exemptions, with the resulting grants/restrictions. Where a source restriction
was conditional on a role, a group-less restriction may express that condition;
it only narrows existing grants and never creates access. Test an actual own-only
user, another record, an administrator and public CRUD denial after loading data.
Core proof: ir_access._compute_kind and BaseModel._access_domain.

Pattern, proven on a "sales own documents" case: a module granted its agents full `sale.order`
access without a domain. On the old version the sales rule still limited an agent who was also an
"own documents" salesperson; on 20 the two grants add up and that agent sees every order. Restore it
with group-less restrictions whose domain depends on the user, **one row per operation**, each lifted
for every group that 20 core already grants more on that operation (here the accounting grants that
20 added: `r` for read-only accountants, `ru` for invoicing users), so the restriction never removes
access core gives by itself:

```csv
rule_x_agent_own_read,...,sale.order,,r,"[(1, '=', 1)] if not user.has_group('my_module.group_agent') or user.has_group('sales_team.group_sale_salesman_all_leads') or not user.has_group('sales_team.group_sale_salesman') or user.has_group('account.group_account_invoice') or user.has_group('account.group_account_readonly') else ['|', ('user_id', '=', user.id), ('user_id', '=', False)]"
rule_x_agent_own_update,...,sale.order,,u,"... same condition without group_account_readonly ..."
rule_x_agent_own_create_delete,...,sale.order,,cd,"... same condition without the accounting groups ..."
```

A non-literal domain is evaluated per user at each check (`ir.access` only pre-evaluates literal
domains), so `user.has_group()` in it is safe. Test it with each kind of user: the restricted one,
the ones each condition lifts, a plain salesperson (core rule unchanged), and a refused write.

### `operation` values

`operation` is a selection whose keys are the letters in `crud` order (`ir_access.py`
`CRUD_SELECTION`): `cr` is valid, `rc` is not. An invalid value is inserted as NULL and the install
stops with `null value in column "operation"`. `scan.py` rule `ir-access-operation`.

- **Vendor groups that grant administration to everyone.** A module group that implies
  `base.group_erp_manager` or `base.group_system` and is also given to every new user
  (`base.default_user_group`, or `base.default_user` on old versions) makes every new internal user
  an administrator. Check `implied_ids` of the module's groups; drop the admin implication unless the
  module needs it, and note that old versions stored implied memberships per user (the data upgrade
  must review those users).

## Reading and writing through relations (silent on reads)

- **A one2many or many2many to records the user may not read is empty.** 17 raised an AccessError,
  20 returns an empty recordset without any message, so `if not partner.sale_order_ids:` takes the
  wrong branch. Read such a relation with `sudo()` in server code, and test the method as the least
  privileged user that reaches it.
- **Writing a many2many needs read access to the target model.** 17 allowed it; 20 raises
  "Failed to write field ...". Grant `r`, or write that field with `sudo()` after checking the ids.
- **Core fields got `groups`**: e.g. `stock.picking.production_ids` is only for `mrp.group_mrp_user`.
  Server code that runs for other users reads them with `sudo()`.
- **A grant without a domain on `mail.activity` (or another model whose access follows its document)
  opens every record.** Its core access goes through the document; a row `...,mail.activity,<group>,crud,`
  is OR-ed to it, so the group reads the activities of documents it cannot open. On 17 the same ACL
  line gave nothing extra. Drop the row, or give it a domain.

## Domain fields

- **Fields used in an `ir.access` domain must be stored or have a `search=` method**; a converted
  rule pointing at a plain compute fails when evaluated.

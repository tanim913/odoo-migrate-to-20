# Later changes in the old version, and upgrading an existing database

Two jobs that come after the first migration. The old version often keeps getting new development
while the Odoo 20 code is being tested, and one day a real database has to be updated with it.

## 1. Bring later commits of the old version to the migrated code

Do not migrate the module again: that loses every decision made by hand. Merge only what changed.

1. **Know the starting point.** Write down the old commit the 20 code contains (in `MIGRATION_20.md` or
   the project notes), and the new one. `git log --stat <from>..<to>` on the old repository is the list
   of work.
2. **Report first, then apply:**
   ```bash
   python3 $S/catchup.py <old repository> <from>..<to> $MIG20_TARGET_ROOT/<project>            # report only
   python3 $S/catchup.py <old repository> <from>..<to> $MIG20_TARGET_ROOT/<project> --apply
   ```
   Each changed file is merged three ways (old before, old after, Odoo 20 file), with the line endings
   of the 20 file. The project must have no uncommitted changes, so the merge is one clear diff.
3. **Work through the files it could not finish:**
   - `conflict`: keep the 20 form and add the new behaviour to it. Manifests always conflict on the
     version.
   - `no-target`: the change belongs in another file now. New lines of `ir.model.access.csv` go to
     `ir.access.csv`; a change in a publicWidget goes to the Interaction that replaced it.
   - `exists`: both sides created the file (often `tests/__init__.py`): combine them.
   - `deleted`: find out why, then delete it in 20 too or keep it.
   - `new-module`: the normal workflow of `SKILL.md`, from step 0.
4. **A clean merge is still old code.** The merged and added lines use the old API. Run `scan.py` on
   every module that was touched, and read the diff against the references. Added files are copied
   without any change.
5. **Compare whole modules at the end, not only the files of the last commits.** Earlier catch-ups miss
   things: list the files and fields that exist only in the old tree and explain each one.
6. **Bring the new tests along** and run them; they describe the new behaviour. Then repeat the install,
   update and browser checks of steps 5 and 6 for the touched modules and for those that depend on them.
7. **Check new `depends` and new Python libraries**: they must exist on 20 and be installed on the server.
8. Commit the port on its own, with the old commit range in the message. It is the next `<from>`.

The scanner, an install and the tests do not see a behaviour the old version changed on purpose. Try
each changed flow once in the browser.

## 2. Update an existing Odoo 20 database with the new code

A fresh install proves nothing about a database that already has the module. Test `-u` on a copy of the
real database (or on one built with the previous 20 code).

- **Records with `noupdate` keep their old values.** A `<record>` for an XML ID stored as `noupdate` is
  skipped on update, whatever the new file says. Typical: groups keep an empty `privilege_id`, crons and
  mail templates keep old code. Set the field in a migration script, or with a `<function name="write">`
  in the data file.
- **A field taken out of a base view stops `-u` when another view of the same module still used it in the
  old version** ("cannot be located in parent view"): the base view is checked against the stored, old
  inheriting view, which the update would only rewrite later. A fresh install passes. Remove the old view
  in a `pre-` script (`env.ref('<module>.<view>').unlink()`); the update creates it again from the file.
  Switching it off is not enough: it stays off.
- **Saved filters and user data keep old names** (`ir.filters` domains, `ir.exports` lines, server
  actions, automation rules). Nothing checks them on update; the user gets the error. Search them for the
  renamed fields and correct them in a script.
- **Migration folders need a 20 version.** `migrations/17.0.1.4.0/` copied from the old code never runs on
  a database that is already on 20. Put the script in `20.0.x.y.z`, above the version that is installed
  and not above the manifest version, and raise the manifest version.
- **New code without an update:** a module that now depends on a module the database does not have is
  skipped, with everything that depends on it ("Some modules are not loaded"). Deploy and `-u` belong
  together.
- **Test addons must not stay behind.** A module that is installed but no longer on the addons path gives
  the same error at every start. Uninstall it before its folder goes away.
- **Run `-u` twice.** The second run shows scripts and data that are not repeatable.

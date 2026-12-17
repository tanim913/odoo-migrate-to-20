#!/usr/bin/env python3
"""Bring later commits of the OLD version into modules that are already migrated to Odoo 20.

Usage:
    catchup.py <old_repo> <from>..<to> <odoo20_project> [--apply] [--only MODULE[,MODULE2]] [--prefix DIR]

<old_repo>        git repository of the old version, with the module folders at its root
                  (or below --prefix). Only read, never changed.
<from>            the old commit the Odoo 20 code already contains (last migration or catch-up).
<odoo20_project>  folder with the migrated module folders.

Every changed file is merged three ways: base = old@from, theirs = old@to, ours = the Odoo 20 file.
Without --apply nothing is written: the report shows what would happen.

    merged      both sides kept, no conflict. Clean means no overlapping lines, NOT correct on 20
    conflict    written with <<<<<<< markers (--apply): resolve by hand; a binary file is left as it is
    added       new in the old version: copied as is, still old code
    exists      new in the old version, but the Odoo 20 project already has that path: compare by hand
    deleted     deleted in the old version: not deleted here, decide by hand
    no-target   changed, but the file is not in the Odoo 20 project (renamed, rewritten as an
                Interaction, ir.model.access.csv, or never migrated): port the change by hand
    new-module  the whole module is new: migrate it with the normal workflow (nothing is copied)

Exit: 0 everything merged, 1 files left for manual work, 2 wrong arguments.
"""
import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

MANUAL = ("conflict", "exists", "deleted", "no-target", "new-module")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout


def merge(ours, base, theirs):
    """(merged bytes, has conflicts); the line endings of the Odoo 20 file are kept."""
    if b"\0" in ours + base + theirs:  # binary: take the new file only when 20 still has the old one
        return (theirs, False) if ours == base else (ours, True)
    crlf = b"\r\n" in ours
    with tempfile.TemporaryDirectory() as d:
        for name, data in (("ours", ours), ("base", base), ("theirs", theirs)):
            Path(d, name).write_bytes(data.replace(b"\r\n", b"\n"))
        r = subprocess.run(["git", "merge-file", "-p", "--diff3", "-L", "odoo20", "-L", "old-before", "-L", "old-after",
                            "ours", "base", "theirs"], cwd=d, capture_output=True)
    if r.returncode < 0 or r.returncode > 127:
        raise RuntimeError(r.stderr.decode())
    return (r.stdout.replace(b"\n", b"\r\n") if crlf else r.stdout), r.returncode > 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("old_repo")
    ap.add_argument("range")
    ap.add_argument("project")
    ap.add_argument("--apply", action="store_true", help="write the result (default: report only)")
    ap.add_argument("--only", default="", help="comma-separated module names")
    ap.add_argument("--prefix", default="", help="folder of the modules inside the old repository")
    args = ap.parse_args()
    start, sep, end = args.range.partition("..")
    project, only = Path(args.project), set(filter(None, args.only.split(",")))
    prefix = args.prefix.strip("/") + "/" if args.prefix.strip("/") else ""
    if not (sep and start and end and project.is_dir()):
        ap.error("give <from>..<to> and an existing Odoo 20 project folder")
    try:
        out = git(args.old_repo, "diff", "--no-renames", "--name-status", "-z", start, end, "--", prefix or ".")
        before, after = (
            {p[len(prefix):].split("/")[0] for p in git(args.old_repo, "ls-tree", "-r", "-z", "--name-only", rev, "--", prefix or ".").decode().split("\0")
             if p[len(prefix):].count("/") == 1 and p.endswith("/__manifest__.py")} for rev in (start, end))
    except subprocess.CalledProcessError as e:
        ap.error(e.stderr.decode().strip())
    if args.apply and subprocess.run(["git", "-C", str(project), "diff", "--quiet", "HEAD"], capture_output=True).returncode == 1:
        ap.error(f"{project} has uncommitted changes: commit them first, so the merge can be reviewed and undone")

    results, new_modules = {}, set()
    parts = out.decode().split("\0")[:-1]
    for status, name in zip(parts[::2], parts[1::2]):
        rel = name[len(prefix):]
        module = rel.split("/")[0]
        if module not in before | after or only and module not in only:
            continue  # not in a module folder, or not asked for
        target = project / rel
        if not (project / module).is_dir() and module not in before:
            new_modules.add(module)
            continue
        content = None
        if status == "D":
            if not target.exists():
                continue
            result = "deleted"
        elif status == "A":
            theirs = git(args.old_repo, "show", f"{end}:{name}")
            if target.exists():
                if target.read_bytes() == theirs:
                    continue
                result = "exists"
            elif (project / module).is_dir():
                result, content = "added", theirs
            else:
                result = "no-target"
        elif not target.exists():
            result = "no-target"
        else:
            content, conflicts = merge(target.read_bytes(), git(args.old_repo, "show", f"{start}:{name}"),
                                       git(args.old_repo, "show", f"{end}:{name}"))
            result = "conflict" if conflicts else "merged"
        results[rel] = result
        if args.apply and content is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
    results.update((m + "/", "new-module") for m in new_modules)

    for result in ("merged", "added", *MANUAL):
        for rel in sorted(r for r, v in results.items() if v == result):
            print(f"{result:<11}{rel}")
    counts = {r: list(results.values()).count(r) for r in ("merged", "added", *MANUAL)}
    print("SUMMARY", ", ".join(f"{r}={n}" for r, n in counts.items() if n) or "nothing changed",
          "(written)" if args.apply else "(report only: add --apply to write)")
    return 1 if any(counts[r] for r in MANUAL) else 0


if __name__ == "__main__":
    sys.exit(main())

---
title: Project backup and restore
tags: [backup, restore, cli, zip, safety]
sourceRefs:
  - src/drama_studio/backup.py
  - src/drama_studio/cli.py
  - tests/test_backup.py
lastReviewed: 2026-12-17
---

# Project backup and restore

`drama-llama backup <project_id> -o archive.zip` writes a portable ZIP with
`manifest.json` (`format: "drama-llama-project"`, format version, app version,
project metadata, file list) and the whole project directory under `project/`.
The output is written to a temp file and atomically renamed; an output path
inside the project directory is rejected.

`drama-llama restore archive.zip [--replace]` validates every archive member
before extraction: absolute paths, `..` components, backslashes, drive-style
prefixes, unexpected top-level entries and symlink entries are rejected. It
extracts into a temporary directory under the project root, validates
`project.json` against the `Project` model and checks the id matches the
manifest, then swaps the directory in under the project lock. Without
`--replace`, an existing project is refused; with it, the old directory is moved
aside and restored if activation fails. Restoring clears any `.deleted/<id>`
tombstone so the restored project is visible again.

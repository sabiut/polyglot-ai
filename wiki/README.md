# Polyglot AI wiki pages

This folder contains the Markdown source for the GitHub wiki of the
Polyglot AI project. The pages follow the GitHub wiki page-name
convention (one `.md` per page, wiki-style cross-links without the `.md`
extension).

## Publishing

Edit the Markdown here. A push to `main` that changes `wiki/` triggers
`wiki-sync.yml` for the GitHub Wiki and `docs.yml` for GitHub Pages.
The Pages build converts wiki links using `scripts/gen_docs.py`.
Add new pages to `mkdocs.yml` and link them from `Home.md`.

To check the site locally, install MkDocs Material, then run these
commands from the project root.

```bash
python scripts/gen_docs.py
mkdocs build --strict
```

## Pages

- `Home.md` — landing page and table of contents
- `Getting-Started.md`
- `Chat.md`
- `Editor-Terminal-Files.md`
- `Git-and-PR.md`
- `Tests-and-Review.md`
- `AWS.md`
- `CI-Docker-Kubernetes.md`
- `Database.md`
- `Arduino.md`
- `MCP-Servers.md`
- `Tasks-and-Today.md`
- `Settings-and-Shortcuts.md`
- `Troubleshooting-FAQ.md`

Cross-links use the wiki format `[Label](Page-Name)` (no `.md`).

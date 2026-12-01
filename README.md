# GitHub Archiver

Watches GitHub repositories and keeps ZIP snapshots, so you still have the code
(and release files) if a repository is changed, taken down or deleted.

## Start

1. Edit `docker-compose.yml`: set the NFS server/path (or a local folder) and optionally `GITHUB_TOKEN`.
2. `docker compose up -d --build`
3. Open `http://<host>:8080`

## What it does

- **Watch mode per repo**: whole repo (a ZIP of every new commit on the branch), releases only, or both.
- **Releases** are saved as `source.zip` plus every attached asset.
- **Keep time** per repo in days (0 = forever). Expired archives are removed automatically.
- **Save** button on any archive: saved archives are never auto-removed.
- **Never auto-removed, regardless of keep time**: the newest commit snapshot and newest release
  of each repo, and everything from a repo that has disappeared upstream (status `gone`).
- **Log** of every archive, removal and error on the start page.

Releases that already existed when you add a repo are skipped, except the newest one.

## Layout on disk

```
/data/<owner>/<repo>/commits/20261201-143000_ab12cd3.zip
/data/<owner>/<repo>/releases/<tag>/source.zip
/data/<owner>/<repo>/releases/<tag>/<asset files>
```

## With or without the GitHub API

| | No `GITHUB_TOKEN` (default) | With `GITHUB_TOKEN` |
|---|---|---|
| How it checks | git ref list, `releases.atom` feed and normal download URLs on github.com | GitHub REST API |
| Rate limit | no API limit | 5000 requests/hour |
| Private repos | no | yes |
| Commit message in the list | no (branch name only) | yes |
| Releases seen per check | 10 newest | 30 newest |

Without the API, release assets are found by reading the asset list of the release page.
If GitHub changes that page, source ZIPs keep working but assets may be missed until the app is updated.
A public repo that is made private also shows as `gone` in this mode.

## Settings (environment)

| Variable       | Default                  | Purpose                                       |
|----------------|--------------------------|-----------------------------------------------|
| `GITHUB_TOKEN` | empty                    | Switches to the API; needed for private repos |
| `DATA_DIR`     | `/data`                  | Archive folder (NFS is fine)                  |
| `CONFIG_DIR`   | `/config`                | SQLite database - keep on local disk, not NFS |
| `PORT`         | `8080`                   | Web UI port                                   |
| `TZ`           | UTC                      | Time zone for timestamps                      |

## Docker Hub image

`.github/workflows/docker.yml` builds the image (amd64 + arm64) and pushes it to
`<DOCKERHUB_USERNAME>/github-archiver` on every push to `main` (`:latest`) and on every `v*` tag (`:1.2.3`).
Add the repository secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` first.

## Notes

- The web UI has **no login**. Keep it on your LAN/VPN or put it behind a reverse proxy with authentication.
- NFS permissions: the container runs as root. If your export uses `root_squash`, add
  `user: "1000:1000"` (a UID that may write to the share) to the service in `docker-compose.yml`.
- Back up the `config` volume: without the database the ZIP files remain, but the save flags and log are lost.

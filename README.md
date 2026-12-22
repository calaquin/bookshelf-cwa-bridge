# Bookshelf CWA Bridge

A lightweight, self-hosted bridge from [Bookshelf](https://github.com/pennydreadful/bookshelf) (or another ebook directory) to [Calibre-Web Automated (CWA)](https://github.com/crocodilestick/Calibre-Web-Automated). It copies ebooks into CWA's ingestion folder without moving or deleting the source files. CWA handles conversion, cataloging and reading.

**Status:** v0.1.0, experimental. The bridge has been deployed on a Raspberry Pi 5 with a MergerFS source library, and an AZW3-to-EPUB end-to-end import has been observed. No affiliation with either upstream project is implied.

## How it works

```mermaid
flowchart LR
    A[Bookshelf or ebook folder] --> B[Read-only source mount]
    B --> C[Bridge: stability and SHA-256 checks]
    C <--> D[(SQLite submission ledger)]
    C --> E[CWA ingestion directory]
    E --> F[Calibre library and conversion]
    C --> G[HTTP health endpoint]
```

- Recursively scans for supported ebook extensions; no filesystem watcher required.
- Requires unchanged file metadata across consecutive scans and a minimum modification age.
- Copies via a temporary `.uploading` file and atomically renames it in the ingestion directory. Verify that your CWA version ignores temporary files.
- Tracks exact file content with SHA-256 and a persistent SQLite ledger, including after restarts and source renames.
- Limits submissions per scan and checks the ingestion backlog.
- Optional Slack incoming webhook notifications for submissions.
- Python standard library only; no external database server or Python packages.

## Quick start (Docker Compose)

Prerequisites: Docker Engine with Compose v2, a working CWA installation, separate source and ingestion directories, and read/write permissions for the configured container UID/GID. Only submit ebooks you are authorized to copy.

```sh
git clone https://github.com/calaquin/bookshelf-cwa-bridge.git
cd bookshelf-cwa-bridge
cp .env.example .env
mkdir -p state
```

Edit `.env`: set `BOOKS_DIR` to your existing collection and `INGEST_DIR` to the **host path** mounted as `/cwa-book-ingest` by CWA. Set `PUID` and `PGID` to the appropriate numeric account IDs. Ensure that account can read the source, write to the ingest directory and write to the state directory. Example for UID/GID 1000:

```sh
sudo chown 1000:1000 state
docker compose up -d --build
docker compose logs -f bookshelf-cwa-bridge
```

Dry-run mode is enabled by default. After two scans, verify the expected eligible files and zero errors. Press Ctrl+C to exit the logs. Change `DRY_RUN=false` in `.env` and run `docker compose up -d` to enable submission. Enable conversion to EPUB in CWA if desired. Verify the first ebook appears in the CWA library and the original remains in the source directory.

**Do not mount the source library directly as CWA's ingestion directory:** CWA can remove files from its ingestion directory. The bridge uses distinct directories and a read-only source mount. Do not put ingest or state directories inside the source tree. Run only one bridge instance per ledger and ingestion directory.

### Portainer

For a standalone Docker environment, you can use the supplied Compose file with a local checkout and a local build. Alternatively, copy `bridge.py` to your host and use the following bind-mounted stack in Portainer's Web editor. Replace the four host paths and UID/GID for your environment. Create the state directory and set its permissions first. Ensure the script exists as a regular file before deploying.

```yaml
services:
  bookshelf-cwa-bridge:
    image: python:3.13-slim
    container_name: bookshelf-cwa-bridge
    user: "1000:1000"
    command: ["python", "-u", "/app/bridge.py"]
    environment:
      DRY_RUN: "true"
      SCAN_INTERVAL: "60"
      MIN_AGE_SECONDS: "30"
      MAX_PER_SCAN: "1"
      MAX_PENDING: "3"
      PYTHONDONTWRITEBYTECODE: "1"
    volumes:
      - /path/to/bridge.py:/app/bridge.py:ro
      - /path/to/state:/state
      - /path/to/books:/books:ro
      - /path/to/cwa/ingest:/ingest
    restart: unless-stopped
    read_only: true
    tmpfs:
      - /tmp:size=16m,mode=1777
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    mem_limit: 96m
    memswap_limit: 192m
    pids_limit: 32
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8795/health', timeout=3).close()"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 90s
```

Deploy, check logs, and change `DRY_RUN` to `false` only after verifying the dry run. For an existing working bridge, keep its original state mount when upgrading; do not start a second instance over the same source and ingest paths.

## Configuration

The supplied Compose file passes the main settings from `.env`. Other application variables can be added to the container's `environment` section as needed.

| Variable | Default | Purpose |
| --- | --- | --- |
| `DRY_RUN` | `true` | Preview eligible files without submission |
| `SCAN_INTERVAL` | `60` | Seconds between scans |
| `MIN_AGE_SECONDS` | `30` | Minimum age of source file |
| `MAX_PER_SCAN` | `1` | Max submissions per scan |
| `MAX_PENDING` | `3` | Target maximum ingestion backlog |
| `SOURCE_DIR` | `/books` | Container source path |
| `INGEST_DIR` | `/ingest` | Container ingestion path |
| `STATE_DIR` | `/state` | Container SQLite ledger directory (distinct from Compose host path setting) |
| `HEALTH_PORT` | `8795` | Internal HTTP port |
| `FORMATS` | `epub,mobi,azw3,azw,pdf,fb2,docx,rtf,odt,lit,html,txt` | Comma-separated extensions |
| `SLACK_WEBHOOK_FILE` | unset | Path inside container to Slack webhook secret file |

The extension list describes what the bridge will submit, not a guarantee that CWA can convert every file. DRM, corrupt files and unsupported formats may fail.

## Monitoring

```sh
docker exec bookshelf-cwa-bridge python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8795/health').read().decode())"
```

`GET /health` returns JSON with mode, last scan timestamp, total submissions, eligible files, estimated pending files and scan errors. It returns HTTP 503 before the first successful scan, after a scan error, or if scans become stale. It does **not** prove CWA is working. The default configuration publishes no host ports. To monitor with Uptime Kuma, attach both containers to a shared Docker network and use `http://bookshelf-cwa-bridge:8795/health`.

### Optional Slack notifications

Store a Slack incoming webhook URL in a local file outside this repository, readable by the configured container user. Add the following environment setting and mount to your service, respectively:

```yaml
# under environment:
SLACK_WEBHOOK_FILE: /run/secrets/slack_webhook
# under volumes:
# - /absolute/path/to/webhook.txt:/run/secrets/slack_webhook:ro
```

Do not commit the secret or your `.env`. Messages contain filenames and indicate submission, not successful conversion. Slack integration is implemented but has not been verified against a live webhook in this release.

## State, backups and limitations

Back up the state directory with the bridge stopped, or use SQLite's backup API. Retain it across restarts and upgrades. Removing the ledger allows previous files to be submitted again.

- The ledger records delivery to the ingestion directory, not confirmation of successful conversion or library import. A failed CWA import may require manual intervention.
- A crash after the atomic rename and before SQLite commit can cause repeat delivery. CWA's duplicate settings are a separate safeguard. This is not exactly-once delivery.
- Content hashing prevents repeated submission of identical bytes, not separate editions or different file formats of the same title.
- Deletions in the source are not synchronized to Calibre. The bridge is intentionally one-way.
- File stability is a heuristic; it does not guarantee an upstream writer has finished. Use an organized completed-books directory rather than an active download folder.
- Backlog and health values are scan-time observations, not real-time CWA status. Very large libraries or slow storage can extend scan times.
- The source mount should be verified after host reboot, especially with pooled or network storage.
- No authentication is implemented on the health endpoint. Keep it on trusted internal networks.
- CWA's own library and database must be backed up separately.

## Development

Python 3.13 is the container target. Run the standard-library unit tests from the repository root:

```sh
python3 -m unittest discover -s tests -v
```

Tests cover dry-run behavior, file stability, content preservation, duplicate detection after restart/rename, modified content, backlog limits, and unsupported files/symlinks. GitHub Actions runs the tests for pushes and pull requests.

## Roadmap

- Confirm CWA import outcomes and expose failed imports.
- Add controlled retry/reconciliation and improved crash recovery.
- Add optional status dashboard and richer metrics.
- Publish versioned multi-architecture container images after CI validation.

## License

MIT; see [LICENSE](LICENSE).

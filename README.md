# LearnIT

LearnIT is a small, self-hosted library for personal video courses. Select a whole folder in the browser, preserve its structure and display names, watch with the native HTML5 player, and resume from the last saved point.

It intentionally has no accounts, cloud storage, or external services. Run it only on a trusted home network or behind access controls you manage separately.

## Architecture

One FastAPI/Uvicorn container serves the HTML, CSS, JavaScript, JSON endpoints, and videos. SQLite stores course, lesson, playback, and compression-queue metadata in `/data/app.db`; uploaded files live under `/data/courses/<portable_course_name>/`. New filesystem names are normalized to lowercase ASCII `snake_case`, while the original names remain visible in the interface. Uploads are streamed one file at a time into `/data/.uploads` and only become visible after the complete manifest has arrived. A single background FFmpeg worker optimizes videos sequentially. Video responses are streamed in bounded chunks and support single HTTP byte ranges.

```text
Browser ── HTML / JSON / byte ranges ── FastAPI
                                         ├── /data/app.db
                                         ├── /data/courses/
                                         ├── background H.264 worker
                                         └── /data/.compatible/ (on-demand iOS cache)
```

The source is organized as follows:

```text
app/
├── main.py          # pages and HTTP APIs
├── database.py      # SQLite schema and connections
├── compression.py   # persistent FFmpeg queue and crash recovery
├── storage.py       # safe paths, ordering, and streaming
├── templates/       # server-rendered pages
└── static/          # vanilla JavaScript and CSS
tests/               # API and persistence integration tests
Dockerfile
docker-compose.yml
docker-compose.build.yml
requirements.txt
```

## Deploy the prebuilt image with Docker Compose

The default stack pulls `ghcr.io/crstate/learnit:latest`; the server does not need the source code or a Docker build environment. Copy `docker-compose.yml` to the server, create the persistent directory, and start it:

```bash
sudo mkdir -p /home/cris/learnit_data
sudo chown 1000:1000 /home/cris/learnit_data
docker compose pull
docker compose up -d
```

Open `http://<server-address>:8001`. The database and all required subdirectories are created automatically on first startup.

Useful commands:

```bash
docker compose ps
docker compose logs -f learnit
docker compose down
docker compose pull
docker compose up -d
```

### Configuration

All deployment settings are written directly in `docker-compose.yml`; no `.env` file or Portainer environment-variable setup is required. The included values use host port `8001`, host storage `/home/cris/learnit_data`, container user `1000:1000`, and image `ghcr.io/crstate/learnit:latest`.

To customize the deployment, edit those values directly in the Compose file before deployment. If the server uses a different UID/GID, update `user: "1000:1000"` and grant that identity ownership of the host directory used as the volume source.

## Portainer Stack

1. Create `/home/cris/learnit_data` on the Docker host and give UID/GID 1000 write access, or edit the volume source and `user` values directly in the Compose file.
2. In Portainer, open **Stacks**, choose **Add stack**, select **Web editor**, and paste `docker-compose.yml`. No repository checkout or build context is required.
3. Deploy the stack and wait for the `learnit` container to report healthy.

If the GHCR package is private, configure `ghcr.io` under **Registries** in Portainer and associate those credentials with the stack. Public packages require no registry credentials.

## Build and publish images

The GitHub Actions workflow in `.github/workflows/publish-container.yml` publishes a `linux/amd64` image to `ghcr.io/<repository-owner>/learnit` on pushes to `main`, version tags such as `v1.0.0`, and manual workflow runs. It publishes these tags:

- `latest` for the default branch
- the Git version tag for releases
- `sha-<commit>` for immutable deployments

After the first workflow run, set the GHCR package visibility to public in its package settings for anonymous Docker and Portainer pulls. Alternatively, leave it private and authenticate the target Docker host or Portainer registry.

The published image requires an AMD64/x86-64 Docker host. ARM devices such as Raspberry Pi are intentionally not included, which keeps the build and publish workflow much faster. The first build compiles the small FFmpeg/libx264 toolchain and therefore takes longer; GitHub Actions caches that layer, so normal application-only changes reuse it. The runtime image contains only the required FFmpeg binaries and H.264 library, not the full Debian multimedia package set.

The application version is stored in the repository's `VERSION` file and embedded in the image. Before creating a release, update that file and create the matching `v`-prefixed Git tag, for example `VERSION` `1.1.0` with tag `v1.1.0`. The publish workflow rejects mismatched tags. Portainer does not need a version environment variable; re-pulling and redeploying the image updates the displayed version automatically.

For another owner, registry, or release tag, replace the `image:` value directly in `docker-compose.yml`.

For local development builds, combine the base file with the build override:

```bash
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

## Using the app

- On the library page, select **Upload course folder** and choose one folder. Chrome, Edge, Firefox, and other current desktop browsers expose directory selection through the file picker.
- The selected root folder becomes the course. All files are preserved, but only recognized video files appear as lessons. Supported extensions are `.mp4`, `.webm`, `.m4v`, `.mkv`, `.mov`, `.avi`, `.ogv`, `.mpg`, `.mpeg`, and `.ts`.
- New course, folder, and file names are stored on disk as portable lowercase ASCII `snake_case`. Original names remain unchanged in the interface. Files whose normalized names collide receive `_2`, `_3`, and so on.
- Nested folder paths are shown as flattened sections such as `Module / Topic`. Empty folders cannot be preserved because browsers do not include them in folder selections.
- Upload progress covers the complete folder. Keep the page open until finalization finishes. Interrupted sessions older than 24 hours are removed automatically on a later startup.
- After an upload, the course is immediately usable while one background worker optimizes its lessons sequentially. Existing courses are automatically added to the queue the first time version 1.1.0 starts. A compact status on the library and course pages refreshes every five seconds.
- Optimization produces MP4 with H.264 CRF 24 at up to 1920×1080, AAC 128 kbps for every audio track, compatible text subtitles, `faststart`, and at most two encoder threads. Smaller videos are never enlarged.
- LearnIT keeps serving the original during conversion. It replaces and deletes that original only after the candidate has been verified and is at least 5% smaller. Otherwise the original is retained as already sufficiently compact. Playback position, completion, lesson IDs, titles, and sections are not changed.
- A failed conversion is retried automatically up to three times. The original always remains playable, and the course page reports videos that could not be optimized. Bitmap or unsupported embedded subtitle tracks are omitted; external subtitle and supporting files are never modified.
- Playback position is saved about every five seconds and on pause, seek, navigation, and completion. Reaching 90% marks a lesson complete. Lessons can also be marked complete or incomplete manually from the course and player pages; a manual choice takes precedence over automatic completion. Completed lessons reopen from the beginning.
- Each started course has a compact **Continue** action in the library that opens its most recently watched incomplete lesson at the saved position.
- Deleting a course permanently removes its files and progress.

While a lesson is waiting or if its optimization fails, browser codec support still applies: recognizing a container such as MKV, MOV, or AVI does not guarantee that every browser supports the codecs inside it. On iPhone and iPad those legacy containers continue to use the on-demand MP4 remux cache under `/data/.compatible`. Successfully optimized lessons stream their H.264 MP4 directly and their old compatibility cache is removed. Deleting a course also deletes its cache and any queued work.

Compression needs temporary free space while the original is retained. LearnIT starts a job only when at least the source file size plus 256 MiB is free, and pauses without consuming a retry when space is insufficient. An already-open Linux stream continues reading its original file descriptor when the database switches new requests to the optimized copy.

## Back up and restore

Everything persistent is under the configured data directory. For a consistent simple backup, stop the stack, copy the directory, and start it again:

```bash
docker compose down
sudo cp -a /home/cris/learnit_data /path/to/backup/learnit-data
docker compose up -d
```

To restore, stop the stack, replace the configured data directory with the backup, restore its UID/GID ownership, and start the stack. Keep `app.db` and `courses/` from the same backup together.

## Local development and tests

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
DATA_DIR="$PWD/data" uvicorn app.main:app --reload
```

Run the integration suite with:

```bash
pytest -q
```

`scripts/smoke_test.py` can exercise an already running container using its `create`, `verify`, and `delete` modes. This is primarily useful for deployment checks and uses only Python's standard library.

## Troubleshooting

- **Permission denied for `/data`:** ensure the configured host volume exists and is writable by the UID/GID set in the Compose `user` field.
- **A video will not play:** verify its codec is supported by the browser. The extension alone does not guarantee codec compatibility.
- **Optimization is waiting:** ensure the data filesystem has at least the current source video size plus 256 MiB free. Waiting for disk space does not consume one of the three attempts.
- **A video could not be optimized:** the original is still available. Check `docker compose logs learnit` for an unsupported or damaged input codec; LearnIT stops retrying after three failures.
- **The first image build is slow:** FFmpeg and libx264 compile once. Keep the GitHub Actions/BuildKit cache enabled; subsequent source-only builds reuse that layer.
- **Upload stopped:** cancel and select the folder again. Partially uploaded courses never appear in the library.
- **Course name already exists:** delete the existing course or rename the selected root folder; duplicate course names are deliberately rejected.
- **Port is already in use:** change the port mapping in Compose, for example from `8000:8000` to `8080:8000`.
- **Image pull is denied:** make the GHCR package public or authenticate Docker/Portainer to `ghcr.io`.

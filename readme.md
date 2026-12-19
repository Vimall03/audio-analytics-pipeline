# Audio Analytics Pipeline

Upload a recording, receive a call ID and retrieve timestamped speaker turns with sentiment and coaching flags. FastAPI handles the upload while a Celery worker handles transcription and classification. The API also supports text-to-speech and spoken replay of individual transcript segments.

[API routes](app/api/endpoints) · [Worker](app/worker/tasks.py) · [Tests](tests/test_pipeline.py) · [CI](.github/workflows/ci.yml)

## Architecture

```mermaid
flowchart LR
  A[Client] -->|Audio| B[FastAPI]
  B -->|Save file| C[Shared uploads]
  B -->|Create call| D[(PostgreSQL)]
  B -->|Queue path and ID| E[(Redis)]
  E --> F[Celery worker]
  C --> F
  F -->|Audio| G[Deepgram]
  G -->|Speaker turns| H[Local RoBERTa and coaching rules]
  H -->|Commit segments and status| D
  B -->|Read results| D
  B -->|Speech and replay text| I[Google TTS]
```

## Test without accounts

Use Python 3.11 in a clean checkout. Tests run the FastAPI routes and worker against temporary SQLite files. They replace queue delivery, transcription, speech generation and the sentiment model with local doubles. Installation needs network access, but the tests need no provider credentials, model weights, database server or Redis.

```sh
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-test.txt
python -m pytest -q
```

On Linux, the [CI workflow](.github/workflows/ci.yml) installs the CPU build of PyTorch first. CI also starts the Compose stack and checks API availability and task registration on a real Celery worker.

## Start the local stack

Install Docker with Compose v2. From a fresh checkout, create the worker configuration and start the services.

```sh
cp .env.example .env
docker compose up --build -d
docker compose ps
curl --fail http://127.0.0.1:8000/
```

The health endpoint returns `{"status":"Healthy"}`. Open [interactive API docs](http://127.0.0.1:8000/docs). PostgreSQL and Redis use the internal Compose network. The credentials in Compose are for local development only.

### Submit the sample recording

This step sends audio to Deepgram and may incur charges. Set `DEEPGRAM_API_KEY` in your local `.env` and recreate the worker. The worker downloads the sentiment model on first use and caches it in a Docker volume.

```sh
docker compose up -d --force-recreate celery
curl --fail -F 'file=@sample_clip/harvard.wav;type=audio/wav' http://127.0.0.1:8000/transcribe/
```

The response contains a unique `call_id`, a Celery `task_id` and an initial status of `processing`. Check the call list for `completed` or `failed`. Use the returned UUID to fetch segments.

```sh
curl --fail http://127.0.0.1:8000/integration/calls
read -r -p 'Call UUID> ' CALL_ID
curl --fail "http://127.0.0.1:8000/integration/transcript-segments?call_id=$CALL_ID"
curl --fail http://127.0.0.1:8000/integration/coachable-moments
```

Empty result sets return 404. The offline test uses two synthetic utterances. Its first stored segment has these fields, alongside a database-generated ID.

```json
{
  "speaker_tag": "Speaker 0",
  "text": "Hello",
  "start_time": 1.2,
  "end_time": 2.5,
  "sentiment": "negative",
  "is_coachable": true
}
```

The test deliberately supplies a negative label to exercise the coaching rule. For speech generation, `POST /speak/` accepts `{"text":"Hello"}`. To synthesize a stored segment, send `POST /replay/?id=1` with its actual integer ID. Both routes send text to Google TTS and return MP3 audio.

## Reliability and limits

- The worker retries an exception up to three times at 30-second intervals. A terminal failure marks the call failed if the database is available. A duplicate delivery for a completed call skips transcription. A conditional update and the segment inserts share one transaction, so competing workers can incur duplicate inference costs but cannot both commit results.
- The initial database insert and Redis publish are separate. A broker failure can leave a processing row without a queued job. A transactional outbox would close that gap. Re-uploading the same audio creates another call.
- [Coaching rules](app/services/coach_service.py) flag objections and negative speech from Speaker 0. Speaker numbering cannot establish who the agent is. Model failures fall back to neutral. These flags need human review.
- The [worker](app/worker/tasks.py) requires the same upload path as the API. Multiple hosts would need shared storage. The service checks the supplied MIME type and has no authentication or automatic retention policy. Use synthetic or consented audio on a trusted local machine.
- Stop with `docker compose down`. Database, broker and model volumes persist, as do local files in `uploads/`.

"""Run the real API and worker against isolated storage without live providers."""
import os
from types import SimpleNamespace as Obj
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.update(DATABASE_URL="sqlite://", CELERY_BROKER_URL="memory://",
                  CELERY_RESULT_BACKEND="cache+memory://", DEEPGRAM_API_KEY="",
                  HF_HUB_OFFLINE="1")

from app.main import app
from app.db.models import Base, Call, TranscriptSegment
from app.db.session import get_db
from app.api.endpoints import transcribe
from app.services.coach_service import CoachService
from app.worker import tasks


@pytest.fixture
def context(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/calls.db")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)

    def database():
        with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    monkeypatch.setattr(tasks, "SessionLocal", sessions)
    monkeypatch.setattr(transcribe, "UPLOAD_DIR", tmp_path)
    enqueue = Mock(return_value=Obj(id="job"))
    monkeypatch.setattr(tasks.process_audio, "apply_async", enqueue)
    provider = Mock()
    monkeypatch.setattr(tasks, "STTService", lambda: provider)
    model = Mock(return_value=[{"label": "NEGATIVE"}])
    monkeypatch.setattr("app.services.coach_service.load_model", lambda: model)
    with TestClient(app) as client:
        yield Obj(client=client, db=sessions, root=tmp_path, queue=enqueue,
                  stt=provider.transcribe_audio, model=model)
    engine.dispose()


def upload(ctx):
    response = ctx.client.post("/transcribe/", files={"file": ("x.wav", b"abc", "audio/wav")})
    assert response.status_code == 200
    result = response.json()
    assert result["task_id"] == "job" and result["status"] == "processing"
    key = result["call_id"]
    path = ctx.root / (key + ".wav")
    assert path.read_bytes() == b"abc"
    ctx.queue.assert_called_once_with(args=[str(path), key])
    with ctx.db() as db:
        assert db.get(Call, UUID(key)).status == "processing"
    return str(path), key


def test_upload_and_transactional_redelivery(context):
    path, key = upload(context)
    context.stt.return_value = Obj(results=Obj(channels=[Obj(alternatives=[1])], utterances=[
        Obj(speaker=0, start=1.2, end=2.5, transcript="Hello"),
        Obj(speaker=1, start=3, end=4, transcript="Thanks"),
    ]))
    assert tasks.process_audio.run(path, key)["segments_processed"] == 2
    assert tasks.process_audio.run(path, key)["segments_processed"] == 0
    context.stt.assert_called_once_with(path)
    assert context.client.get("/integration/calls").json()["response"][0]["status"] == "completed"
    rows = context.client.get("/integration/transcript-segments", params={"call_id": key}).json()["response"]
    assert len(rows) == 2
    first, second = sorted(rows, key=lambda r: r["start_time"])
    assert (first["text"], first["end_time"], first["speaker_tag"]) == ("Hello", 2.5, "Speaker 0")
    assert first["is_coachable"] and first["sentiment"] == "negative"
    assert not second["is_coachable"]


def test_non_audio_is_not_queued(context):
    r = context.client.post("/transcribe/", files={"file": ("x.txt", b"x", "text/plain")})
    assert r.status_code == 400
    context.queue.assert_not_called()
    with context.db() as db:
        assert db.query(Call).count() == 0


@pytest.mark.parametrize("failure", ["timeout", "empty"])
def test_retry_then_terminal_failure(context, monkeypatch, failure):
    path, key = upload(context)
    if failure == "timeout":
        context.stt.side_effect = TimeoutError()
    else:
        context.stt.return_value = Obj(results=Obj(channels=[]))
    task = tasks.process_audio
    retry = Mock(side_effect=RuntimeError("retry requested"))
    monkeypatch.setattr(task, "retry", retry)
    with pytest.raises(RuntimeError, match="retry requested"):
        task.run(path, key)
    assert retry.call_args.kwargs["countdown"] == 30
    with context.db() as db:
        assert db.get(Call, UUID(key)).status == "processing"
    task.push_request(retries=task.max_retries)
    try:
        with pytest.raises(TimeoutError if failure == "timeout" else ValueError):
            task.run(path, key)
    finally:
        task.pop_request()
    with context.db() as db:
        assert db.get(Call, UUID(key)).status == "failed"
        assert db.query(TranscriptSegment).count() == 0


def test_missing_call_skips_provider(context):
    assert tasks.process_audio.run("missing", str(uuid4()))["status"] == "missing"
    context.stt.assert_not_called()


@pytest.mark.parametrize("route", ["/integration/calls", "/integration/coachable-moments",
                                   f"/integration/transcript-segments?call_id={uuid4()}",
                                   "/replay/?id=42"])
def test_missing_records_return_404(context, route):
    method = "POST" if route.startswith("/replay") else "GET"
    assert context.client.request(method, route).status_code == 404


def test_coaching_fallback(context):
    context.model.side_effect = ValueError()
    service = CoachService()
    assert service.analyze_sentiment("hello") == "neutral"
    assert service.is_coachable("Our budget is tight", "neutral", "Speaker 1")


def test_speech_response(context, monkeypatch):
    def fake_speech(self, text, name):
        assert text == "Hello"
        path = context.root / (name + ".mp3")
        path.write_bytes(b"demo")
        return str(path)

    monkeypatch.setattr("app.services.tts_service.TTSService.generate_speech", fake_speech)
    res = context.client.post("/speak/", json={"text": "Hello"})
    assert res.status_code == 200 and res.content == b"demo"

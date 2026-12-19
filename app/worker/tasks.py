from uuid import UUID

from app.core.celery_app import celery
from app.services.stt_service import STTService
from app.services.coach_service import CoachService
from app.db.session import SessionLocal
from app.db.models import Call, TranscriptSegment
from app.core.logger import logger


@celery.task(bind=True, name="process_audio_task", max_retries=3)
def process_audio(self, file_path, call_id):
    key = UUID(str(call_id))
    db = SessionLocal()
    try:
        call = db.get(Call, key)
        if call is None:
            return {"status": "missing", "segments_processed": 0}
        if call.status == "completed":
            return {"status": "already_completed", "segments_processed": 0}
        # Release the read transaction before provider calls and inference.
        db.rollback()
        response = STTService().transcribe_audio(file_path)
        results = response.results
        if not results.channels or not results.channels[0].alternatives:
            raise ValueError("No transcription alternatives")
        if not results.utterances:
            raise ValueError("No utterances returned from Deepgram")

        coach = CoachService()
        segments = []
        for utt in results.utterances:
            speaker = f"Speaker {utt.speaker}"
            sentiment = coach.analyze_sentiment(utt.transcript)
            segments.append(TranscriptSegment(
                call_id=key, speaker_tag=speaker, text=utt.transcript,
                start_time=utt.start, end_time=utt.end, sentiment=sentiment,
                is_coachable=coach.is_coachable(utt.transcript, sentiment, speaker),
            ))

        # Concurrent deliveries may both transcribe. Only one may commit segments.
        changed = db.query(Call).filter(
            Call.id == key, Call.status != "completed"
        ).update({Call.status: "completed"}, synchronize_session=False)
        if not changed:
            db.rollback()
            return {"status": "superseded", "segments_processed": 0}
        db.add_all(segments)
        db.commit()
        return {"status": "success", "segments_processed": len(segments)}
    except Exception as exc:
        db.rollback()
        logger.warning("Transcription failed for call %s (%s)", call_id, type(exc).__name__)
        if self.request.retries >= self.max_retries:
            db.query(Call).filter(Call.id == key, Call.status == "processing").update(
                {Call.status: "failed"}, synchronize_session=False
            )
            db.commit()
            raise
        raise self.retry(exc=exc, countdown=30)
    finally:
        db.close()

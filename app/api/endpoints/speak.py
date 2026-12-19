from fastapi import APIRouter
from fastapi.responses import FileResponse
from app.api.schemas import SpeakRequest
from app.services.tts_service import TTSService
from datetime import datetime
from fastapi import HTTPException

router = APIRouter()

@router.post("/")
async def speak_text(request: SpeakRequest):
    try:
        if not request.text:
            raise HTTPException(status_code=400, detail="Text is required to generate speech.")
        file_name = f"speech_{datetime.now().strftime('%Y%m%d%H%M%S') }"
        file_path = TTSService().generate_speech(request.text, file_name)
        return FileResponse(file_path, media_type="audio/mpeg", filename=file_name + ".mp3")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="Request failed.") from e

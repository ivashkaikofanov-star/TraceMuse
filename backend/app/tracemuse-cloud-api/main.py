from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from supabase import create_client, Client
import os, uuid, mimetypes

app = FastAPI()

# Разрешаем CORS, чтобы твой фронтенд мог отправлять файлы
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Render передаст эти переменные из своих настроек
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)


@app.post("/api/upload")
async def upload_presentation(file: UploadFile = File(...)):
    # Разрешаем популярные форматы
    allowed_extensions = (".pdf", ".pptx", ".docx", ".png", ".jpg", ".jpeg", ".webp")
    if not file.filename.lower().endswith(allowed_extensions):
        raise HTTPException(status_code=400, detail="Неподдерживаемый формат файла")

    file_content = await file.read()
    file_path = f"{uuid.uuid4()}_{file.filename}"
    mime_type = mimetypes.guess_type(file.filename)[0] or "application/octet-stream"

    try:
        # 1. Загружаем в Supabase Storage
        supabase.storage.from_("presentations").upload(
            path=file_path, file=file_content, file_options={"content-type": mime_type}
        )

        # 2. Получаем ссылку
        file_url = supabase.storage.from_("presentations").get_public_url(file_path)

        # 3. Ставим в очередь (создаем запись в БД)
        response = (
            supabase.table("tracemuse_tasks")
            .insert(
                {"file_name": file.filename, "file_url": file_url, "status": "pending"}
            )
            .execute()
        )

        return {
            "status": "success",
            "task_id": response.data[0]["id"],
            "message": "Файл в очереди",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

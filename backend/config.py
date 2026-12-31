import os

class Config:
    MONGO_URI = os.getenv("MONGO_URI", "")
    JWT_SECRET = os.getenv("JWT_SECRET", "")
    GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
    GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
    FRONTEND_ORIGIN = os.getenv("FRONTEND_ORIGIN", "http://localhost:5173")
    MAX_CONTENT_LENGTH = 8 * 1024 * 1024

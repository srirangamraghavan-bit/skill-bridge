import os, threading, time
from datetime import datetime, timezone
from dotenv import load_dotenv
from flask import Flask, jsonify
from flask_cors import CORS
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from .routes.api import api
from .services.job_sources import sync_public_boards

def create_app():
    load_dotenv()
    app = Flask(__name__)
    app.config.from_object("config.Config")
    CORS(app, origins=[origin.strip() for origin in app.config["FRONTEND_ORIGIN"].split(",") if origin.strip()], supports_credentials=True)
    app.register_blueprint(api, url_prefix="/api")
    app.mongo = None
    uri = app.config["MONGO_URI"]
    if uri:
        try:
            client = MongoClient(uri, serverSelectionTimeoutMS=4000)
            client.admin.command("ping")
            app.mongo = client[os.getenv("MONGO_DB", "skillbridge")]
            app.mongo.users.create_index("email", unique=True)
            app.mongo.applications.create_index([("student_id", 1), ("internship_id", 1)], unique=True)
            app.mongo.internships.create_index([("source_provider", 1), ("source_id", 1)], unique=True, partialFilterExpression={"source_id": {"$type": "string"}})
            app.mongo.saved_internships.create_index([("student_id", 1), ("internship_id", 1)], unique=True)
        except PyMongoError as exc:
            app.logger.error("MongoDB connection failed: %s", exc)
    @app.get("/api/health")
    def health():
        return jsonify({"status":"ok", "database":"connected" if app.mongo is not None else "not_configured_or_unavailable", "time":datetime.now(timezone.utc).isoformat()})
    boards = [v.strip() for v in os.getenv("GREENHOUSE_BOARDS", "").split(",") if v.strip()]
    sites = [v.strip() for v in os.getenv("LEVER_SITES", "").split(",") if v.strip()]
    if app.mongo is not None and (boards or sites):
        def refresh_loop():
            while True:
                try: app.logger.info("Public internship source sync: %s", sync_public_boards(app.mongo, boards, sites, app.logger))
                except Exception: app.logger.exception("Scheduled internship sync failed")
                time.sleep(max(1, int(os.getenv("INTERNSHIP_SYNC_INTERVAL_HOURS", "6"))) * 3600)
        threading.Thread(target=refresh_loop, name="skillbridge-internship-sync", daemon=True).start()
    return app








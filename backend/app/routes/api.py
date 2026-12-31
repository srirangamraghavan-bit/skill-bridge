import os, re, json
from datetime import datetime, timezone, timedelta
from functools import wraps
from bson import ObjectId
from flask import Blueprint, current_app, request, jsonify, g
import bcrypt, jwt, fitz, requests
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from urllib.parse import urlparse

api = Blueprint("api", __name__)

def db():
    if current_app.mongo is None:
        return None
    return current_app.mongo

def fail(message, code=400): return jsonify({"error": message}), code

def opportunity_category(item):
    company = str(item.get("company", "")).casefold()
    if re.search(r"\b(?:iit|indian institute of technology)\b", company):
        return "iit"
    if re.search(r"\b(?:nit|national institute of technology)\b", company):
        return "nit"
    if "centre for strategic infocomm technologies" in company:
        return "other"
    return "private"

def serialize(doc):
    if isinstance(doc, list): return [serialize(x) for x in doc]
    if isinstance(doc, dict): return {("id" if k == "_id" else k): serialize(v) for k,v in doc.items()}
    if isinstance(doc, ObjectId): return str(doc)
    if isinstance(doc, datetime): return doc.isoformat()
    return doc

def token_for(user):
    if not current_app.config["JWT_SECRET"]: raise RuntimeError("JWT_SECRET is not configured.")
    return jwt.encode({"sub":str(user["_id"]),"role":user["role"],"exp":datetime.now(timezone.utc)+timedelta(days=2)},current_app.config["JWT_SECRET"],algorithm="HS256")
def auth(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        try:
            raw=request.headers.get("Authorization","").removeprefix("Bearer ")
            if not raw: return fail("Please sign in.",401)
            claims=jwt.decode(raw,current_app.config["JWT_SECRET"],algorithms=["HS256"])
            g.user_id=ObjectId(claims["sub"]); g.role=claims["role"]
        except Exception: return fail("Session is invalid or expired.",401)
        return f(*args, **kwargs)
    return wrapped

def admin(f):
    @wraps(f)
    @auth
    def wrapped(*args, **kwargs):
        if g.role != "admin": return fail("Administrator access required.",403)
        return f(*args, **kwargs)
    return wrapped

def user(): return db().users.find_one({"_id":g.user_id})

def groq_chat(messages, max_tokens=1800, json_mode=False):
    key=current_app.config["GROQ_API_KEY"]
    if not key: raise RuntimeError("AI is not configured. Set GROQ_API_KEY in backend/.env.")
    payload={"model":current_app.config["GROQ_MODEL"],"messages":messages,"temperature":0.2,"max_tokens":max_tokens}
    if current_app.config["GROQ_MODEL"].startswith("openai/gpt-oss-"): payload["reasoning_effort"]="low"
    if json_mode: payload["response_format"]={"type":"json_object"}
    try:
        r=requests.post("https://api.groq.com/openai/v1/chat/completions",headers={"Authorization":f"Bearer {key}","Content-Type":"application/json"},json=payload,timeout=45)
    except requests.Timeout as exc: raise RuntimeError("Groq took too long to respond. Please retry.") from exc
    except requests.RequestException as exc: raise RuntimeError("Could not reach Groq. Check the backend network connection.") from exc
    if r.status_code==401: raise RuntimeError("Groq rejected the API key. Check GROQ_API_KEY in backend/.env.")
    if r.status_code==429: raise RuntimeError("Groq rate limit reached. Please retry shortly.")
    if r.status_code==404: raise RuntimeError(f"Groq model {current_app.config['GROQ_MODEL']} is unavailable. Set GROQ_MODEL to an active model in backend/.env.")
    if r.status_code>=400:
        current_app.logger.warning("Groq returned HTTP %s: %s",r.status_code,r.text[:1200])
        raise RuntimeError(f"Groq returned HTTP {r.status_code}. Please retry.")
    try: content=r.json()["choices"][0]["message"]["content"]
    except (ValueError,KeyError,IndexError,TypeError) as exc: raise RuntimeError("Groq returned an unexpected response. Please retry.") from exc
    if not isinstance(content,str) or not content.strip(): raise RuntimeError("Groq returned an empty response. Please retry.")
    return content.strip()

def ai_json(raw):
    value=raw.strip()
    fence=chr(96)*3
    if value.startswith(fence):
        value=value[len(fence):].strip()
        if value.lower().startswith("json"): value=value[4:].strip()
        if value.endswith(fence): value=value[:-len(fence)].strip()
    try: parsed=json.loads(value)
    except (ValueError,TypeError) as exc: raise RuntimeError("Groq returned unreadable JSON. Please retry.") from exc
    if not isinstance(parsed,dict): raise RuntimeError("Groq returned an unexpected data format. Please retry.")
    return parsed

def text_list(value,limit=20):
    values=re.split(r"[,;\n]",value) if isinstance(value,str) else value if isinstance(value,list) else []
    return [item.strip()[:180] for item in values if isinstance(item,str) and item.strip()][:limit]

@api.post("/auth/register")
def register():
    if not current_app.config["JWT_SECRET"]: return fail("Authentication is not configured. Set JWT_SECRET on the backend.",503)
    if db() is None: return fail("Database is not configured. Set MONGO_URI on the backend.",503)
    x=request.get_json(silent=True) or {}; email=x.get("email","").lower().strip(); password=x.get("password","")
    if not email or len(password)<8 or not x.get("name"): return fail("Name, email, and a password of at least 8 characters are required.")
    role="admin" if x.get("role")=="admin" and os.getenv("ALLOW_ADMIN_REGISTRATION")=="true" else "student"
    doc={"name":x["name"].strip(),"email":email,"password":bcrypt.hashpw(password.encode(),bcrypt.gensalt()),"role":role,"created_at":datetime.now(timezone.utc)}
    try: result=db().users.insert_one(doc)
    except Exception: return fail("An account with that email already exists.",409)
    uid=result.inserted_id; db().student_profiles.insert_one({"user_id":uid,"skills":[],"interests":[],"education":"","preferred_roles":[],"updated_at":datetime.now(timezone.utc)})
    doc["_id"]=uid; doc.pop("password"); return jsonify({"token":token_for(doc),"user":serialize(doc)}),201

@api.post("/auth/login")
def login():
    if not current_app.config["JWT_SECRET"]: return fail("Authentication is not configured. Set JWT_SECRET on the backend.",503)
    if db() is None: return fail("Database is not configured. Set MONGO_URI on the backend.",503)
    x=request.get_json(silent=True) or {}; u=db().users.find_one({"email":x.get("email","").lower().strip()})
    if not u or not bcrypt.checkpw(x.get("password","").encode(),u["password"]): return fail("Email or password is incorrect.",401)
    safe={k:v for k,v in u.items() if k!="password"}; return jsonify({"token":token_for(u),"user":serialize(safe)})

@api.get("/students/profile")
@auth
def get_profile():
    u=user()
    if u is None: return fail("Account no longer exists. Please sign in again.",401)
    p=db().student_profiles.find_one({"user_id":g.user_id}) or {}
    return jsonify({"user":serialize({k:v for k,v in u.items() if k!="password"}),"profile":serialize(p)})

@api.put("/students/profile")
@auth
def put_profile():
    x=request.get_json(silent=True) or {}; allowed={k:x[k] for k in ["skills","interests","education","preferred_roles","phone","location"] if k in x}
    db().student_profiles.update_one({"user_id":g.user_id},{"$set":{**allowed,"updated_at":datetime.now(timezone.utc)}},upsert=True)
    if x.get("name"): db().users.update_one({"_id":g.user_id},{"$set":{"name":x["name"]}})
    return get_profile()

@api.get("/internships")
@auth
def internships():
    now = datetime.now(timezone.utc)
    q = {"active": True, "verified": True, "$and": [{"$or": [{"deadline": None}, {"deadline": {"$gte": now}}]}]}
    for key, field in [("company", "company"), ("skills", "required_skills"), ("location", "location"), ("category", "category")]:
        value = request.args.get(key, "").strip()
        if value: q[field] = {"$regex": re.escape(value), "$options": "i"} if field != "required_skills" else {"$elemMatch": {"$regex": re.escape(value), "$options": "i"}}
    eligibility = request.args.get("eligibility", "").strip()
    if eligibility:
        pattern = {"$regex": re.escape(eligibility), "$options": "i"}
        q["$and"].append({"$or": [{"eligibility": pattern}, {"description": pattern}]})
    deadline_before = request.args.get("deadline_before", "").strip()
    if deadline_before:
        try: q["deadline"] = {"$lte": datetime.fromisoformat(deadline_before).replace(tzinfo=timezone.utc)}
        except ValueError: return fail("deadline_before must be an ISO date.")
    minimum = request.args.get("stipend_min", type=float)
    if minimum is not None: q["stipend.min"] = {"$gte": minimum}
    docs = list(db().internships.find(q).sort("last_verified_at", -1).limit(300))
    sector = request.args.get("sector", "all").strip().lower()
    if sector not in {"all", "iit", "nit", "private", "other"}: return fail("Unsupported opportunity category.")
    for d in docs: d["opportunity_category"] = opportunity_category(d)
    if sector != "all": docs = [d for d in docs if d["opportunity_category"] == sector]
    profile = db().student_profiles.find_one({"user_id": g.user_id}) or {}
    skills = profile.get("skills", [])
    saved = {str(d["internship_id"]) for d in db().saved_internships.find({"student_id": g.user_id}, {"internship_id": 1})}
    if skills and docs:
        texts = [" ".join(d.get("required_skills", []) + [d.get("title", "")] + [d.get("description", "")]) for d in docs]
        query_text = " ".join(skills + profile.get("preferred_roles", []) + profile.get("interests", []))
        try:
            mat = TfidfVectorizer(stop_words="english").fit_transform(texts + [query_text]); scores = cosine_similarity(mat[-1], mat[:-1]).flatten()
            for d, score in zip(docs, scores):
                d["match_score"] = round(float(score) * 100)
                d["match_reason"] = "Matches profile terms: " + ", ".join([s for s in skills if s.lower() in (d.get("description", "") + " " + " ".join(d.get("required_skills", []))).lower()][:5]) if score else "Relevant role and profile text; review the requirements to confirm fit."
        except ValueError: pass
    for d in docs: d["saved"] = str(d["_id"]) in saved
    docs.sort(key=lambda x: x.get("match_score", 0), reverse=True)
    return jsonify(serialize(docs))

@api.get("/internships/<iid>")
@auth
def internship_detail(iid):
    try: d = db().internships.find_one({"_id": ObjectId(iid), "active": True, "verified": True})
    except Exception: d = None
    return (jsonify(serialize(d)), 200) if d else fail("Verified internship not found.", 404)

@api.post("/internships")
@admin
def internship_create():
    x = request.get_json(silent=True) or {}
    required = ["title", "company", "description", "source_url", "application_url"]
    if any(not x.get(k) for k in required): return fail("Title, company, description, source URL, and application URL are required.")
    if any(urlparse(x.get(k, "")).scheme != "https" for k in ["source_url", "application_url"]): return fail("Source and application URLs must use HTTPS.")
    if x.get("deadline"):
        try: x["deadline"] = datetime.fromisoformat(x["deadline"]).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError): return fail("Deadline must be an ISO date.")
    if isinstance(x.get("stipend"), (int, float)): x["stipend"] = {"min": x["stipend"], "max": x["stipend"], "currency": None, "interval": None}
    source_id = (x.get("source_provider", "admin") + ":" + x.get("source_url", "").rstrip("/")).lower()
    if db().internships.find_one({"source_id": source_id}): return fail("This source listing already exists.", 409)
    now = datetime.now(timezone.utc)
    x.update({"active": True, "verified": True, "verified_by": g.user_id, "last_verified_at": now, "source_provider": x.get("source_provider", "admin_verified"), "source_id": source_id, "created_at": now, "created_by": g.user_id})
    try: r = db().internships.insert_one(x)
    except Exception: return fail("This source listing already exists.", 409)
    x["_id"] = r.inserted_id
    return jsonify(serialize(x)), 201

@api.put("/internships/<iid>")
@admin
def internship_update(iid):
    x = request.get_json(silent=True) or {}; x.pop("_id", None); x.pop("created_by", None)
    if not x.get("source_url") or not x.get("application_url"): return fail("Source URL and application URL are required.")
    if any(urlparse(x.get(k, "")).scheme != "https" for k in ["source_url", "application_url"]): return fail("Source and application URLs must use HTTPS.")
    if x.get("deadline") and isinstance(x["deadline"], str):
        try: x["deadline"] = datetime.fromisoformat(x["deadline"]).replace(tzinfo=timezone.utc)
        except ValueError: return fail("Deadline must be an ISO date.")
    x["last_verified_at"] = datetime.now(timezone.utc); x["verified"] = True
    try: r = db().internships.update_one({"_id": ObjectId(iid)}, {"$set": x})
    except Exception: return fail("Invalid internship id.")
    return (jsonify({"success": True}), 200) if r.matched_count else fail("Internship not found.", 404)

@api.delete("/internships/<iid>")
@admin
def internship_delete(iid):
    try: r = db().internships.update_one({"_id": ObjectId(iid)}, {"$set": {"active": False, "verified": False, "removed_at": datetime.now(timezone.utc)}})
    except Exception: return fail("Invalid internship id.")
    return (jsonify({"success": True}), 200) if r.matched_count else fail("Internship not found.", 404)

@api.get("/admin/internships")
@admin
def admin_internships():
    return jsonify(serialize(list(db().internships.find({}).sort("last_verified_at", -1).limit(500))))

@api.put("/admin/internships/<iid>/verify")
@admin
def verify_internship(iid):
    verified = bool((request.get_json(silent=True) or {}).get("verified"))
    try: result = db().internships.update_one({"_id": ObjectId(iid)}, {"$set": {"verified": verified, "active": verified, "last_verified_at": datetime.now(timezone.utc) if verified else None, "verified_by": g.user_id}})
    except Exception: return fail("Invalid internship id.")
    return (jsonify({"verified": verified}), 200) if result.matched_count else fail("Internship not found.", 404)

@api.post("/admin/internships/sync")
@admin
def sync_internships():
    from app.services.job_sources import sync_public_boards
    boards = [v.strip() for v in os.getenv("GREENHOUSE_BOARDS", "").split(",") if v.strip()]
    sites = [v.strip() for v in os.getenv("LEVER_SITES", "").split(",") if v.strip()]
    if not boards and not sites: return fail("No public career-board slugs are configured.", 503)
    return jsonify(sync_public_boards(db(), boards, sites, current_app.logger))
@api.post("/internships/<iid>/save")
@auth
def save_internship(iid):
    try: internship = db().internships.find_one({"_id": ObjectId(iid), "active": True, "verified": True})
    except Exception: internship = None
    if not internship: return fail("Verified internship not found.", 404)
    db().saved_internships.update_one({"student_id": g.user_id, "internship_id": internship["_id"]}, {"$setOnInsert": {"student_id": g.user_id, "internship_id": internship["_id"], "saved_at": datetime.now(timezone.utc)}}, upsert=True)
    return jsonify({"saved": True})

@api.delete("/internships/<iid>/save")
@auth
def unsave_internship(iid):
    try: db().saved_internships.delete_one({"student_id": g.user_id, "internship_id": ObjectId(iid)})
    except Exception: return fail("Invalid internship id.")
    return jsonify({"saved": False})

@api.get("/internships/saved")
@auth
def saved_internships():
    rows = list(db().saved_internships.find({"student_id": g.user_id}).sort("saved_at", -1))
    docs = [db().internships.find_one({"_id": row["internship_id"], "active": True, "verified": True}) for row in rows]
    return jsonify(serialize([d for d in docs if d]))
@api.post("/applications")
@auth
def apply():
    x=request.get_json(silent=True) or {}; iid=x.get("internship_id","")
    try: intern=db().internships.find_one({"_id":ObjectId(iid),"active":True,"verified":True})
    except Exception: intern=None
    if not intern: return fail("Internship not found.",404)
    if x.get("confirmed_by_student") is not True:
        return fail("Confirm that you submitted the application on the employer site before tracking it.")
    doc={"student_id":g.user_id,"internship_id":intern["_id"],"status":"Applied","created_at":datetime.now(timezone.utc),"cover_note":x.get("cover_note",""),"submission_channel":"external_employer_site","confirmed_by_student":True}
    try: r=db().applications.insert_one(doc)
    except Exception: return fail("You have already applied to this internship.",409)
    doc["_id"]=r.inserted_id; return jsonify(serialize(doc)),201

@api.get("/applications")
@auth
def applications():
    q={} if g.role=="admin" else {"student_id":g.user_id}
    rows=list(db().applications.find(q).sort("created_at",-1).limit(500))
    for a in rows: a["internship"]=db().internships.find_one({"_id":a["internship_id"]})
    return jsonify(serialize(rows))

@api.get("/applications/<aid>")
@auth
def application_detail(aid):
    try: a=db().applications.find_one({"_id":ObjectId(aid)})
    except Exception: a=None
    if not a or (g.role!="admin" and a["student_id"]!=g.user_id): return fail("Application not found.",404)
    a["internship"]=db().internships.find_one({"_id":a["internship_id"]}); return jsonify(serialize(a))

@api.put("/applications/<aid>/status")
@admin
def application_status(aid):
    status=(request.get_json(silent=True) or {}).get("status")
    if status not in ["Applied","Under Review","Shortlisted","Rejected","Selected"]: return fail("Unsupported application status.")
    try: r=db().applications.update_one({"_id":ObjectId(aid)},{"$set":{"status":status,"updated_at":datetime.now(timezone.utc)}})
    except Exception: return fail("Invalid application id.")
    return (jsonify({"success":True}),200) if r.matched_count else fail("Application not found.",404)

@api.post("/resume/upload")
@auth
def resume_upload():
    f=request.files.get("file")
    if not f or not f.filename.lower().endswith(".pdf"): return fail("Upload a PDF resume.")
    try:
        content=f.read(); doc=fitz.open(stream=content,filetype="pdf"); text="\\n".join(p.get_text() for p in doc)
    except Exception: return fail("Could not read this PDF. Please upload a valid, text-based PDF.")
    if not text.strip(): return fail("No readable text was found in this PDF.")
    known=["python","javascript","typescript","react","node.js","flask","django","sql","mongodb","aws","gcp","docker","kubernetes","java","c++","machine learning","data analysis","communication","leadership","teamwork","problem solving","figma","html","css"]
    lower=text.lower(); skills=[skill for skill in known if skill in lower]; score=min(95,35+len(skills)*4+min(len(text)//800,20))
    ai_analysis=None; ai_message=None
    if current_app.config.get("GROQ_API_KEY"):
        prompt=("Analyze this resume text for career development. Use only facts present in it. "
                "Return JSON with skills (array), qualifications (array), interests (array), strengths (array), "
                "recommendations (array), and summary (string). Do not infer protected traits or invent credentials. "
                "Resume text:\\n"+text[:12000])
        try:
            ai_analysis=ai_json(groq_chat([{"role":"user","content":prompt}],max_tokens=1300,json_mode=True))
            skills=list(dict.fromkeys(skills+text_list(ai_analysis.get("skills",[]),30)))
        except Exception as exc:
            ai_message=str(exc)
    else:
        ai_message="Resume text and skills were extracted, but AI analysis is unavailable. Set GROQ_API_KEY in backend/.env."
    r=db().resumes.insert_one({"user_id":g.user_id,"filename":f.filename,"text":text[:50000],"skills":skills,"score":score,"ai_analysis":ai_analysis,"created_at":datetime.now(timezone.utc)})
    profile_set={"resume_score":score}
    if ai_analysis and isinstance(ai_analysis.get("interests"),list): profile_set["interests"]=text_list(ai_analysis["interests"],20)
    db().student_profiles.update_one({"user_id":g.user_id},{"$addToSet":{"skills":{"$each":skills}},"$set":profile_set},upsert=True)
    return jsonify({"id":str(r.inserted_id),"filename":f.filename,"skills":skills,"score":score,"recommendations":text_list((ai_analysis or {}).get("recommendations",[]),10) or ["Tailor your summary to the target role.","Quantify outcomes in experience bullets.","Include relevant skills you can demonstrate."],"ai_analysis":ai_analysis,"ai_configured":bool(current_app.config.get("GROQ_API_KEY")),"ai_message":ai_message}),201

@api.get("/resume/analysis")
@auth
def resume_analysis():
    d=db().resumes.find_one({"user_id":g.user_id},sort=[("created_at",-1)])
    if not d: return fail("No resume uploaded yet.",404)
    d.pop("text",None); return jsonify(serialize(d))

def rank_internships(docs, profile):
    if not docs: return []
    skills=text_list(profile.get("skills",[]),30); interests=text_list(profile.get("interests",[]),20); roles=text_list(profile.get("preferred_roles",[]),10)
    query=" ".join(skills+roles+interests)
    local={}
    if query:
        texts=[" ".join([x.get("title","")]+x.get("required_skills",[])+[x.get("description","")]) for x in docs]
        try:
            matrix=TfidfVectorizer(stop_words="english").fit_transform(texts+[query])
            scores=cosine_similarity(matrix[-1],matrix[:-1]).flatten()
            for item,score in zip(docs,scores):
                matched=[skill for skill in skills if skill.lower() in (item.get("description","")+" "+" ".join(item.get("required_skills",[]))).lower()]
                local[str(item["_id"])]={"match_score":round(float(score)*100),"match_reason":"Profile overlap: "+", ".join(matched[:5]) if matched else "Review the published requirements against your profile."}
        except ValueError: pass
    for item in docs: item.update(local.get(str(item["_id"]),{"match_score":0,"match_reason":"Add profile skills and interests for personalized recommendations."}))
    if current_app.config.get("GROQ_API_KEY") and query:
        best=sorted(docs,key=lambda item:item.get("match_score",0),reverse=True)[:12]
        candidates=[{"id":str(i["_id"]),"title":i.get("title",""),"company":i.get("company",""),"location":i.get("location") or "Not stated",
                     "skills":i.get("required_skills",[])[:12],"eligibility":(i.get("eligibility") or "")[:220],"description":(i.get("description") or "")[:300]} for i in best]
        prompt=("Rank these real internship listings for the supplied student profile. Use only the supplied listing facts; do not invent requirements or guarantee eligibility. Return JSON with matches array of objects: id (exact candidate id), score (integer 0-100), reason (one concise evidence-based sentence). Student profile: "+json.dumps({"skills":skills,"interests":interests,"preferred_roles":roles})+" Candidates: "+json.dumps(candidates,ensure_ascii=False))
        try:
            result=ai_json(groq_chat([{"role":"user","content":prompt}],max_tokens=1800,json_mode=True)); valid_ids={c["id"] for c in candidates}
            for match in result.get("matches",[]):
                if not isinstance(match,dict) or match.get("id") not in valid_ids: continue
                try: score=max(0,min(100,int(match.get("score",0))))
                except (TypeError,ValueError): score=0
                candidate=next((item for item in docs if str(item["_id"])==match["id"]),None)
                if candidate: candidate.update({"match_score":score,"match_reason":str(match.get("reason",""))[:400]})
        except Exception as exc: current_app.logger.info("AI internship ranking unavailable; using profile overlap: %s",exc)
    docs.sort(key=lambda item:item.get("match_score",0),reverse=True)
    return docs

@api.route("/ai/recommendations", methods=["GET", "POST"])
@auth
def ai_recommendations():
    p=db().student_profiles.find_one({"user_id":g.user_id}) or {}
    docs=list(db().internships.find({"active":True,"verified":True,"$or":[{"deadline":None},{"deadline":{"$gte":datetime.now(timezone.utc)}}]}).limit(300))
    return jsonify(serialize(rank_internships(docs,p)[:20]))

@api.post("/ai/skill-gap")
@auth
def skill_gap():
    x=request.get_json(silent=True) or {}; role=str(x.get("role","")).strip()
    if not role: return fail("Target role is required.")
    p=db().student_profiles.find_one({"user_id":g.user_id}) or {}; skills=text_list(x.get("skills",p.get("skills",[])),40)
    try: output=ai_json(groq_chat([{"role":"user","content":f"For career role {role}, compare these student skills: {json.dumps(skills)}. Return concise JSON with required_skills (array), missing_skills (array), suggestions (array), and proficiency (object mapping known skills to beginner/intermediate/advanced). Do not claim credentials or certainty."}],max_tokens=1200,json_mode=True))
    except Exception as e: return fail(str(e),503)
    return jsonify({"role":role,"data":output,"analysis":json.dumps(output,ensure_ascii=False,indent=2)})

@api.post("/ai/roadmap")
@auth
def roadmap():
    x=request.get_json(silent=True) or {}; role=str(x.get("role","")).strip()
    if not role: return fail("Career role is required.")
    p=db().student_profiles.find_one({"user_id":g.user_id}) or {}
    try: output=ai_json(groq_chat([{"role":"user","content":f"Create a practical 8-week learning roadmap for {role}, considering these current skills: {json.dumps(p.get('skills',[]))}. Return JSON with beginner, intermediate, advanced arrays of weekly objects containing week, target, resources, estimated_hours. Use reputable learning resource names or URLs only when known; do not invent certifications."}],max_tokens=1800,json_mode=True))
    except Exception as e: return fail(str(e),503)
    doc={"user_id":g.user_id,"role":role,"content":json.dumps(output,ensure_ascii=False,indent=2),"data":output,"progress":{},"created_at":datetime.now(timezone.utc)}
    r=db().learning_roadmaps.insert_one(doc); doc["_id"]=r.inserted_id; return jsonify(serialize(doc)),201

@api.post("/ai/mock-interview")
@auth
def mock_interview():
    x=request.get_json(silent=True) or {}; role=str(x.get("role","")).strip(); answer=str(x.get("answer","")).strip()
    if not role: return fail("Target role is required.")
    if not answer:
        try: output=groq_chat([{"role":"user","content":f"Generate 5 varied, realistic mock interview questions for an internship candidate in {role}. Include behavioral and role-relevant questions. Do not imply the questions are from a specific employer."}],max_tokens=900)
        except Exception as e: return fail(str(e),503)
        doc={"user_id":g.user_id,"role":role,"questions":output,"created_at":datetime.now(timezone.utc)}
        r=db().mock_interviews.insert_one(doc); doc["_id"]=r.inserted_id; return jsonify(serialize(doc)),201
    try: output=groq_chat([{"role":"user","content":f"Evaluate this candidate answer for a {role} internship. Give a score out of 100 and specific concise feedback on clarity, evidence, relevance, and one improvement. Do not invent facts. Candidate answer: {answer[:8000]}"}],max_tokens=900)
    except Exception as e: return fail(str(e),503)
    return jsonify({"feedback":output})

@api.post("/ai/chat")
@auth
def career_chat():
    x=request.get_json(silent=True) or {}; question=str(x.get("message","")).strip()
    if not question: return fail("Enter a career question.")
    history=x.get("history",[]); messages=[{"role":"system","content":"You are SkillBridge career guidance. Give practical, supportive advice about skills, resumes, interviews, and career planning. Do not invent opportunities, employer facts, salaries, or credentials. For internship availability, direct students to verified listings and say you cannot confirm an opening unless it is in app data."}]
    if isinstance(history,list):
        for item in history[-8:]:
            if isinstance(item,dict) and item.get("role") in ("user","assistant") and isinstance(item.get("content"),str): messages.append({"role":item["role"],"content":item["content"][:2000]})
    messages.append({"role":"user","content":question[:4000]})
    try: answer=groq_chat(messages,max_tokens=900)
    except Exception as e: return fail(str(e),503)
    return jsonify({"answer":answer})

@api.get("/dashboard/student")
@auth
def student_dashboard():
    p=db().student_profiles.find_one({"user_id":g.user_id}) or {}; apps=list(db().applications.find({"student_id":g.user_id})); counts={s:sum(1 for a in apps if a.get("status")==s) for s in ["Applied","Under Review","Shortlisted","Rejected","Selected"]}
    ready=min(100,round(len(p.get("skills",[]))*7+(p.get("resume_score",0) or 0)*.35))
    return jsonify({"profile":serialize(p),"application_count":len(apps),"application_statuses":counts,"resume_score":p.get("resume_score",0),"career_readiness":ready,"learning_progress":0,"recent_applications":serialize(apps[-5:][::-1])})

@api.get("/dashboard/admin")
@admin
def admin_dashboard():
    return jsonify({"students":db().users.count_documents({"role":"student"}),"internships":db().internships.count_documents({"active":True,"verified":True,"$or":[{"deadline":None},{"deadline":{"$gte":datetime.now(timezone.utc)}}]}),"applications":db().applications.count_documents({}),"users":db().users.count_documents({})})

@api.get("/admin/users")
@admin
def admin_users():
    return jsonify(serialize([{k:v for k,v in u.items() if k!="password"} for u in db().users.find({},limit=500)]))











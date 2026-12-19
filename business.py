"""Anchor Point business routes. New feature set is disabled until explicitly configured.
SQLite database must be on a durable disk for production.
"""
import os, json, sqlite3, secrets, hashlib, hmac, time, re, threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlencode
from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse, RedirectResponse

router = APIRouter()
PUBLIC_ORIGINS = {"https://anchorpointfishing.com", "https://www.anchorpointfishing.com"}
BASE = Path(__file__).resolve().parent
SESSION_LIFETIME = 8 * 60 * 60
RATE_LOCK = threading.Lock()
RATE = {}
COLLECTIONS = {"tournaments", "sponsors", "payments", "inquiries"}

def enabled():
    return bool(os.getenv("AP_BUSINESS_DB") and os.getenv("AP_ADMIN_PASSWORD_HASH"))

def admin_origin():
    return os.getenv("AP_ADMIN_ORIGIN", "https://api.anchorpointfishing.com").rstrip("/")

def local():
    return admin_origin().startswith("http://127.0.0.1:") and os.getenv("AP_LOCAL_TEST") == "1"

def cookie_name():
    return "ap_local_session" if local() else "__Host-ap_session"

def ensure_enabled():
    if not enabled():
        raise HTTPException(503, "Business features are not configured")

@contextmanager
def db():
    ensure_enabled()
    path = Path(os.environ["AP_BUSINESS_DB"])
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript("""
        CREATE TABLE IF NOT EXISTS records (
            kind TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(kind,id));
        CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS activity (
            day TEXT NOT NULL, event TEXT NOT NULL, sponsor TEXT NOT NULL DEFAULT '',
            n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day,event,sponsor));
        """)
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()

def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    key = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**15, r=8, p=1, dklen=32, maxmem=64*1024*1024)
    return salt + ":" + key.hex()

def valid_password(password):
    stored = os.getenv("AP_ADMIN_PASSWORD_HASH", "")
    try:
        salt, _ = stored.split(":", 1)
        return hmac.compare_digest(hash_password(password, salt), stored)
    except (ValueError, TypeError):
        return False

def guard_origin(request, admin=False):
    allowed = {admin_origin()} if admin else PUBLIC_ORIGINS | {admin_origin()}
    if local():
        allowed |= {"http://127.0.0.1:8000", "http://localhost:8000"}
    if request.headers.get("origin") not in allowed:
        raise HTTPException(403, "Origin not allowed")

def limit(request, key, max_count, seconds):
    # In-memory single-instance limiter, no raw visitor IP stored on disk.
    now = time.monotonic()
    client = request.client.host if request.client else "unknown"
    index = (key, client)
    with RATE_LOCK:
        for k, (start, _) in list(RATE.items()):
            if now-start > 3600:
                RATE.pop(k, None)
        if len(RATE) > 10000 and index not in RATE:
            raise HTTPException(429, "Please try again later")
        start, count = RATE.get(index, (now, 0))
        if now-start >= seconds:
            start, count = now, 0
        if count >= max_count:
            raise HTTPException(429, "Too many requests; try again later")
        RATE[index] = start, count+1

async def body(request):
    # Enforce body limit even for chunked requests.
    if "application/json" not in request.headers.get("content-type", ""):
        raise HTTPException(415, "JSON required")
    chunks=[]; size=0
    async for chunk in request.stream():
        size += len(chunk)
        if size > 32768:
            raise HTTPException(413, "Request too large")
        chunks.append(chunk)
    try:
        value=json.loads(b"".join(chunks))
        if not isinstance(value,dict): raise ValueError()
        return value
    except (ValueError,UnicodeError):
        raise HTTPException(400,"Invalid JSON")

def session(request, changing=False):
    ensure_enabled()
    if request.headers.get("origin") not in (None,admin_origin()):
        raise HTTPException(403,"Admin origin not allowed")
    if request.headers.get("sec-fetch-site") not in (None,"same-origin","none"):
        raise HTTPException(403,"Cross-origin admin request not allowed")
    token=request.cookies.get(cookie_name(),"")
    if not token or len(token)>100:
        raise HTTPException(401,"Sign in required")
    with db() as con:
        row=con.execute("SELECT csrf, expires FROM sessions WHERE token_hash=?",(digest(token),)).fetchone()
    if not row or row["expires"]<int(time.time()):
        raise HTTPException(401,"Session expired")
    if changing:
        guard_origin(request,admin=True)
        if not hmac.compare_digest(request.headers.get("x-csrf-token",""),row["csrf"]):
            raise HTTPException(403,"Invalid CSRF token")
    return row["csrf"]

def response(data, status=200):
    return JSONResponse(data,status_code=status,headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"})

def field(d,k,maximum=250,required=False):
    value=d.get(k,"")
    if not isinstance(value,str) or len(value)>maximum:
        raise HTTPException(422,f"Invalid {k}")
    value=value.strip()
    if required and not value:
        raise HTTPException(422,f"{k} is required")
    return value

def choice(d,k,options,default):
    value=d.get(k,default)
    if value not in options:
        raise HTTPException(422,f"Invalid {k}")
    return value

def iso(d,k,required=False):
    v=field(d,k,10,required)
    if v:
        try: date.fromisoformat(v)
        except ValueError: raise HTTPException(422,f"Invalid {k}")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}",v):
            raise HTTPException(422,f"Invalid {k}")
    return v

def clock(d,k):
    v=field(d,k,5,True)
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d",v):
        raise HTTPException(422,f"Invalid {k}")
    return v

def url(d,k):
    v=field(d,k,500)
    if v:
        try: p=urlsplit(v)
        except ValueError: raise HTTPException(422,f"Invalid {k}")
        if p.scheme not in ("http","https") or not p.hostname or p.username or p.password or re.search(r'[\s<>"\']',v):
            raise HTTPException(422,f"Invalid {k}")
    return v

def amount(d,k):
    v=d.get(k,0)
    if isinstance(v,bool) or not isinstance(v,(int,float)) or not 0<=v<=100000:
        raise HTTPException(422,f"Invalid {k}")
    return round(v,2)

def tournament(d,public=False):
    out={k:field(d,k,120,True) for k in ("name","lake","ramp","organizer")}
    out.update({k:field(d,k,250) for k in ("town","weighPlace","species","fee","contact")})
    out["email"]=field(d,"email",150,public)
    if out["email"] and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",out["email"]):
        raise HTTPException(422,"Invalid email")
    out["date"]=iso(d,"date",True)
    if public and out["date"]<date.today().isoformat():
        raise HTTPException(422,"Event date is in the past")
    out["zone"]=choice(d,"zone",["Eastern","Central"],"Eastern")
    for k in ("register","start","weigh"): out[k]=clock(d,k)
    if not out["register"]<=out["start"]<=out["weigh"]:
        raise HTTPException(422,"Invalid same-day time sequence")
    out["notes"]=field(d,"notes",1200)
    out["url"]=url(d,"url")
    out["status"]="Pending" if public else choice(d,"status",["Pending","Published","Draft","Rejected"],"Pending")
    out["featured"]=False if public else d.get("featured") is True
    out["featureFrom"]="" if public else iso(d,"featureFrom")
    out["featureTo"]="" if public else iso(d,"featureTo")
    if out["featured"] and (not out["featureFrom"] or not out["featureTo"] or out["featureFrom"]>out["featureTo"]):
        raise HTTPException(422,"Invalid featured dates")
    return out

def sponsor(d):
    out={k:field(d,k,200,k in ("name","lake")) for k in ("name","lake","contact","notes","cta","phone","address")}
    out["package"]=choice(d,"package",["Local Business","Lake Partner","Premier","Custom"],"Local Business")
    out["placement"]=choice(d,"placement",["Directory / map","Lake page","Homepage","Multiple placements"],"Directory / map")
    out["status"]=choice(d,"status",["Pending","Active","Paused"],"Pending")
    out["price"]=amount(d,"price")
    out["url"]=url(d,"url"); out["logo"]=url(d,"logo")
    out["starts"]=iso(d,"starts"); out["ends"]=iso(d,"ends")
    if out["starts"] and out["ends"] and out["starts"]>out["ends"]:
        raise HTTPException(422,"Invalid contract dates")
    for k, maximum in (("lat",90),("lon",180)):
        v=d.get(k)
        if v in ("",None): out[k]=None
        elif isinstance(v,(float,int)) and not isinstance(v,bool) and -maximum<=v<=maximum: out[k]=v
        else: raise HTTPException(422,f"Invalid {k}")
    return out

def payment(d):
    return {"payer":field(d,"payer",200,True),"category":choice(d,"category",["Sponsorship","Featured tournament","Affiliate","Merchandise","Other"],"Sponsorship"),"date":iso(d,"date",True),"amount":amount(d,"amount"),"status":choice(d,"status",["Paid","Unpaid"],"Unpaid"),"note":field(d,"note",500)}

def records(kind):
    with db() as con:
        rows=con.execute("SELECT id,data FROM records WHERE kind=?",(kind,)).fetchall()
    return [dict(json.loads(r["data"]),id=r["id"]) for r in rows]

def put(kind,data,id=None):
    id=id or secrets.token_hex(16)
    with db() as con:
        con.execute("INSERT INTO records(kind,id,data) VALUES(?,?,?) ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data",(kind,id,json.dumps(data,allow_nan=False)))
    return dict(data,id=id)

def log_event(event, sponsor_id=""):
    with db() as con:
        con.execute("INSERT INTO activity(day,event,sponsor,n) VALUES(?,?,?,1) ON CONFLICT(day,event,sponsor) DO UPDATE SET n=n+1",(date.today().isoformat(),event,sponsor_id))

def current_sponsors():
    today=date.today().isoformat()
    return [s for s in records("sponsors") if s["status"]=="Active" and (not s.get("starts") or s["starts"]<=today) and (not s.get("ends") or s["ends"]>=today)]

def public_sponsors():
    if not enabled(): return []
    # Exclude private contacts, prices and internal notes from public payload.
    out=[]
    for s in current_sponsors():
        item={"id":s["id"],"name":s["name"],"lakes":[s["lake"]],"region":s["lake"],"website":s["url"],"logoUrl":s["logo"],"cta":s["cta"] or "Local fishing sponsor","active":True,"placement":s["placement"],"phone":s.get("phone","")}
        if s.get("lat") is not None and s.get("lon") is not None:
            item.update(lat=s["lat"],lon=s["lon"])
            item["directionsUrl"]="https://www.google.com/maps/search/?"+urlencode({"api":1,"query":str(s["lat"])+","+str(s["lon"])})
        out.append(item)
    return out

@router.get("/business/tournaments")
def public_tournaments():
    if not enabled(): return []
    today=date.today().isoformat()
    out=[]
    for t in records("tournaments"):
        if t["status"]!="Published" or t["date"]<today: continue
        item={k:v for k,v in t.items() if k not in ("email","status","featureFrom","featureTo")}
        item["featured"]=bool(t["featured"] and t["featureFrom"]<=today<=t["featureTo"])
        out.append(item)
    return sorted(out,key=lambda t:(not t["featured"],t["date"]))

@router.post("/business/submissions")
async def submit(request:Request):
    ensure_enabled(); guard_origin(request); limit(request,"submit",6,3600)
    d=tournament(await body(request),True)
    r=put("tournaments",d)
    return response({"id":r["id"],"status":"Pending"},201)

@router.post("/business/inquiries")
async def inquiry(request:Request):
    ensure_enabled(); guard_origin(request); limit(request,"inquiry",5,3600)
    d=await body(request)
    entry={k:field(d,k,150,k in ("name","email","package")) for k in ("name","email","package","area")}
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",entry["email"]): raise HTTPException(422,"Invalid email")
    entry.update(notes=field(d,"notes",1200),status="New",date=date.today().isoformat())
    r=put("inquiries",entry)
    return response({"id":r["id"],"status":"Received"},201)

@router.post("/track")
async def track(request:Request):
    ensure_enabled(); guard_origin(request); limit(request,"track",300,60)
    d=await body(request)
    event=choice(d,"eventType",["view","website","call","directions","map_pin"],"view")
    sid=field(d,"sponsorId",64,True)
    if sid not in {s["id"] for s in current_sponsors()}: raise HTTPException(404,"Unknown sponsor")
    log_event("sponsor_"+event,sid)
    return response({"ok":True})

@router.post("/business/pageview")
async def pageview(request:Request):
    ensure_enabled(); guard_origin(request); limit(request,"pageview",120,60)
    d=await body(request)
    section=choice(d,"section",["dashboard","lake-levels","tournaments","map-tools","regulations","gear","advertise"],"dashboard")
    log_event("page_"+section)
    return response({"ok":True})

LOGIN='''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Anchor Point owner sign-in</title><style>body{background:#080f1a;color:#e8eef5;font:16px system-ui;display:grid;place-items:center;min-height:95vh;margin:0}main{width:min(390px,90vw);background:#101b29;border:1px solid #26364a;border-radius:16px;padding:27px;box-sizing:border-box}h1{font-size:24px}label,input,button{display:block;width:100%;box-sizing:border-box}input,button{padding:12px;margin:8px 0 14px;border-radius:8px;font:inherit}input{background:#080f1a;color:white;border:1px solid #26364a}button{background:#1879ad;color:white;border:0;cursor:pointer}p{color:#a3b4c7}</style><main><h1>⚓ Anchor Point Fishing</h1><p>Owner dashboard · Sign in</p><form id="login"><label>Administrator password<input type="password" name="password" required autocomplete="current-password" maxlength="256"></label><button>Sign in</button><p id="error" role="status"></p></form><script>document.getElementById("login").onsubmit=async e=>{e.preventDefault();const error=document.getElementById("error");try{const r=await fetch("/admin/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({password:e.target.password.value})});if(r.ok)location.replace("/admin");else error.textContent=r.status===429?"Too many attempts. Try later.":"Sign-in failed.";}catch{error.textContent="Unable to connect.";}};</script></main></html>'''

@router.get("/admin")
def admin(request:Request):
    ensure_enabled()
    try: session(request)
    except HTTPException as e:
        if e.status_code==401: return HTMLResponse(LOGIN,headers=admin_headers("login"))
        raise
    return FileResponse(BASE/"owner.html",headers=admin_headers("dashboard"))

def admin_headers(page):
    return {"Cache-Control":"no-store","X-Frame-Options":"DENY","X-Content-Type-Options":"nosniff","Referrer-Policy":"no-referrer","Content-Security-Policy":"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"}

@router.post("/admin/login")
async def login(request:Request):
    ensure_enabled(); guard_origin(request,admin=True); limit(request,"login",5,900)
    data=await body(request)
    password=field(data,"password",256,True)
    if not valid_password(password): raise HTTPException(401,"Invalid credentials")
    token=secrets.token_urlsafe(32); csrf=secrets.token_urlsafe(32)
    with db() as con:
        con.execute("DELETE FROM sessions WHERE expires<?",(int(time.time()),))
        con.execute("INSERT INTO sessions VALUES(?,?,?)",(digest(token),csrf,int(time.time())+SESSION_LIFETIME))
    r=response({"ok":True})
    r.set_cookie(cookie_name(),token,max_age=SESSION_LIFETIME,httponly=True,secure=not local(),samesite="strict",path="/")
    return r

@router.get("/admin/api/state")
def admin_state(request:Request):
    csrf=session(request)
    with db() as con:
        activity=[dict(r) for r in con.execute("SELECT day,event,sponsor,n FROM activity ORDER BY day").fetchall()]
    return response({"csrf":csrf,**{k:records(k) for k in COLLECTIONS},"activity":activity})

@router.post("/admin/api/{kind}")
async def save_record(kind:str,request:Request):
    session(request,True)
    if kind not in COLLECTIONS-{"inquiries"}: raise HTTPException(404,"Unknown collection")
    d=await body(request); id=d.get("id")
    if id and (not isinstance(id,str) or not re.fullmatch(r"[a-f0-9]{32}",id)): raise HTTPException(422,"Invalid ID")
    if id and id not in {r["id"] for r in records(kind)}: raise HTTPException(404,"Record not found")
    checked={"tournaments":tournament,"sponsors":sponsor,"payments":payment}[kind](d)
    return response(put(kind,checked,id))

@router.delete("/admin/api/{kind}/{id}")
def delete_record(kind:str,id:str,request:Request):
    session(request,True)
    if kind not in COLLECTIONS: raise HTTPException(404,"Unknown collection")
    with db() as con: con.execute("DELETE FROM records WHERE kind=? AND id=?",(kind,id))
    return response({"ok":True})

@router.post("/admin/logout")
def logout(request:Request):
    session(request,True)
    token=request.cookies.get(cookie_name(),"")
    with db() as con: con.execute("DELETE FROM sessions WHERE token_hash=?",(digest(token),))
    r=response({"ok":True});r.delete_cookie(cookie_name(),path="/",secure=not local(),httponly=True,samesite="strict")
    return r

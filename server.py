"""Arena OS — local-first café management. Python 3.11+, standard library only."""
import argparse, ipaddress, csv, hashlib, hmac, io, json, math, os, re, secrets, sqlite3, time, threading, webbrowser
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROOT = Path(__file__).resolve().parent
DB = Path(os.getenv('ARENA_DB', str(ROOT/'data'/'arena.sqlite3')))
IST = timezone(timedelta(hours=5, minutes=30))
RAILWAY = bool(os.getenv('RAILWAY_PROJECT_ID') or os.getenv('ARENA_RAILWAY') == '1')
CLOUD = os.getenv('ARENA_CLOUD') == '1' or RAILWAY
PUBLIC_ORIGIN = (os.getenv('ARENA_ORIGIN') or ('https://' + os.environ['RAILWAY_PUBLIC_DOMAIN'] if RAILWAY and os.getenv('RAILWAY_PUBLIC_DOMAIN') else '')).rstrip('/')
COOKIE_SECURE = CLOUD or os.getenv('ARENA_SECURE_COOKIE') == '1'

def cloud_config():
    if CLOUD:
        o=urlparse(PUBLIC_ORIGIN)
        if o.scheme!='https' or not o.hostname or o.path or o.query or o.fragment or o.username or o.password or o.port:
            raise RuntimeError('ARENA_ORIGIN must be a plain HTTPS domain, without port or path')

def railway_permissions():
    # Railway mounts the persistent volume as root. Drop privileges before serving.
    if not RAILWAY: return
    if DB != Path('/data/arena.sqlite3') or os.getenv('RAILWAY_VOLUME_MOUNT_PATH') != '/data':
        raise RuntimeError('Railway requires persistent volume mounted at /data and ARENA_DB=/data/arena.sqlite3')
    if os.getuid() == 0:
        os.chown('/data',10001,10001); os.chmod('/data',0o700)
        os.setgroups([]); os.setgid(10001); os.setuid(10001)

def throttle(server,key,limit,seconds=60):
    # In-memory, bounded protection; restart resets counts. Not a distributed WAF.
    with server.throttle_lock:
        t=time.monotonic(); attempts=server.attempts
        if len(attempts)>=10000:
            for k in list(attempts):
                if not attempts[k] or attempts[k][-1]<=t-60: del attempts[k]
        if key not in attempts and len(attempts)>=10000: raise Error('Server busy; retry shortly',429)
        recent=[v for v in attempts.get(key,[]) if v>t-seconds]
        require(len(recent)<limit,'Too many requests; retry shortly',429)
        recent.append(t); attempts[key]=recent

SCHEMA = '''
CREATE TABLE IF NOT EXISTS cafes(id INTEGER PRIMARY KEY, name TEXT NOT NULL, slug TEXT UNIQUE NOT NULL, currency TEXT DEFAULT 'INR', accent TEXT DEFAULT '#9b87ff', language TEXT DEFAULT 'en', address TEXT DEFAULT '', active INTEGER DEFAULT 1, license_until TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, cafe_id INTEGER REFERENCES cafes(id), username TEXT UNIQUE NOT NULL, password TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','owner','staff')), active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS auth(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires INTEGER NOT NULL, csrf TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stations(id INTEGER PRIMARY KEY, cafe_id INTEGER NOT NULL REFERENCES cafes(id), name TEXT NOT NULL, kind TEXT NOT NULL, rate INTEGER NOT NULL CHECK(rate>=0), mode TEXT NOT NULL DEFAULT 'hour' CHECK(mode IN ('hour','frame','match')), extra_rate INTEGER DEFAULT 0, maintenance INTEGER DEFAULT 0, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS customers(id INTEGER PRIMARY KEY, cafe_id INTEGER NOT NULL REFERENCES cafes(id), name TEXT NOT NULL, contact TEXT DEFAULT '', consent INTEGER DEFAULT 0, created INTEGER NOT NULL, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS sessions(id INTEGER PRIMARY KEY, cafe_id INTEGER NOT NULL REFERENCES cafes(id), station_id INTEGER NOT NULL REFERENCES stations(id), customer_id INTEGER REFERENCES customers(id), label TEXT DEFAULT '', game TEXT DEFAULT '', started INTEGER NOT NULL, due INTEGER, ended INTEGER, rate INTEGER NOT NULL, mode TEXT NOT NULL, players INTEGER DEFAULT 1, units INTEGER DEFAULT 1, status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','closed','cancelled')), total INTEGER DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_station ON sessions(station_id) WHERE status='active';
CREATE TABLE IF NOT EXISTS bookings(id INTEGER PRIMARY KEY, cafe_id INTEGER NOT NULL REFERENCES cafes(id), station_id INTEGER NOT NULL REFERENCES stations(id), customer_id INTEGER REFERENCES customers(id), name TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL, status TEXT DEFAULT 'pending' CHECK(status IN ('pending','confirmed','completed','cancelled')), created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id), name TEXT NOT NULL, price INTEGER NOT NULL CHECK(price>=0), cost INTEGER NOT NULL CHECK(cost>=0), stock INTEGER NOT NULL CHECK(stock>=0), active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS cart(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id),session_id INTEGER NOT NULL REFERENCES sessions(id),product_id INTEGER NOT NULL REFERENCES products(id),name TEXT NOT NULL,qty INTEGER NOT NULL,price INTEGER NOT NULL,cost INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS invoices(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id), session_id INTEGER UNIQUE REFERENCES sessions(id), customer_id INTEGER REFERENCES customers(id), kind TEXT DEFAULT 'session', created INTEGER NOT NULL, subtotal INTEGER NOT NULL, discount INTEGER DEFAULT 0, total INTEGER NOT NULL, paid INTEGER NOT NULL, method TEXT NOT NULL, reference TEXT DEFAULT '', membership_minutes INTEGER DEFAULT 0, cost INTEGER DEFAULT 0, refunded INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS packages(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id),name TEXT NOT NULL,minutes INTEGER NOT NULL,price INTEGER NOT NULL,days INTEGER NOT NULL,active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS passes(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id),customer_id INTEGER NOT NULL REFERENCES customers(id),package_id INTEGER NOT NULL REFERENCES packages(id),remaining INTEGER NOT NULL,expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS expenses(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id),name TEXT NOT NULL,amount INTEGER NOT NULL,created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS offers(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id),title TEXT NOT NULL,description TEXT NOT NULL,percent INTEGER DEFAULT 0,from_hour INTEGER DEFAULT 0,to_hour INTEGER DEFAULT 24,active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS tournaments(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id),name TEXT NOT NULL,game TEXT NOT NULL,event_date TEXT NOT NULL,status TEXT DEFAULT 'registration');
CREATE TABLE IF NOT EXISTS entrants(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id),tournament_id INTEGER NOT NULL REFERENCES tournaments(id),name TEXT NOT NULL, UNIQUE(tournament_id,name));
CREATE TABLE IF NOT EXISTS matches(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id),tournament_id INTEGER NOT NULL REFERENCES tournaments(id),round INTEGER NOT NULL,slot INTEGER NOT NULL,a TEXT NOT NULL,b TEXT NOT NULL,sa INTEGER,sb INTEGER,winner TEXT,UNIQUE(tournament_id,round,slot));
CREATE TABLE IF NOT EXISTS queue(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id),name TEXT NOT NULL,game TEXT NOT NULL,created INTEGER NOT NULL,status TEXT DEFAULT 'waiting');
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,cafe_id INTEGER REFERENCES cafes(id),user_id INTEGER,action TEXT NOT NULL,detail TEXT NOT NULL,created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS shifts(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id),user_id INTEGER NOT NULL REFERENCES users(id),start INTEGER NOT NULL,end INTEGER);
CREATE TABLE IF NOT EXISTS maintenance(id INTEGER PRIMARY KEY,cafe_id INTEGER NOT NULL REFERENCES cafes(id),station_id INTEGER NOT NULL REFERENCES stations(id),note TEXT NOT NULL,due TEXT NOT NULL,done INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS sessions_cafe ON sessions(cafe_id,started);
CREATE INDEX IF NOT EXISTS invoices_cafe ON invoices(cafe_id,created);
CREATE INDEX IF NOT EXISTS booking_cafe ON bookings(cafe_id,station_id,start,end);
'''

def now(): return int(time.time())
def day_start(t=None):
    d=datetime.fromtimestamp(t if t is not None else now(),IST); return int(d.replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
def today(): return datetime.now(IST).date().isoformat()
def connect():
    c=sqlite3.connect(DB,timeout=15); c.row_factory=sqlite3.Row; c.execute('PRAGMA foreign_keys=ON'); c.execute('PRAGMA busy_timeout=15000'); return c
def rows(c,q,args=()): return [dict(r) for r in c.execute(q,args)]
def one(c,q,args=()):
    r=c.execute(q,args).fetchone(); return dict(r) if r else None
def insert(c,table,**kw):
    return c.execute(f'INSERT INTO {table} ({",".join(kw)}) VALUES ({",".join("?" for _ in kw)})',tuple(kw.values())).lastrowid
def pwd_hash(p):
    salt=secrets.token_hex(16); return salt+':'+hashlib.pbkdf2_hmac('sha256',p.encode(),bytes.fromhex(salt),600000).hex()
def verify(p,encoded):
    try:
        s,v=encoded.split(':'); return hmac.compare_digest(v,hashlib.pbkdf2_hmac('sha256',p.encode(),bytes.fromhex(s),600000).hex())
    except (ValueError,AttributeError): return False
class Error(Exception):
    def __init__(self,msg,status=400): super().__init__(msg); self.status=status

def require(test,msg,status=400):
    if not test: raise Error(msg,status)
def string(d,k,limit=100,default=None):
    v=d.get(k,default); require(isinstance(v,str),f'{k} is required'); v=v.strip(); require(len(v)<=limit,f'{k} is too long'); return v
def nonempty(d,k,limit=100):
    v=string(d,k,limit); require(v,f'{k} cannot be empty'); return v
def integer(d,k,lo=0,hi=1000000000,default=None):
    v=d.get(k,default); require(type(v) is int and lo<=v<=hi,f'{k} must be a whole number from {lo} to {hi}'); return v
def choice(d,k,values,default=None):
    v=d.get(k,default); require(v in values,f'Invalid {k}'); return v
def dateval(d,k):
    v=nonempty(d,k,10)
    try: datetime.strptime(v,'%Y-%m-%d')
    except ValueError: raise Error('Invalid date')
    return v
def obj(c,table,cid,id):
    r=one(c,f'SELECT * FROM {table} WHERE cafe_id=? AND id=?',(cid,id)); require(r,'Record not found',404); return r
def audit(c,u,action,detail,cid=None):
    insert(c,'audit',cafe_id=cid if cid is not None else u['cafe_id'],user_id=u['id'],action=action,detail=str(detail)[:500],created=now())
def owner(u): require(u['role'] in ('owner','admin'),'Owner permission required',403)
def cafe_user(u): require(u['role'] in ('owner','staff') and u['cafe_id'],'Café account required',403)
def password(d,k='password'): return nonempty(d,k,200)
def strong_password(d,k='password'):
    p=password(d,k); require(len(p)>=10,'Use a password with at least 10 characters'); return p
def username(d):
    v=nonempty(d,'username',60).lower(); require(re.fullmatch(r'[a-z0-9_.-]{3,60}',v),'Username must be 3–60 letters, numbers, dots, hyphens or underscores'); return v

def init(demo=False):
    DB.parent.mkdir(parents=True,exist_ok=True)
    with closing(connect()) as c, c:
        c.execute('PRAGMA journal_mode=WAL'); c.executescript(SCHEMA)
        if one(c,'SELECT id FROM users LIMIT 1'):
            if CLOUD:
                for u in rows(c,"SELECT username,password FROM users WHERE username IN ('demo','staff')"):
                    if verify('ArenaDemo2026!' if u['username']=='demo' else 'ArenaStaff2026!',u['password']):
                        raise RuntimeError('Refusing cloud startup with default demo credentials. Use a clean database.')
            return
        admin_pw=secrets.token_urlsafe(24)
        if CLOUD:
            if RAILWAY:
                admin_pw=os.getenv('ARENA_ADMIN_PASSWORD','')
            else:
                secret=Path(os.getenv('ARENA_ADMIN_PASSWORD_FILE','/run/secrets/arena_admin'))
                if not secret.is_file(): raise RuntimeError('Initial admin password file missing')
                admin_pw=secret.read_text().strip()
            if len(admin_pw)<20: raise RuntimeError('Initial admin password must be at least 20 characters')
        insert(c,'users',username='admin',password=pwd_hash(admin_pw),role='admin',cafe_id=None)
        if not CLOUD: print('INITIAL ADMIN username: admin | password:',admin_pw,flush=True)
        if demo:
            cid=insert(c,'cafes',name='Nexus Gaming Arena',slug='nexus',address='Demo café — not a real business')
            insert(c,'users',cafe_id=cid,username='demo',password=pwd_hash('ArenaDemo2026!'),role='owner')
            insert(c,'users',cafe_id=cid,username='staff',password=pwd_hash('ArenaStaff2026!'),role='staff')
            for name,kind,rate,mode,extra in [('PS5 01','PS5',10000,'hour',3000),('PS5 02','PS5',10000,'hour',3000),('PS5 03','PS5',10000,'hour',3000),('Pool 01','Pool',8000,'hour',0),('Snooker 01','Snooker',12000,'frame',0),('PC 01','PC',7000,'hour',0)]:
                insert(c,'stations',cafe_id=cid,name=name,kind=kind,rate=rate,mode=mode,extra_rate=extra)
            for n,p,co,s in [('Cold drink',4000,2500,24),('Chips',3000,1800,32),('Water',2000,1000,20)]: insert(c,'products',cafe_id=cid,name=n,price=p,cost=co,stock=s)
            for n in ['Shadow FC','Cue Master','Player One']: insert(c,'customers',cafe_id=cid,name=n,created=now())
            insert(c,'packages',cafe_id=cid,name='5-hour pass',minutes=300,price=40000,days=30)
            insert(c,'offers',cafe_id=cid,title='Afternoon special',description='20% off hourly play, 12–3 PM',percent=20,from_hour=12,to_hour=15)
            insert(c,'tournaments',cafe_id=cid,name='Weekend Champions',game='EA FC',event_date=(datetime.now(IST).date()+timedelta(days=5)).isoformat())
            # Historical closed sample sessions provide illustrative analytics and forecast training.
            for back in range(1,22):
                for st in (1,2,4):
                    for ix,h in enumerate((13,18,20) if back%7 in (0,1,6) else (18,20)):
                        start=day_start()-back*86400+h*3600+st*60; duration=45+((back+st+ix)%4)*15; rate=8000 if st==4 else 10000; total=math.ceil(rate*duration/60)
                        sid=insert(c,'sessions',cafe_id=cid,station_id=st,customer_id=(back+st)%3+1,game='Pool' if st==4 else 'EA FC',started=start,ended=start+duration*60,rate=rate,mode='hour',status='closed',total=total)
                        insert(c,'invoices',cafe_id=cid,session_id=sid,customer_id=(back+st)%3+1,created=start+duration*60,subtotal=total,total=total,paid=total,method='cash')
            print('DEMO ONLY: demo / ArenaDemo2026! | staff / ArenaStaff2026!',flush=True)

def session_amount(s,t=None):
    elapsed=max(0,(s['ended'] or t or now())-s['started']); minutes=max(1,math.ceil(elapsed/60))
    return (s['rate']*minutes+59)//60 if s['mode']=='hour' else s['rate']*s['units']
def clash(c,cid,station,start,end,exclude=0):
    return one(c,"SELECT id FROM bookings WHERE cafe_id=? AND station_id=? AND status='confirmed' AND start<? AND end>? AND id<>?",(cid,station,end,start,exclude))
def available(c,cid,station):
    s=obj(c,'stations',cid,station); require(s['active'] and not s['maintenance'],'Station is unavailable'); require(not one(c,"SELECT id FROM sessions WHERE station_id=? AND status='active'",(station,)),'Station already in use',409); return s

def predict(c,cid,days=21):
    """Ridge regression on hourly occupied fractions; features: hour/day cyclic and weekend. No fabricated fit metrics."""
    end=day_start(); start=end-days*86400
    count=one(c,'SELECT count(*) n FROM stations WHERE cafe_id=? AND active=1',(cid,))['n']
    hist=rows(c,"SELECT started,ended,station_id FROM sessions WHERE cafe_id=? AND status='closed' AND ended>? AND started<?",(cid,start,end))
    active_days=len({datetime.fromtimestamp(s['started'],IST).date() for s in hist})
    if len(hist)<15 or active_days<7 or not count: return {'ready':False,'reason':'Collect at least 15 completed sessions across 7 separate days.','sessions':len(hist),'days':active_days}
    def feat(t):
        d=datetime.fromtimestamp(t,IST); h=d.hour; w=d.weekday(); return [1,math.sin(h*math.tau/24),math.cos(h*math.tau/24),math.sin(h*math.tau/12),math.cos(h*math.tau/12),math.sin(w*math.tau/7),math.cos(w*math.tau/7),float(w>=5)]
    X=[]; Y=[]
    for t in range(start,end,3600):
        X.append(feat(t)); Y.append(min(1,sum(max(0,min(t+3600,s['ended'])-max(t,s['started'])) for s in hist)/(3600*count)))
    def train(X,Y):
        n=len(X[0]); a=[[sum(x[i]*x[j] for x in X)+(1 if i==j and i else 0) for j in range(n)]+[sum(x[i]*y for x,y in zip(X,Y))] for i in range(n)]
        for i in range(n):
            p=max(range(i,n),key=lambda k:abs(a[k][i])); a[i],a[p]=a[p],a[i]; div=a[i][i]; a[i]=[v/div for v in a[i]]
            for k in range(n):
                if k!=i:
                    f=a[k][i]; a[k]=[v-f*w for v,w in zip(a[k],a[i])]
        return [r[-1] for r in a]
    def estimate(w,x): return max(0,min(1,sum(a*b for a,b in zip(w,x))))
    cut=len(X)-72; w=train(X[:cut],Y[:cut]); mae=sum(abs(estimate(w,x)-y) for x,y in zip(X[cut:],Y[cut:]))/72
    w=train(X,Y); future=[{'hour':h,'occupancy':round(100*estimate(w,feat(end+h*3600)),1)} for h in range(10,23)]
    return {'ready':True,'model':'Ridge regression (8 features, L2 regularization)','sessions':len(hist),'days':active_days,'mae':round(mae*100,1),'forecast':future,'note':'Estimate for today from previous 21 calendar days; zero recorded sessions treated as zero occupancy. Current station count used historically.'}

def insights(c,cid):
    start=day_start()-30*86400
    hist=rows(c,"SELECT started,ended,station_id FROM sessions WHERE cafe_id=? AND status='closed' AND started>=?",(cid,start))
    hours={h:0 for h in range(10,23)}
    for s in hist:
        for t in range(s['started']//3600*3600,s['ended'],3600):
            h=datetime.fromtimestamp(t,IST).hour
            if h in hours: hours[h]+=1
    lost=rows(c,"SELECT c.id,c.name,MAX(s.started) last FROM customers c JOIN sessions s ON c.id=s.customer_id AND s.cafe_id=c.cafe_id WHERE c.cafe_id=? AND c.active=1 AND c.consent=1 AND s.status='closed' GROUP BY c.id HAVING MAX(s.started)<?",(cid,day_start()-30*86400))
    games=rows(c,"SELECT game,COUNT(*) n FROM sessions WHERE cafe_id=? AND status='closed' AND started>=? AND game<>'' GROUP BY game ORDER BY n DESC LIMIT 5",(cid,start))
    tips=[]
    if hist:
        low=min(hours,key=hours.get); peak=max(hours,key=hours.get); tips.append({'title':'Off-peak opportunity','body':f'{low:02d}:00 has the fewest recorded session-hour blocks. Test a clearly advertised weekday offer during opening hours.'}); tips.append({'title':'Staff planning','body':f'{peak:02d}:00 has the most recorded session-hour blocks. Plan staffing and keep equipment ready.'})
    if lost: tips.append({'title':'Opt-in customer outreach','body':f'{len(lost)} consenting customers have not returned in 30 days. Consider a relevant, optional offer.'})
    if games: tips.append({'title':'Community event','body':f'{games[0]["game"]} is the most recorded game. Consider a free-to-enter community event.'})
    if not tips: tips.append({'title':'Start collecting data','body':'Complete real sessions before drawing business conclusions.'})
    return {'tips':tips,'inactive':lost,'games':games,'model':predict(c,cid)}

def dashboard(c,u):
    cid=u['cafe_id']; ds=day_start(); t=now()
    cafe=one(c,'SELECT * FROM cafes WHERE id=?',(cid,))
    stations=rows(c,'SELECT * FROM stations WHERE cafe_id=? AND active=1 ORDER BY id',(cid,))
    sessions=rows(c,"SELECT s.*,st.name station_name,COALESCE(cu.name,s.label) customer_name FROM sessions s JOIN stations st ON st.id=s.station_id LEFT JOIN customers cu ON cu.id=s.customer_id WHERE s.cafe_id=? AND s.status='active'",(cid,))
    for s in sessions:
        s['estimate']=session_amount(s,t); s['cart']=rows(c,'SELECT * FROM cart WHERE cafe_id=? AND session_id=?',(cid,s['id']))
    recent=rows(c,"SELECT i.*,COALESCE(cu.name,'Walk-in') customer_name,COALESCE(st.name,i.kind) station_name FROM invoices i LEFT JOIN customers cu ON cu.id=i.customer_id LEFT JOIN sessions s ON s.id=i.session_id LEFT JOIN stations st ON st.id=s.station_id WHERE i.cafe_id=? ORDER BY i.id DESC LIMIT 250",(cid,))
    summary=one(c,'SELECT COALESCE(SUM(total-refunded),0) revenue,COALESCE(SUM(paid-refunded),0) received,COALESCE(SUM(cost),0) cost,COUNT(*) count FROM invoices WHERE cafe_id=? AND created>=?',(cid,ds))
    summary['expenses']=one(c,'SELECT COALESCE(SUM(amount),0) n FROM expenses WHERE cafe_id=? AND created>=?',(cid,ds))['n']
    summary['visits']=one(c,"SELECT COUNT(*) n FROM sessions WHERE cafe_id=? AND started>=? AND status<>'cancelled'",(cid,ds))['n']
    summary['bookings']=one(c,"SELECT COUNT(*) n FROM bookings WHERE cafe_id=? AND end>? AND status IN ('pending','confirmed')",(cid,t))['n']
    week=[]
    for day in range(6,-1,-1):
        st=ds-day*86400; r=one(c,'SELECT COALESCE(SUM(total-refunded),0) revenue,COALESCE(SUM(paid-refunded),0) received FROM invoices WHERE cafe_id=? AND created>=? AND created<?',(cid,st,st+86400)); week.append({'day':datetime.fromtimestamp(st,IST).strftime('%a'),'date':datetime.fromtimestamp(st,IST).date().isoformat(),**r})
    customers=rows(c,"SELECT cu.*, (SELECT COUNT(*) FROM sessions s WHERE s.customer_id=cu.id AND s.cafe_id=cu.cafe_id AND s.status='closed') visits,(SELECT MAX(started) FROM sessions s WHERE s.customer_id=cu.id AND s.cafe_id=cu.cafe_id AND s.status='closed') last_visit,(SELECT COALESCE(SUM(total-refunded),0) FROM invoices i WHERE i.customer_id=cu.id AND i.cafe_id=cu.cafe_id) spent FROM customers cu WHERE cafe_id=? AND active=1 ORDER BY id DESC",(cid,))
    passes=rows(c,'SELECT p.*,cu.name customer_name,pk.name package_name FROM passes p JOIN customers cu ON cu.id=p.customer_id JOIN packages pk ON pk.id=p.package_id WHERE p.cafe_id=? ORDER BY p.id DESC',(cid,))
    bookings=rows(c,'SELECT b.*,s.name station_name FROM bookings b JOIN stations s ON s.id=b.station_id WHERE b.cafe_id=? ORDER BY b.start DESC LIMIT 250',(cid,))
    payload={'cafe':cafe,'user':{'id':u['id'],'username':u['username'],'role':u['role']},'server_time':t,'stations':stations,'sessions':sessions,'summary':summary,'week':week,'customers':customers,'bookings':bookings,'invoices':recent,'passes':passes}
    for key,table in [('products','products'),('packages','packages'),('expenses','expenses'),('offers','offers'),('tournaments','tournaments'),('entrants','entrants'),('matches','matches'),('queue','queue'),('maintenance','maintenance')]: payload[key]=rows(c,f'SELECT * FROM {table} WHERE cafe_id=? ORDER BY id DESC LIMIT 500',(cid,))
    payload['shifts']=rows(c,'SELECT sh.*,u.username FROM shifts sh JOIN users u ON u.id=sh.user_id WHERE sh.cafe_id=? ORDER BY sh.id DESC LIMIT 100',(cid,))
    if u['role']=='owner':
        payload['staff']=rows(c,"SELECT id,username,role,active FROM users WHERE cafe_id=?",(cid,)); payload['audit']=rows(c,'SELECT a.*,u.username FROM audit a LEFT JOIN users u ON u.id=a.user_id WHERE a.cafe_id=? ORDER BY a.id DESC LIMIT 100',(cid,))
    else:
        payload['expenses']=[]; payload['audit']=[]; payload['staff']=[]
    return payload

def public_data(c,slug):
    cafe=one(c,'SELECT id,name,slug,accent,address,language FROM cafes WHERE slug=? AND active=1',(slug,)); require(cafe,'Café not found',404); cid=cafe['id']; t=now()
    stations=rows(c,"SELECT st.id,st.name,st.kind,st.rate,st.mode,st.maintenance,s.due,CASE WHEN s.id IS NULL THEN 0 ELSE 1 END busy FROM stations st LEFT JOIN sessions s ON s.station_id=st.id AND s.status='active' WHERE st.cafe_id=? AND st.active=1 ORDER BY st.id",(cid,))
    return {'cafe':cafe,'stations':stations,'server_time':t,'offers':rows(c,'SELECT id,title,description,percent,from_hour,to_hour FROM offers WHERE cafe_id=? AND active=1',(cid,)),'packages':rows(c,'SELECT name,minutes,price,days FROM packages WHERE cafe_id=? AND active=1',(cid,)),'tournaments':rows(c,'SELECT * FROM tournaments WHERE cafe_id=? ORDER BY id DESC LIMIT 30',(cid,)),'matches':rows(c,'SELECT round,slot,a,b,sa,sb,winner,tournament_id FROM matches WHERE cafe_id=? ORDER BY round,slot',(cid,)),'rankings':rows(c,'SELECT winner name,COUNT(*) wins FROM matches WHERE cafe_id=? AND winner IS NOT NULL AND b<>\'BYE\' GROUP BY winner ORDER BY wins DESC LIMIT 10',(cid,)),'queue_count':one(c,"SELECT COUNT(*) n FROM queue WHERE cafe_id=? AND status='waiting'",(cid,))['n']}

def create_booking(c,cid,d,public=False):
    st=integer(d,'station_id',1); s=obj(c,'stations',cid,st); require(s['active'] and not s['maintenance'],'Station unavailable'); start=integer(d,'start',now()-60,now()+90*86400); end=integer(d,'end',start+900,start+8*3600)
    require(not clash(c,cid,st,start,end),'That time overlaps a confirmed reservation',409)
    live=one(c,"SELECT due FROM sessions WHERE station_id=? AND status='active'",(st,)); require(not live or (live['due'] is not None and start>=live['due']),'Station currently has a conflicting session',409)
    cu=None if public else d.get('customer_id');
    if cu is not None: obj(c,'customers',cid,cu)
    if public: require(one(c,"SELECT COUNT(*) n FROM bookings WHERE cafe_id=? AND created>? AND status='pending'",(cid,now()-3600))['n']<60,'Too many pending requests; please ask reception',429)
    return insert(c,'bookings',cafe_id=cid,station_id=st,customer_id=cu,name=nonempty(d,'name',70),start=start,end=end,status='pending' if public else 'confirmed',created=now())

def action(c,u,a,d):
    if a=='password':
        require(verify(password(d,'old_password'),u['password']),'Current password incorrect',403); c.execute('UPDATE users SET password=? WHERE id=?',(pwd_hash(strong_password(d)),u['id'])); c.execute('DELETE FROM auth WHERE user_id=?',(u['id'],)); return {'logout':True}
    if u['role']=='admin':
        if a=='cafe_create':
            slug=nonempty(d,'slug',50).lower(); require(re.fullmatch('[a-z0-9-]+',slug),'Slug must contain letters, digits or hyphens'); cid=insert(c,'cafes',name=nonempty(d,'name'),slug=slug,address=string(d,'address',200,''),license_until=string(d,'license_until',10,'')); insert(c,'users',cafe_id=cid,username=username(d),password=pwd_hash(strong_password(d)),role='owner'); audit(c,u,a,slug,cid); return {'id':cid}
        if a=='cafe_status':
            cid=integer(d,'id',1); require(one(c,'SELECT id FROM cafes WHERE id=?',(cid,)),'Café not found',404); c.execute('UPDATE cafes SET active=?,license_until=? WHERE id=?',(integer(d,'active',0,1),string(d,'license_until',10,''),cid)); audit(c,u,a,cid,cid); return {}
        raise Error('Unknown administrator action',404)
    cafe_user(u); cid=u['cafe_id']; t=now(); result={}
    if a=='station_save':
        owner(u); fields=dict(name=nonempty(d,'name'),kind=nonempty(d,'kind',40),rate=integer(d,'rate',0,10000000),mode=choice(d,'mode',('hour','frame','match')),extra_rate=integer(d,'extra_rate',0,10000000,0))
        if d.get('id'):
            s=obj(c,'stations',cid,d['id']); require(not one(c,"SELECT id FROM sessions WHERE station_id=? AND status='active'",(s['id'],)),'End active session before editing rates'); c.execute('UPDATE stations SET name=?,kind=?,rate=?,mode=?,extra_rate=? WHERE id=?',(*fields.values(),s['id']))
        else: result['id']=insert(c,'stations',cafe_id=cid,**fields)
    elif a=='station_status':
        owner(u); s=obj(c,'stations',cid,integer(d,'id',1)); require(not one(c,"SELECT id FROM sessions WHERE station_id=? AND status='active'",(s['id'],)),'End active session first'); c.execute('UPDATE stations SET maintenance=?,active=? WHERE id=?',(integer(d,'maintenance',0,1),integer(d,'active',0,1,1),s['id']))
    elif a=='customer_save':
        fields=dict(name=nonempty(d,'name',70),contact=string(d,'contact',60,''),consent=integer(d,'consent',0,1,0))
        if d.get('id'):
            cu=obj(c,'customers',cid,d['id']); c.execute('UPDATE customers SET name=?,contact=?,consent=? WHERE id=?',(*fields.values(),cu['id']))
        else: result['id']=insert(c,'customers',cafe_id=cid,created=t,**fields)
    elif a=='customer_anonymize':
        owner(u); cu=obj(c,'customers',cid,integer(d,'id',1)); c.execute("UPDATE customers SET name='Removed customer',contact='',consent=0,active=0 WHERE id=?",(cu['id'],)); c.execute("UPDATE bookings SET name='Removed customer' WHERE cafe_id=? AND customer_id=?",(cid,cu['id']))
    elif a=='session_start':
        st=available(c,cid,integer(d,'station_id',1)); duration=integer(d,'minutes',0,480,60); players=integer(d,'players',1,12,1); units=integer(d,'units',1,100,1); cu=d.get('customer_id'); label=string(d,'label',70,'Walk-in'); game=string(d,'game',70,''); booking_id=d.get('booking_id'); booking=None
        if cu is not None: require(obj(c,'customers',cid,cu)['active'],'Customer inactive')
        if booking_id:
            booking=obj(c,'bookings',cid,booking_id); require(booking['station_id']==st['id'] and booking['status']=='confirmed','Invalid booking'); require(booking['start']-900<=t<booking['end'],'Booking is not due'); duration=min(480,max(1,math.ceil((booking['end']-t)/60))); cu=booking['customer_id']; label=booking['name']
        due=t+duration*60 if duration else None; require(not clash(c,cid,st['id'],t,due or t+90*86400,booking_id or 0),'Session conflicts with a future confirmed booking; choose a shorter duration',409)
        rate=st['rate']+st['extra_rate']*max(0,players-1)
        offer_id=d.get('offer_id')
        if offer_id:
            o=obj(c,'offers',cid,offer_id); h=datetime.fromtimestamp(t,IST).hour; require(o['active'] and o['from_hour']<=h<o['to_hour'] and st['mode']=='hour','Offer unavailable'); rate=(rate*(100-o['percent'])+50)//100
        result['id']=insert(c,'sessions',cafe_id=cid,station_id=st['id'],customer_id=cu,label=label,game=game,started=t,due=due,rate=rate,mode=st['mode'],players=players,units=units)
        if booking: c.execute("UPDATE bookings SET status='completed' WHERE id=?",(booking['id'],))
    elif a in ('session_extend','session_units','session_transfer','session_cancel','cart_add','cart_remove','checkout'):
        s=obj(c,'sessions',cid,integer(d,'session_id',1)); require(s['status']=='active','Session already ended',409)
        if a=='session_extend':
            require(s['due'] is not None,'Open session has no fixed end'); end=max(t,s['due'])+integer(d,'minutes',1,480)*60; require(not clash(c,cid,s['station_id'],t,end),'Extension conflicts with booking',409); c.execute('UPDATE sessions SET due=? WHERE id=?',(end,s['id']))
        elif a=='session_units': require(s['mode']!='hour','Hourly sessions use elapsed time'); c.execute('UPDATE sessions SET units=? WHERE id=?',(integer(d,'units',1,100),s['id']))
        elif a=='session_transfer':
            st=available(c,cid,integer(d,'station_id',1)); require(st['mode']==s['mode'],'Transfer requires same billing mode'); require(not clash(c,cid,st['id'],t,s['due'] or t+90*86400),'Transfer conflicts with booking'); c.execute('UPDATE sessions SET station_id=? WHERE id=?',(st['id'],s['id']))
        elif a=='session_cancel':
            owner(u)
            for line in rows(c,'SELECT * FROM cart WHERE session_id=?',(s['id'],)): c.execute('UPDATE products SET stock=stock+? WHERE id=?',(line['qty'],line['product_id']))
            c.execute('DELETE FROM cart WHERE session_id=?',(s['id'],)); c.execute("UPDATE sessions SET status='cancelled',ended=? WHERE id=?",(t,s['id']))
        elif a=='cart_add':
            p=obj(c,'products',cid,integer(d,'product_id',1)); qty=integer(d,'qty',1,100); require(p['active'] and p['stock']>=qty,'Insufficient stock'); c.execute('UPDATE products SET stock=stock-? WHERE id=?',(qty,p['id'])); insert(c,'cart',cafe_id=cid,session_id=s['id'],product_id=p['id'],name=p['name'],qty=qty,price=p['price'],cost=p['cost'])
        elif a=='cart_remove':
            line=obj(c,'cart',cid,integer(d,'line_id',1)); require(line['session_id']==s['id'],'Wrong session'); c.execute('UPDATE products SET stock=stock+? WHERE id=?',(line['qty'],line['product_id'])); c.execute('DELETE FROM cart WHERE id=?',(line['id'],))
        else:
            game=session_amount(s,t); cart=one(c,'SELECT COALESCE(SUM(qty*price),0) total,COALESCE(SUM(qty*cost),0) cost FROM cart WHERE session_id=?',(s['id'],)); sub=game+cart['total']; used=0; pass_discount=0
            if d.get('pass_id'):
                p=obj(c,'passes',cid,d['pass_id']); require(s['customer_id']==p['customer_id'] and p['expires']>=t and s['mode']=='hour','Pass cannot be used'); minutes=max(1,math.ceil((t-s['started'])/60)); used=min(minutes,p['remaining']); require(used>0,'No remaining membership time'); pass_discount=min(game,(game*used)//minutes); c.execute('UPDATE passes SET remaining=remaining-? WHERE id=?',(used,p['id']))
            discount=integer(d,'discount',0,sub-pass_discount,0); require(not discount or u['role']=='owner','Manual discounts require owner approval',403); total=sub-discount-pass_discount; method=choice(d,'method',('cash','upi','card','unpaid','membership')); require(method!='membership' or total==0,'Outstanding balance must use a payment method'); paid=0 if method=='unpaid' else total; reference=string(d,'reference',100,''); require(method not in ('upi','card') or reference,'Enter verified payment reference');
            c.execute("UPDATE sessions SET status='closed',ended=?,total=? WHERE id=?",(t,total,s['id'])); result['id']=insert(c,'invoices',cafe_id=cid,session_id=s['id'],customer_id=s['customer_id'],created=t,subtotal=sub,discount=discount+pass_discount,total=total,paid=paid,method=method,reference=reference,membership_minutes=used,cost=cart['cost'])
    elif a=='booking_create': result['id']=create_booking(c,cid,d)
    elif a=='booking_status':
        b=obj(c,'bookings',cid,integer(d,'id',1)); status=choice(d,'status',('confirmed','cancelled')); require(b['status'] in ('pending','confirmed'),'Booking already finalized');
        if status=='confirmed':
            require(b['end']>t,'Booking has expired'); require(not clash(c,cid,b['station_id'],b['start'],b['end'],b['id']),'Conflicting confirmed booking',409); live=one(c,"SELECT due FROM sessions WHERE station_id=? AND status='active'",(b['station_id'],)); require(not live or (live['due'] and live['due']<=b['start']),'Conflicts with active session',409)
        c.execute('UPDATE bookings SET status=? WHERE id=?',(status,b['id']))
    elif a=='product_save':
        owner(u); fields=dict(name=nonempty(d,'name'),price=integer(d,'price',0,10000000),cost=integer(d,'cost',0,10000000),stock=integer(d,'stock',0,1000000))
        if d.get('id'): p=obj(c,'products',cid,d['id']); c.execute('UPDATE products SET name=?,price=?,cost=?,stock=? WHERE id=?',(*fields.values(),p['id']))
        else: result['id']=insert(c,'products',cafe_id=cid,**fields)
    elif a=='product_sale':
        p=obj(c,'products',cid,integer(d,'product_id',1)); qty=integer(d,'qty',1,100); require(p['active'] and p['stock']>=qty,'Insufficient stock'); method=choice(d,'method',('cash','upi','card')); ref=string(d,'reference',100,''); require(method=='cash' or ref,'Verified payment reference required'); c.execute('UPDATE products SET stock=stock-? WHERE id=?',(qty,p['id'])); total=p['price']*qty; result['id']=insert(c,'invoices',cafe_id=cid,kind='retail: '+p['name'],created=t,subtotal=total,total=total,paid=total,method=method,reference=ref,cost=p['cost']*qty)
    elif a=='payment_collect':
        i=obj(c,'invoices',cid,integer(d,'id',1)); require(i['paid']<i['total'] and not i['refunded'],'No outstanding payment'); method=choice(d,'method',('cash','upi','card')); ref=string(d,'reference',100,''); require(method=='cash' or ref,'Verified payment reference required'); c.execute('UPDATE invoices SET paid=total,method=?,reference=? WHERE id=?',(method,ref,i['id']))
    elif a=='invoice_refund':
        owner(u); i=obj(c,'invoices',cid,integer(d,'id',1)); require(i['paid']>i['refunded'],'Nothing to refund'); require(i['kind']=='session' and not i['membership_minutes'],'Membership or retail refunds need separate manual reconciliation'); amount=integer(d,'amount',1,i['paid']-i['refunded']); reason=nonempty(d,'reason',150); c.execute('UPDATE invoices SET refunded=refunded+? WHERE id=?',(amount,i['id'])); result['reason']=reason
    elif a=='package_save':
        owner(u); result['id']=insert(c,'packages',cafe_id=cid,name=nonempty(d,'name'),minutes=integer(d,'minutes',15,6000),price=integer(d,'price',1,10000000),days=integer(d,'days',1,365))
    elif a=='pass_sell':
        p=obj(c,'packages',cid,integer(d,'package_id',1)); cu=obj(c,'customers',cid,integer(d,'customer_id',1)); require(p['active'] and cu['active'],'Inactive record'); method=choice(d,'method',('cash','upi','card')); ref=string(d,'reference',100,''); require(method=='cash' or ref,'Verified payment reference required'); result['id']=insert(c,'passes',cafe_id=cid,customer_id=cu['id'],package_id=p['id'],remaining=p['minutes'],expires=t+p['days']*86400); insert(c,'invoices',cafe_id=cid,customer_id=cu['id'],kind='membership: '+p['name'],created=t,subtotal=p['price'],total=p['price'],paid=p['price'],method=method,reference=ref)
    elif a=='expense_add': owner(u); result['id']=insert(c,'expenses',cafe_id=cid,name=nonempty(d,'name'),amount=integer(d,'amount',1,100000000),created=t)
    elif a=='offer_add':
        owner(u); h=integer(d,'from_hour',0,23); end=integer(d,'to_hour',h+1,24); result['id']=insert(c,'offers',cafe_id=cid,title=nonempty(d,'title'),description=nonempty(d,'description',300),percent=integer(d,'percent',0,90),from_hour=h,to_hour=end)
    elif a=='offer_toggle':
        owner(u); o=obj(c,'offers',cid,integer(d,'id',1)); c.execute('UPDATE offers SET active=? WHERE id=?',(1-o['active'],o['id']))
    elif a=='tournament_add':
        owner(u); result['id']=insert(c,'tournaments',cafe_id=cid,name=nonempty(d,'name'),game=nonempty(d,'game'),event_date=dateval(d,'event_date'))
    elif a=='entrant_add':
        tour=obj(c,'tournaments',cid,integer(d,'tournament_id',1)); require(tour['status']=='registration','Registration closed'); require(one(c,'SELECT COUNT(*) n FROM entrants WHERE tournament_id=?',(tour['id'],))['n']<64,'Maximum 64 entrants'); alias=nonempty(d,'name',50); require(alias.upper()!='BYE','Reserved name'); result['id']=insert(c,'entrants',cafe_id=cid,tournament_id=tour['id'],name=alias)
    elif a=='tournament_start':
        owner(u); tour=obj(c,'tournaments',cid,integer(d,'tournament_id',1)); require(tour['status']=='registration','Already started'); entrants=[r['name'] for r in rows(c,'SELECT name FROM entrants WHERE tournament_id=? ORDER BY id',(tour['id'],))]; require(len(entrants)>=2,'Need at least two entrants'); size=1<<(len(entrants)-1).bit_length(); byes=size-len(entrants); require(all(n.upper()!='BYE' for n in entrants),'BYE is reserved'); pairs=[]; j=0
        for k in range(size//2):
            aa=entrants[j]; j+=1; bb='BYE' if k<byes else entrants[j]; j+=0 if k<byes else 1; pairs.append((aa,bb))
        for k,(aa,bb) in enumerate(pairs): insert(c,'matches',cafe_id=cid,tournament_id=tour['id'],round=1,slot=k,a=aa,b=bb,winner=aa if bb=='BYE' else None)
        c.execute("UPDATE tournaments SET status='active' WHERE id=?",(tour['id'],))
    elif a=='match_score':
        m=obj(c,'matches',cid,integer(d,'id',1)); require(m['winner'] is None,'Result already finalized'); sa=integer(d,'sa',0,999); sb=integer(d,'sb',0,999); require(sa!=sb,'Ties must be resolved before recording result'); c.execute('UPDATE matches SET sa=?,sb=?,winner=? WHERE id=?',(sa,sb,m['a'] if sa>sb else m['b'],m['id'])); bracket_advance(c,cid,m['tournament_id'],m['round'])
    elif a=='queue_add': result['id']=insert(c,'queue',cafe_id=cid,name=nonempty(d,'name',50),game=nonempty(d,'game',50),created=t)
    elif a=='queue_status':
        q=obj(c,'queue',cid,integer(d,'id',1)); c.execute('UPDATE queue SET status=? WHERE id=?',(choice(d,'status',('matched','cancelled')),q['id']))
    elif a=='staff_add': owner(u); result['id']=insert(c,'users',cafe_id=cid,username=username(d),password=pwd_hash(strong_password(d)),role='staff')
    elif a=='staff_toggle':
        owner(u); staff=obj(c,'users',cid,integer(d,'id',1)); require(staff['role']=='staff','Cannot disable owner'); c.execute('UPDATE users SET active=? WHERE id=?',(1-staff['active'],staff['id'])); c.execute('DELETE FROM auth WHERE user_id=?',(staff['id'],))
    elif a=='shift_toggle':
        sh=one(c,'SELECT id FROM shifts WHERE user_id=? AND end IS NULL',(u['id'],));
        if sh: c.execute('UPDATE shifts SET end=? WHERE id=?',(t,sh['id']))
        else: result['id']=insert(c,'shifts',cafe_id=cid,user_id=u['id'],start=t)
    elif a=='maintenance_add':
        owner(u); st=obj(c,'stations',cid,integer(d,'station_id',1)); result['id']=insert(c,'maintenance',cafe_id=cid,station_id=st['id'],note=nonempty(d,'note',200),due=dateval(d,'due'))
    elif a=='maintenance_done': owner(u); m=obj(c,'maintenance',cid,integer(d,'id',1)); c.execute('UPDATE maintenance SET done=1 WHERE id=?',(m['id'],))
    elif a=='settings':
        owner(u); accent=nonempty(d,'accent',7); require(re.fullmatch('#[0-9a-fA-F]{6}',accent),'Invalid color'); c.execute('UPDATE cafes SET name=?,address=?,accent=?,language=? WHERE id=?',(nonempty(d,'name'),string(d,'address',200,''),accent,choice(d,'language',('en','hi','mr')),cid))
    else: raise Error('Unknown action',404)
    audit(c,u,a,{**{k:v for k,v in d.items() if k not in ('password','old_password','contact','name','label','reference')},**result}); return result

def bracket_advance(c,cid,tid,r):
    m=rows(c,'SELECT * FROM matches WHERE tournament_id=? AND round=? ORDER BY slot',(tid,r));
    if not m or any(x['winner'] is None for x in m): return
    if len(m)==1: c.execute("UPDATE tournaments SET status='completed' WHERE id=?",(tid,)); return
    for slot in range(len(m)//2): insert(c,'matches',cafe_id=cid,tournament_id=tid,round=r+1,slot=slot,a=m[slot*2]['winner'],b=m[slot*2+1]['winner'])

class BoundedServer(ThreadingHTTPServer):
    daemon_threads=True
    request_queue_size=64
    def __init__(self,*args):
        self.slots=threading.BoundedSemaphore(32); self.attempts={}; self.throttle_lock=threading.Lock()
        super().__init__(*args)
    def process_request(self,request,address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request); return
        try: super().process_request(request,address)
        except BaseException: self.slots.release(); raise
    def process_request_thread(self,request,address):
        try: super().process_request_thread(request,address)
        finally: self.slots.release()

class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(15); super().setup()
    def client_key(self):
        # Cloud mode only behind the bundled private Caddy network. Caddy overwrites this header.
        if CLOUD and not RAILWAY:
            try: return str(ipaddress.ip_address(self.headers.get('X-Arena-Client-IP','')))
            except ValueError: pass
        return self.client_address[0]

    server_version='ArenaOS/1.0'
    def log_message(self,fmt,*args): print(f'[{datetime.now(IST):%H:%M:%S}] {self.command} {urlparse(self.path).path.split("?")[0]} {args[1] if len(args)>1 else ""}',flush=True)
    def send(self,body,status=200,ctype='application/json; charset=utf-8',headers=None):
        if not isinstance(body,bytes): body=json.dumps(body,ensure_ascii=False).encode()
        self.send_response(status); self.send_header('Content-Type',ctype); self.send_header('Content-Length',str(len(body))); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Referrer-Policy','no-referrer'); self.send_header('X-Frame-Options','DENY'); self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        for k,v in (headers or {}).items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(body)
    def get_user(self,c):
        token=next((part.strip()[6:] for part in self.headers.get('Cookie','').split(';') if part.strip().startswith('arena=')),None); require(token,'Sign in required',401)
        u=one(c,'SELECT u.*,a.csrf FROM auth a JOIN users u ON u.id=a.user_id WHERE a.token=? AND a.expires>? AND u.active=1',(hashlib.sha256(token.encode()).hexdigest(),now())); require(u,'Sign in required',401)
        if u['cafe_id']: require(one(c,'SELECT active FROM cafes WHERE id=? AND active=1',(u['cafe_id'],)),'Café account inactive',403)
        return u
    def json_body(self):
        require(self.headers.get('Content-Type','').split(';')[0]=='application/json','JSON required',415); size=int(self.headers.get('Content-Length','0')); require(0<size<=65536,'Invalid request size',413); d=json.loads(self.rfile.read(size)); require(isinstance(d,dict),'Expected object'); return d
    def check_origin(self):
        origin=self.headers.get('Origin'); require(origin==PUBLIC_ORIGIN if CLOUD else (not origin or urlparse(origin).netloc==self.headers.get('Host')),'Cross-origin request denied',403); require(self.headers.get('Sec-Fetch-Site')!='cross-site','Cross-site request denied',403)
    def cookie(self,token='',age=0): return f'arena={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={age}'+('; Secure' if COOKIE_SECURE else '')
    def do_GET(self): self.handle_request(False)
    def do_POST(self): self.handle_request(True)
    def handle_request(self,post):
        try:
            path=urlparse(self.path).path; query=parse_qs(urlparse(self.path).query)
            if not post and path=='/api/health':
                with closing(connect()) as health: health.execute('SELECT 1').fetchone()
                self.send({'ok':True}); return
            if CLOUD and post and path=='/api/login':
                throttle(self.server,('login-ip',self.client_key()),12)
            if CLOUD and post and path.startswith('/api/public/'):
                throttle(self.server,('public-ip',self.client_key()),12)
            if not post and not path.startswith('/api/'):
                files={'/':'index.html','/portal':'index.html','/tv':'index.html','/app.js':'app.js','/style.css':'style.css','/manifest.webmanifest':'manifest.webmanifest','/icon.svg':'icon.svg','/icon-180.png':'icon-180.png','/icon-192.png':'icon-192.png','/icon-512.png':'icon-512.png','/sw.js':'sw.js','/offline.html':'offline.html'}; name=files.get(path); require(name,'Not found',404); types={'.html':'text/html; charset=utf-8','.js':'application/javascript; charset=utf-8','.css':'text/css; charset=utf-8','.svg':'image/svg+xml','.png':'image/png','.webmanifest':'application/manifest+json'}; f=ROOT/'static'/name; self.send(f.read_bytes(),ctype=types[f.suffix]); return
            with closing(connect()) as c, c:
                if post:
                    self.check_origin(); d=self.json_body()
                    if path=='/api/login':
                        if CLOUD: throttle(self.server,('login-account',string(d,'username',60,'').lower()),12)
                        else: throttle(self.server,('login-ip',self.client_key()),12)
                    c.execute('BEGIN IMMEDIATE')
                    if path=='/api/login':
                        # Small local deployment: process-wide per-address throttle, no password logging.
                        # Throttling is performed before obtaining the write lock.
                        u=one(c,'SELECT * FROM users WHERE username=? AND active=1',(string(d,'username',60,'').lower(),)); require(u and verify(password(d),u['password']),'Invalid username or password',401); token=secrets.token_urlsafe(32); csrf=secrets.token_urlsafe(24); c.execute('DELETE FROM auth WHERE expires<?',(now(),)); insert(c,'auth',token=hashlib.sha256(token.encode()).hexdigest(),user_id=u['id'],expires=now()+43200,csrf=csrf); c.commit(); self.send({'ok':True,'csrf':csrf},headers={'Set-Cookie':self.cookie(token,43200)}); return
                    if path.startswith('/api/public/'):
                        require(self.server.public_enabled,'Public requests disabled on this installation',403); slug=string(d,'slug',50); p=public_data(c,slug); cid=p['cafe']['id']; a=path.split('/')[-1]
                        if a=='booking': result={'id':create_booking(c,cid,d,True)}
                        elif a=='entrant':
                            tour=obj(c,'tournaments',cid,integer(d,'tournament_id',1)); require(tour['status']=='registration','Registration closed'); require(one(c,'SELECT COUNT(*) n FROM entrants WHERE tournament_id=?',(tour['id'],))['n']<64,'Registration full'); alias=nonempty(d,'name',50); require(alias.upper()!='BYE','Reserved name'); result={'id':insert(c,'entrants',cafe_id=cid,tournament_id=tour['id'],name=alias)}
                        elif a=='queue':
                            require(one(c,"SELECT COUNT(*) n FROM queue WHERE cafe_id=? AND status='waiting'",(cid,))['n']<100,'Queue full'); result={'id':insert(c,'queue',cafe_id=cid,name=nonempty(d,'name',50),game=nonempty(d,'game',50),created=now())}
                        else: raise Error('Not found',404)
                        c.commit(); self.send({'ok':True,**result}); return
                    u=self.get_user(c); require(hmac.compare_digest(self.headers.get('X-CSRF-Token',''),u['csrf']),'Invalid security token',403)
                    if path=='/api/logout': c.execute('DELETE FROM auth WHERE csrf=?',(u['csrf'],)); c.commit(); self.send({'ok':True},headers={'Set-Cookie':self.cookie()}); return
                    require(path=='/api/action','Not found',404); result=action(c,u,nonempty(d,'action',60),d); c.commit(); self.send({'ok':True,**result}); return
                if path=='/api/public': self.send(public_data(c,query.get('cafe',['nexus'])[0])); return
                if path=='/api/config': self.send({'demo':self.server.demo,'public_enabled':self.server.public_enabled,'cloud':CLOUD}); return
                u=self.get_user(c)
                if path=='/api/me': self.send({'csrf':u['csrf'],'role':u['role'],'username':u['username']}); return
                if path=='/api/admin':
                    require(u['role']=='admin','Administrator required',403); self.send({'cafes':rows(c,"SELECT c.*,(SELECT username FROM users WHERE cafe_id=c.id AND role='owner' LIMIT 1) owner FROM cafes c ORDER BY c.id DESC"),'user':{'username':u['username'],'role':u['role']}}); return
                cafe_user(u); cid=u['cafe_id']
                if path=='/api/dashboard': self.send(dashboard(c,u)); return
                if path=='/api/insights': owner(u); self.send(insights(c,cid)); return
                if path=='/api/report':
                    owner(u); start=query.get('start',[(datetime.now(IST).date()-timedelta(days=30)).isoformat()])[0]; end=query.get('end',[today()])[0]; st=int(datetime.fromisoformat(start).replace(tzinfo=IST).timestamp()); en=int(datetime.fromisoformat(end).replace(tzinfo=IST).timestamp())+86400; require(0<en-st<=366*86400,'Choose a range up to 366 days'); data=rows(c,'SELECT id,kind,created,subtotal,discount,total,paid,method,refunded,cost FROM invoices WHERE cafe_id=? AND created>=? AND created<? ORDER BY id',(cid,st,en)); out=io.StringIO(); w=csv.writer(out); w.writerow(['Invoice','Type','Date IST','Subtotal INR','Discount INR','Total INR','Paid INR','Method','Refund INR','Item cost INR']);
                    for i in data:
                        kind=i['kind']; kind="'"+kind if kind.startswith(('=','+','-','@')) else kind; w.writerow([i['id'],kind,datetime.fromtimestamp(i['created'],IST).isoformat(),i['subtotal']/100,i['discount']/100,i['total']/100,i['paid']/100,i['method'],i['refunded']/100,i['cost']/100])
                    self.send(out.getvalue().encode('utf-8-sig'),ctype='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename="arena-report.csv"'}); return
                if path=='/api/receipt':
                    i=obj(c,'invoices',cid,int(query.get('id',['0'])[0])); i['cart']=rows(c,'SELECT name,qty,price FROM cart WHERE session_id=?',(i['session_id'],)); i['cafe']=one(c,'SELECT name,address FROM cafes WHERE id=?',(cid,)); self.send(i); return
                raise Error('Not found',404)
        except Error as e: self.send({'error':str(e)},e.status)
        except sqlite3.IntegrityError: self.send({'error':'Duplicate or conflicting record. Refresh and try again.'},409)
        except (ValueError,TypeError,KeyError,OverflowError): self.send({'error':'Invalid request values'},400)
        except BrokenPipeError: pass
        except Exception as e: print('Server error:',repr(e),flush=True); self.send({'error':'Internal server error; check server console'},500)

def main():
    p=argparse.ArgumentParser(); p.add_argument('--demo',action='store_true'); p.add_argument('--host',default='127.0.0.1'); p.add_argument('--port',type=int,default=8765); p.add_argument('--disable-public',action='store_true'); p.add_argument('--open',action='store_true'); p.add_argument('--backup',type=Path); args=p.parse_args(); cloud_config();
    if CLOUD and args.demo: p.error('Demo mode forbidden in cloud deployment')
    railway_permissions()
    init(args.demo)
    if args.backup:
        require(args.backup.resolve()!=DB.resolve(),'Choose a separate backup file'); args.backup.parent.mkdir(parents=True,exist_ok=True)
        with closing(connect()) as src, closing(sqlite3.connect(args.backup)) as dest: src.backup(dest)
        print('Backup:',args.backup); return
    srv=BoundedServer((args.host,args.port),Handler); srv.demo=args.demo; srv.public_enabled=not args.disable_public and (not CLOUD or os.getenv('ARENA_PUBLIC_REQUESTS')=='1')
    print(f'Arena OS running: http://{args.host}:{args.port}',flush=True); print('Keep this terminal open. Press Ctrl+C to stop.',flush=True)
    if args.host!='127.0.0.1' and not CLOUD: print('WARNING: LAN mode uses plain HTTP; only use a trusted private network. Never forward this port to the internet.',flush=True)
    if args.open: threading.Timer(.5,lambda:webbrowser.open(f'http://127.0.0.1:{args.port}/')).start()
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
    finally: srv.server_close()
if __name__=='__main__': main()

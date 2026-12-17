import json, os, re, time, threading, struct, zlib
from datetime import datetime, date, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, urlencode, quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
from math import isfinite
UTC=timezone.utc
ROOT=Path(__file__).parent
GAMMA='https://gamma-api.polymarket.com/events/slug/'
CLOB_BOOKS='https://clob.polymarket.com/books'
AWC='https://aviationweather.gov/api/data/metar'
FORECAST='https://api.open-meteo.com/v1/forecast'
STATIONS={'EGLC':('Europe/London',51.5053,0.0553),'EGLL':('Europe/London',51.4700,-0.4543),'EHAM':('Europe/Amsterdam',52.3086,4.7639),'LFPG':('Europe/Paris',49.0097,2.5479),'EDDB':('Europe/Berlin',52.3667,13.5033),'KJFK':('America/New_York',40.6413,-73.7781),'KLGA':('America/New_York',40.7769,-73.8740),'KORD':('America/Chicago',41.9742,-87.9073),'KLAX':('America/Los_Angeles',33.9416,-118.4085)}
MONTHS='january february march april may june july august september october november december'.split()
def get(url,params=None):
    if params: url+='?'+urlencode(params)
    with urlopen(Request(url,headers={'User-Agent':'WeatherResearchScanner/1.0','Accept':'application/json'}),timeout=12) as r:
        data=r.read(4000000)
        return json.loads(data) if data else []
def slug_of(s):
    s=s.strip()
    if '://' in s:
        u=urlsplit(s)
        if u.hostname not in ('polymarket.com','www.polymarket.com') or not u.path.startswith('/event/'): raise ValueError('Wklej adres wydarzenia Polymarket /event/...')
        s=u.path.split('/')[2]
    if len(s)>160 or not re.fullmatch(r'[a-z0-9-]+',s): raise ValueError('Nieprawidłowy adres wydarzenia.')
    return s
def event_day(slug):
    m=re.search(r'-on-([a-z]+)-(\d{1,2})-(\d{4})(?:-|$)',slug)
    if not m or m[1] not in MONTHS: raise ValueError('Nie rozpoznano daty w adresie wydarzenia.')
    return date(int(m[3]),MONTHS.index(m[1])+1,int(m[2]))
def urls(text):
    return [x.rstrip('.,);') for x in re.findall(r'https?://[^\s<>"\]]+',text)]
def official_source(event, market):
    source=market.get('resolutionSource') or event.get('resolutionSource') or ''
    rules=market.get('description') or event.get('description') or ''
    for link in urls(source) or urls(rules):
        u=urlsplit(link)
        if u.hostname in ('aviationweather.gov','www.aviationweather.gov') and u.path=='/api/data/metar':
            ids=parse_qs(u.query).get('ids',[''])[0].upper()
            if re.fullmatch(r'[A-Z][A-Z0-9]{3}',ids): return link,ids,rules
    return source or 'Nie rozpoznano',None,rules
def as_list(v):
    return json.loads(v) if isinstance(v,str) else (v or [])
def number(v):
    try:
        n=float(v); return n if isfinite(n) else None
    except (ValueError,TypeError): return None
def valid_price(v):
    n=number(v)
    return n if n is not None and 0<=n<=1 else None
def market_sides(m):
    # Gamma's parallel outcome, price, and token-ID arrays; never infer NO from YES.
    try: outcomes=as_list(m.get('outcomes'))
    except (ValueError,TypeError): outcomes=[]
    if not isinstance(outcomes,list): outcomes=[]
    try: prices=as_list(m.get('outcomePrices'))
    except (ValueError,TypeError): prices=[]
    try: tokens=as_list(m.get('clobTokenIds'))
    except (ValueError,TypeError): tokens=[]
    out={}
    for side in ('yes','no'):
        indices=[i for i,v in enumerate(outcomes) if isinstance(v,str) and v.strip().lower()==side]
        i=indices[0] if len(indices)==1 else None
        p=valid_price(prices[i]) if i is not None and isinstance(prices,list) and i<len(prices) else None
        token=str(tokens[i]) if i is not None and isinstance(tokens,list) and i<len(tokens) else ''
        out[side]=(p,token if re.fullmatch(r'[0-9]{1,78}',token) else None)
    if out['yes'][1] and out['yes'][1]==out['no'][1]:
        out={side:(price,None) for side,(price,token) in out.items()}
    return out
def fetch_books(ids):
    payload=json.dumps([{'token_id':token} for token in ids]).encode()
    req=Request(CLOB_BOOKS,data=payload,headers={'User-Agent':'WeatherResearchScanner/1.5','Accept':'application/json','Content-Type':'application/json'},method='POST')
    with urlopen(req,timeout=10) as r:
        return json.loads(r.read(4000000))
def book_map(markets,sides,books_fetch):
    ids=set()
    for m,side_map in zip(markets,sides):
        if not m.get('closed') and m.get('acceptingOrders') is not False and m.get('enableOrderBook') is not False:
            ids.update(token for _,token in side_map.values() if token)
    ids=sorted(ids); books={}; failed=False
    for i in range(0,len(ids),40):
        chunk=ids[i:i+40]
        try:
            response=books_fetch(chunk)
            if not isinstance(response,list): raise ValueError('invalid books response')
            for book in response:
                if isinstance(book,dict) and str(book.get('asset_id')) in chunk: books[str(book['asset_id'])]=book
        except Exception as exc:
            failed=True
            print(f'CLOB quote read failed: {type(exc).__name__}',flush=True)
    return books,failed
def top_price(book,key):
    if not isinstance(book,dict) or not isinstance(book.get(key),list): return None
    vals=[]
    for level in book[key]:
        if not isinstance(level,dict): continue
        p=valid_price(level.get('price')); size=number(level.get('size'))
        if p is not None and size is not None and size>0: vals.append(p)
    return (max(vals) if key=='bids' else min(vals)) if vals else None
def observed(rows,station,day,tz,now):
    by_time={}; warnings=[]
    for r in rows:
        if r.get('icaoId')!=station: continue
        try:
            stamp=r.get('obsTime')
            t=datetime.fromtimestamp(float(stamp),UTC) if stamp is not None else datetime.fromisoformat(r['reportTime'].replace('Z','+00:00'))
            if t.tzinfo is None: raise ValueError('no timezone')
            t=t.astimezone(tz); temp=number(r.get('temp'))
            if t.date()!=day or t>now or temp is None: continue
            if t in by_time and by_time[t]['temp']!=temp: warnings.append('Sprzeczne raporty dla '+t.isoformat())
            by_time[t]={'time':t.isoformat(),'temp':temp,'raw':r.get('rawOb','')}
        except (ValueError,TypeError,KeyError,OverflowError): warnings.append('Pominięto nieczytelny raport')
    data=[by_time[k] for k in sorted(by_time)]
    if not data: warnings.append('Brak odczytów dla tej doby')
    elif now.astimezone(tz).date()==day and (now-datetime.fromisoformat(data[-1]['time'])).total_seconds()>7200: warnings.append('Ostatni odczyt ma ponad 2 godziny')
    return data,warnings
def scan(event,day,now,fetch=get,books_fetch=fetch_books):
    results=[]; cache={}
    markets=event.get('markets',[])[:60]; side_maps=[market_sides(m) for m in markets]
    books,books_failed=book_map(markets,side_maps,books_fetch)
    books_retrieved=datetime.now(UTC).isoformat()
    for m,sides in zip(markets,side_maps):
        source,station,rules=official_source(event,m)
        row={'market':m.get('groupItemTitle') or m.get('question','?'),'source':source,'station':station,'rules':rules,'yes_reference':None,'best_ask_reported':number(m.get('bestAsk')),'best_bid_reported':number(m.get('bestBid')),'closed':m.get('closed'),'observations':[],'warnings':[],'forecast_max':None,'max_observed':None,'latest':None}
        active=not m.get('closed') and m.get('acceptingOrders') is not False and m.get('enableOrderBook') is not False
        for side,(price,token) in sides.items():
            row[side+'_reference']=price
            book=books.get(token) if active else None
            row[side+'_bid']=top_price(book,'bids')
            row[side+'_ask']=top_price(book,'asks')
            row[side+'_book_available']=book is not None
            row[side+'_book_timestamp']=book.get('timestamp') if book else None
        row['quotes_retrieved_utc']=books_retrieved if active and any(row[side+'_book_available'] for side in sides) else None
        row['quotes_status']='closed' if not active else 'partial' if not all(row[side+'_book_available'] for side in sides) else 'available'
        if active and books_failed and row['quotes_status']!='available': row['warnings'].append('CLOB: nie udało się pobrać wszystkich ofert.')
        if station not in STATIONS:
            row['warnings'].append('Źródło lub strefa stacji nieobsługiwana. Sprawdź zasady ręcznie.'); results.append(row); continue
        tzname,lat,lon=STATIONS[station]; tz=ZoneInfo(tzname); row['timezone']=tzname
        if station not in cache:
            obs=[]; warnings=[]; forecast=None
            if day<=now.astimezone(tz).date():
                try:
                    start=datetime.combine(day,datetime.min.time(),tzinfo=tz)
                    hours=max(1,int((now-start).total_seconds()/3600)+2)
                    if hours>96: warnings.append('Doba poza 96h oknem NOAA; brak pełnej historii.')
                    else: obs,warnings=observed(fetch(AWC,{'ids':station,'format':'json','hours':hours}),station,day,tz,now)
                except Exception: warnings.append('NOAA: nie udało się pobrać danych.')
            else: warnings.append('Doba jeszcze się nie rozpoczęła')
            delta=(day-now.astimezone(tz).date()).days
            if 0<=delta<=15:
                try:
                    f=fetch(FORECAST,{'latitude':lat,'longitude':lon,'timezone':tzname,'forecast_days':max(1,delta+1),'hourly':'temperature_2m','temperature_unit':'celsius'})
                    future=[]
                    for t,v in zip(f['hourly']['time'],f['hourly']['temperature_2m']):
                        dt=datetime.fromisoformat(t).replace(tzinfo=tz)
                        if dt.date()==day and dt>=now and number(v) is not None: future.append(float(v))
                    forecast=max(future) if future else None
                    if forecast is None: warnings.append('Open-Meteo: brak prognozowanych godzin w pozostałej części doby.')
                except Exception as exc:
                    import sys
                    status=getattr(exc,'code',None)
                    detail=f'HTTP {status}' if isinstance(status,int) else type(exc).__name__
                    print(f'Open-Meteo forecast {station} {day}: {detail}: {exc}',file=sys.stderr,flush=True)
                    warnings.append(f'Open-Meteo: nie udało się pobrać prognozy ({detail}).')
            else:
                warnings.append('Open-Meteo: data poza zakresem prognozy bieżącej.')
            cache[station]=(obs,warnings,forecast)
        obs,warnings,forecast=cache[station]
        row['observations']=obs; row['warnings']+=warnings; row['forecast_max']=forecast
        if obs: row['max_observed']=max(x['temp'] for x in obs); row['latest']=obs[-1]
        row['warnings'].append('Sprawdź reguły, korekty, dokładność i kompletność. Brak automatycznej decyzji rozliczeniowej.')
        results.append(row)
    return {'event':event.get('title'),'slug':event.get('slug'),'day':day.isoformat(),'retrieved_utc':now.isoformat(),'rows':results}
def demo():
    now=datetime(2026,12,16,2,46,tzinfo=UTC)
    event={'title':'Londyn – przykład fikcyjny','slug':'demo','markets':[{'groupItemTitle':f'{t}°C','resolutionSource':AWC+'?ids=EGLC&format=raw','description':'Fikcyjne reguły demonstracyjne.','outcomes':['Yes','No'],'outcomePrices':[p,1-p],'clobTokenIds':[str(t*2),str(t*2+1)]} for t,p in [(12,.06),(13,.81),(14,.13)]]}
    def fake(url,params):
        if url==AWC: return [{'icaoId':'EGLC','obsTime':int(datetime(2026,12,16,h,50,tzinfo=UTC).timestamp()),'temp':v,'rawOb':'FIKCYJNY METAR'} for h,v in [(0,13),(1,12)]]
        return {'hourly':{'time':['2026-12-16T03:00','2026-12-16T12:00'],'temperature_2m':[12,13.3]}}
    def fake_books(ids):
        prices={'24':.06,'25':.94,'26':.81,'27':.19,'28':.13,'29':.87}
        return [{'asset_id':t,'timestamp':'DEMO','bids':[{'price':str(round(prices[t]-.01,2)),'size':'100'}],'asks':[{'price':str(round(prices[t]+.01,2)),'size':'80'}]} for t in ids if t in prices]
    report=scan(event,now.date(),now,fake,fake_books); report['demo']=True; return report
def png(n):
    def chunk(t,d): return struct.pack('!I',len(d))+t+d+struct.pack('!I',zlib.crc32(t+d)&0xffffffff)
    rows=[]
    for y in range(n):
        line=bytearray([0])
        for x in range(n):
            xx=x/n; yy=y/n
            lit=((xx-.5)**2+(yy-.70)**2<.14**2 or (.46<xx<.54 and .20<yy<.70))
            line.extend((117,224,206) if lit else (12,23,36))
        rows.append(line)
    return b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('!2I5B',n,n,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(b''.join(rows)))+chunk(b'IEND',b'')
MANIFEST={'id':'/','name':'Weather Scanner','short_name':'WeatherScan','lang':'pl','start_url':'/','scope':'/','display':'standalone','background_color':'#0c1724','theme_color':'#0c1724','icons':[{'src':f'/icon-{n}.png','sizes':f'{n}x{n}','type':'image/png'} for n in (192,512)]}
SW="""const C='weather-shell-v1';self.addEventListener('install',e=>e.waitUntil(caches.open(C).then(c=>c.addAll(['/','/manifest.webmanifest','/icon-192.png','/icon-512.png']))));self.addEventListener('fetch',e=>{const u=new URL(e.request.url);if(e.request.method==='GET'&&u.origin===location.origin&&!u.pathname.startsWith('/api/'))e.respondWith(fetch(e.request).catch(()=>caches.match(e.request).then(r=>r||Response.error())));});"""
ICONS={n:png(n) for n in (192,512)}
LOCK=threading.Lock(); CACHE={}; LAST=[-100]
class Handler(BaseHTTPRequestHandler):
    def send(self,body,kind,status=200):
        self.send_response(status); self.send_header('Content-Type',kind); self.send_header('Content-Length',str(len(body))); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(body)
    def js(self,obj,status=200): self.send(json.dumps(obj,ensure_ascii=False).encode(),'application/json; charset=utf-8',status)
    def do_GET(self):
        u=urlsplit(self.path)
        if u.path=='/healthz': return self.js({'ok':True})
        if u.path=='/api/demo': return self.js(demo())
        if u.path=='/api/scan':
            try:
                slug=slug_of(parse_qs(u.query).get('event',[''])[0]); day=event_day(slug)
                with LOCK:
                    now=time.monotonic(); cached=CACHE.get(slug)
                    if cached and now-cached[0]<300: return self.js(cached[1])
                    if now-LAST[0]<10: return self.js({'error':'Limit odpytywania. Spróbuj za chwilę.'},429)
                    LAST[0]=now
                    event=get(GAMMA+quote(slug)); report=scan(event,day,datetime.now(UTC)); CACHE[slug]=(now,report)
                    if len(CACHE)>100: CACHE.pop(next(iter(CACHE)))
                return self.js(report)
            except ValueError as e: return self.js({'error':str(e)},400)
            except Exception: return self.js({'error':'Nie udało się pobrać danych wydarzenia.'},502)
        if u.path=='/': return self.send((ROOT/'index.html').read_bytes(),'text/html; charset=utf-8')
        if u.path=='/manifest.webmanifest': return self.send(json.dumps(MANIFEST).encode(),'application/manifest+json')
        if u.path=='/sw.js': return self.send(SW.encode(),'application/javascript')
        for n,b in ICONS.items():
            if u.path==f'/icon-{n}.png': return self.send(b,'image/png')
        return self.js({'error':'Nie znaleziono'},404)
if __name__=='__main__': ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','8000'))),Handler).serve_forever()

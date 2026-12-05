"""Pulls Smartlead data into a local SQLite file.

Each run:
  1. email accounts (type, tags, warmup reputation)
  2. warmup stats per inbox (Smartlead keeps 7 days, we keep all of it)
  3. per-email stats for every campaign (sent time, reply time, bounce)
  4. which inbox sent each lead (message history, only for leads we have not seen)
  5. MX provider of each lead domain
"""
import os, json, time, sqlite3, threading, datetime as dt
from concurrent.futures import ThreadPoolExecutor

import requests
import dns.resolver

API = 'https://server.smartlead.ai/api/v1'
DATA_DIR = os.environ.get('DATA_DIR', './data')
os.makedirs(DATA_DIR, exist_ok=True)
DB = os.path.join(DATA_DIR, 'monitor.db')
SKIP_WORDS = [w.strip().upper() for w in os.environ.get('SKIP_CAMPAIGN_WORDS', 'TEST').split(',') if w.strip()]
HISTORY_THREADS = int(os.environ.get('HISTORY_THREADS', '5'))

SCHEMA = """
create table if not exists emails(stats_id text primary key, campaign_id int, lead_email text, seq int,
  sent_time text, reply_time text, bounced int, sender_bounce int, category text);
create index if not exists e_lead on emails(campaign_id, lead_email);
create table if not exists lead_sender(campaign_id int, lead_email text, sender text, primary key(campaign_id, lead_email));
create table if not exists lead_missing(campaign_id int, lead_email text, tries int, primary key(campaign_id, lead_email));
create table if not exists mx(domain text primary key, provider text, checked text);
create table if not exists accounts(email text primary key, id int, type text, domain text, tags text,
  warmup_rep real, daily_limit int, updated text);
create table if not exists warmup(email text, date text, sent int, spam int, primary key(email, date));
create table if not exists campaigns(id int primary key, name text, status text);
create table if not exists runs(id integer primary key autoincrement, started text, finished text, status text, note text);
"""

state = {'running': False, 'step': '', 'progress': '', 'last_error': ''}


def log(*a):
    print('collector:', *a, flush=True)
_lock = threading.Lock()
_http = requests.Session()


def db():
    c = sqlite3.connect(DB, timeout=60, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with db() as c:
        c.execute('pragma journal_mode=WAL')  # page reads never wait on the collector's writes
        c.executescript(SCHEMA)


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def get(path, **params):
    params['api_key'] = os.environ['SMARTLEAD_API_KEY']
    for i in range(8):
        try:
            r = _http.get(API + path, params=params, timeout=90)
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(3 + i * 3)
                continue
            d = r.json()
            if isinstance(d, dict) and d.get('statusCode') in (429, 500, 502, 503, 504):
                time.sleep(3 + i * 3)
                continue
            return d
        except Exception:
            time.sleep(2 + i * 2)
    return None


_res = dns.resolver.Resolver(configure=False)
_res.nameservers = ['8.8.8.8', '1.1.1.1']
_res.lifetime = 8


def mx_provider(domain):
    try:
        hosts = ' '.join(str(r.exchange).lower() for r in _res.resolve(domain, 'MX'))
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return 'No MX'
    except Exception:
        return None  # temporary failure, try again next run
    for k, v in [('mimecast', 'Mimecast'), ('barracuda', 'Barracuda'), ('pphosted', 'Proofpoint'),
                 ('ppe-hosted', 'Proofpoint'), ('outlook.com', 'Microsoft'), ('google', 'Google')]:
        if k in hosts:
            return v
    return 'Other' if hosts.strip() else 'No MX'


def pct_num(v):
    try:
        return float(str(v).replace('%', ''))
    except Exception:
        return None


def pull_accounts(c):
    state['step'] = 'inboxes'; log('inboxes')
    off, rows = 0, []
    while True:
        d = get('/email-accounts/', offset=off, limit=100)
        if not isinstance(d, list) or not d:
            break
        rows += d
        if len(d) < 100:
            break
        off += 100
    for a in rows:
        e = (a.get('from_email') or '').lower()
        if not e:
            continue
        tags = [t.get('tag_name') for t in (a.get('tags') or []) if t.get('tag_name')]
        wd = a.get('warmup_details') or {}
        c.execute('insert or replace into accounts values (?,?,?,?,?,?,?,?)',
                  (e, a.get('id'), {'GMAIL': 'Gmail', 'OUTLOOK': 'Outlook'}.get(a.get('type'), a.get('type')),
                   e.split('@')[-1], json.dumps(tags), pct_num(wd.get('warmup_reputation')),
                   a.get('message_per_day'), now()))
    c.commit()
    return rows


def pull_warmup(c, accounts):
    state['step'] = 'warmup'; log('warmup')

    def one(a):
        return a, get(f"/email-accounts/{a['id']}/warmup-stats")

    with ThreadPoolExecutor(4) as ex:
        for a, d in ex.map(one, accounts):
            if not isinstance(d, dict):
                continue
            e = (a.get('from_email') or '').lower()
            for s in d.get('stats_by_date') or []:
                c.execute('insert or replace into warmup values (?,?,?,?)',
                          (e, s.get('date'), s.get('sent_count') or 0, s.get('save_from_spam_count') or 0))
            c.commit()
    c.commit()


def pull_stats(c):
    state['step'] = 'campaign stats'; log('campaign stats')
    camps = get('/campaigns/') or []
    keep = []
    for x in camps:
        c.execute('insert or replace into campaigns values (?,?,?)', (x['id'], x.get('name'), x.get('status')))
        name = (x.get('name') or '').upper()
        if x.get('status') == 'DRAFTED' or any(w in name for w in SKIP_WORDS):
            continue
        keep.append(x)
    c.commit()
    for n, x in enumerate(keep, 1):
        state['progress'] = f"{n}/{len(keep)} {x.get('name')}"
        off = 0
        while True:
            d = get(f"/campaigns/{x['id']}/statistics", limit=500, offset=off)
            rows = (d or {}).get('data') or []
            for s in rows:
                if not s.get('sent_time'):
                    continue
                c.execute('insert or replace into emails values (?,?,?,?,?,?,?,?,?)',
                          (s['stats_id'], x['id'], (s.get('lead_email') or '').lower().strip(), s.get('sequence_number'),
                           s.get('sent_time'), s.get('reply_time'), int(bool(s.get('is_bounced'))),
                           int(bool(s.get('sender_bounce'))), s.get('lead_category')))
            c.commit()
            if len(rows) < 500:
                break
            off += 500
    return keep


def pull_senders(c):
    state['step'] = 'who sent each lead'; log('who sent each lead')
    missing = c.execute("""select distinct e.campaign_id, e.lead_email from emails e
        left join lead_sender s on s.campaign_id=e.campaign_id and s.lead_email=e.lead_email
        left join lead_missing m on m.campaign_id=e.campaign_id and m.lead_email=e.lead_email
        where s.sender is null and coalesce(m.tries,0) < 3""").fetchall()
    by_camp = {}
    for r in missing:
        by_camp.setdefault(r['campaign_id'], set()).add(r['lead_email'])
    todo = []
    for cid, emails in by_camp.items():
        off = 0
        while True:
            d = get(f'/campaigns/{cid}/leads', limit=100, offset=off)
            rows = (d or {}).get('data') or []
            for x in rows:
                le = ((x.get('lead') or {}).get('email') or '').lower().strip()
                if le in emails:
                    todo.append((cid, le, x['lead']['id']))
            if len(rows) < 100:
                break
            off += 100
    total, done = len(todo), [0]
    wlock = threading.Lock()

    def one(t):
        cid, le, lid = t
        h = get(f'/campaigns/{cid}/leads/{lid}/message-history')
        hist = h.get('history', []) if isinstance(h, dict) else (h if isinstance(h, list) else None)
        sent = [m for m in (hist or []) if m.get('type') == 'SENT' and m.get('from')]
        with wlock:
            if sent:
                c.execute('insert or replace into lead_sender values (?,?,?)', (cid, le, sent[0]['from'].lower()))
            else:
                c.execute("""insert into lead_missing values (?,?,1) on conflict(campaign_id, lead_email)
                             do update set tries=tries+1""", (cid, le))
            done[0] += 1
            if done[0] % 100 == 0:
                c.commit()
                state['progress'] = f'{done[0]}/{total}'
        time.sleep(0.25)

    with ThreadPoolExecutor(HISTORY_THREADS) as ex:
        list(ex.map(one, todo))
    c.commit()


def pull_mx(c):
    state['step'] = 'lead mail providers'; log('lead mail providers')
    doms = [r[0] for r in c.execute("""select distinct substr(lead_email, instr(lead_email,'@')+1) d from emails
        where d not in (select domain from mx)""")]
    with ThreadPoolExecutor(20) as ex:
        for d, p in zip(doms, ex.map(mx_provider, doms)):
            if p:
                c.execute('insert or replace into mx values (?,?,?)', (d, p, now()))
                c.commit()
    c.commit()


def refresh():
    if not _lock.acquire(blocking=False):
        return False
    state.update(running=True, step='starting', progress='', last_error='')
    init_db()
    c = db()
    rid = c.execute('insert into runs(started,status) values (?,?)', (now(), 'running')).lastrowid
    c.commit()
    try:
        accts = pull_accounts(c)
        pull_warmup(c, accts)
        pull_stats(c)
        pull_mx(c)
        pull_senders(c)
        c.execute('update runs set finished=?, status=? where id=?', (now(), 'ok', rid))
        c.commit()
    except Exception as e:
        state['last_error'] = repr(e)
        log('ERROR', repr(e))
        c.execute('update runs set finished=?, status=?, note=? where id=?', (now(), 'error', repr(e)[:500], rid))
        c.commit()
    finally:
        c.close()
        state.update(running=False, step='', progress='')
        _lock.release()
    return True


if __name__ == '__main__':
    init_db()
    refresh()
    print(state)

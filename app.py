import os, time, threading, datetime as dt, hmac
from functools import wraps
from flask import Flask, jsonify, request, Response, send_from_directory

import collector
from report import build, TZ, unique_leads
from ask import answer

app = Flask(__name__, static_folder='static')
PASSWORD = os.environ.get('DASHBOARD_PASSWORD', '')
REFRESH_HOUR = int(os.environ.get('REFRESH_HOUR_ET', '6'))
_cache = {'data': None, 'at': 0}
_limits = {'ask': [], 'refresh': []}


def allowed(kind, n, per):
    t = time.time()
    _limits[kind] = [x for x in _limits[kind] if t - x < per]
    if len(_limits[kind]) >= n:
        return False
    _limits[kind].append(t)
    return True


def auth(f):
    @wraps(f)
    def w(*a, **k):
        au = request.authorization
        if PASSWORD and not (au and hmac.compare_digest(au.password or '', PASSWORD)):
            return Response('Login required', 401, {'WWW-Authenticate': 'Basic realm="Deliverability"'})
        return f(*a, **k)
    return w


def data():
    if not _cache['data'] or time.time() - _cache['at'] > 300:
        _cache.update(data=build(), at=time.time())
    return _cache['data']


@app.get('/healthz')
def health():
    return 'ok'


@app.get('/')
@auth
def index():
    return send_from_directory('static', 'index.html')


@app.get('/api/data')
@auth
def api_data():
    d = dict(data())
    d['status'] = collector.state
    return jsonify(d)


@app.get('/api/leads')
@auth
def api_leads():
    data()
    seg = request.args.get('seg', 'All')
    spans = [tuple(x.split('_')) for x in request.args.get('spans', '').split(',') if '_' in x][:200]
    counts, total = unique_leads(seg, spans)
    return jsonify(spans=counts, total=total)


@app.get('/api/status')
@auth
def api_status():
    files = {f: os.path.getsize(os.path.join(collector.DATA_DIR, f)) for f in os.listdir(collector.DATA_DIR)}
    return jsonify(state=collector.state, files=files, threads=[t.name for t in threading.enumerate()])


@app.post('/api/refresh')
@auth
def api_refresh():
    if collector.state['running']:
        return jsonify(started=False, msg='Already running')
    if not allowed('refresh', 1, 600):
        return jsonify(started=False, msg='Refreshed less than 10 minutes ago'), 429
    threading.Thread(target=_run, daemon=True).start()
    return jsonify(started=True)


@app.post('/api/ask')
@auth
def api_ask():
    q = ((request.json or {}).get('question') or '').strip()[:500]
    if not q:
        return jsonify(error='Type a question'), 400
    if not allowed('ask', 40, 3600):
        return jsonify(error='Too many questions this hour, try again later'), 429
    try:
        return jsonify(answer(q))
    except Exception as e:
        return jsonify(error=f'Could not answer: {e}'), 500


def _run():
    collector.refresh()
    _cache['at'] = 0


def scheduler():
    """Daily refresh at REFRESH_HOUR (US Eastern), plus one at boot if the last good run is old."""
    print('scheduler: start', flush=True)
    while True:
        try:
            collector.init_db()
            c = collector.db()
            last = c.execute("select max(started) from runs where status='ok'").fetchone()[0]
            c.close()
            now = dt.datetime.now(TZ)
            last_day = dt.datetime.fromisoformat(last).astimezone(TZ).date() if last else None
            due = last_day is None or (last_day < now.date() and now.hour >= REFRESH_HOUR)
            print(f'scheduler: last ok run {last}, due={due}', flush=True)
            if due and not collector.state['running']:
                _run()
        except Exception as e:
            collector.state['last_error'] = repr(e)
            print('scheduler error:', repr(e), flush=True)
        time.sleep(600)


_started = {'pid': None}


def start_scheduler():
    if os.environ.get('RUN_SCHEDULER', '1') == '1' and _started['pid'] != os.getpid():
        _started['pid'] = os.getpid()
        threading.Thread(target=scheduler, name='scheduler', daemon=True).start()


if __name__ == '__main__':
    start_scheduler()
    app.run(port=int(os.environ.get('PORT', 4530)))

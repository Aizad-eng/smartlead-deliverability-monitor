"""Plain-English questions -> numbers + chart.

The model only picks WHAT to look at (segments, dates, metrics). All numbers are
computed here from the stored Smartlead data, then the model writes a short answer
using only those numbers.
"""
import os, json, datetime as dt
import requests

from collector import db
from report import build, TZ, people

MODEL = os.environ.get('OPENAI_MODEL', 'gpt-4o-mini')
METRICS = {'reply': 'Reply rate %', 'positive': 'Positive reply rate %', 'bounce': 'Bounce rate %',
           'sender_bounce': 'Blocked by server %', 'sent': 'Emails sent', 'warmup_spam': 'Warmup in spam %'}


def openai(messages, as_json=False):
    body = {'model': MODEL, 'messages': messages, 'temperature': 0}
    if as_json:
        body['response_format'] = {'type': 'json_object'}
    r = requests.post('https://api.openai.com/v1/chat/completions', timeout=60,
                      headers={'Authorization': 'Bearer ' + os.environ['OPENAI_API_KEY']}, json=body)
    r.raise_for_status()
    return r.json()['choices'][0]['message']['content']


def plan(question, segments, today):
    sys = f"""You turn a question about cold email deliverability into a JSON query. Today is {today}.
Available segments (use these exact strings):
- "All", "Gmail", "Outlook", "Purple Gmail", "Purple Outlook" (purple = new infra inboxes)
- domains: {json.dumps([s[7:] for s in segments if s.startswith('domain:')])} -> write as "domain:<name>"
- inboxes: {json.dumps([s[6:] for s in segments if s.startswith('inbox:')])} -> write as "inbox:<email>"
Metrics: {json.dumps(list(METRICS))}
Return JSON: {{"segments": [...max 8], "start": "YYYY-MM-DD", "end": "YYYY-MM-DD", "metrics": [...1-3], "group": "day" or "week", "compare_previous": true/false}}
Rules: default range is the last 7 days ending today; default metrics ["reply","bounce"]; "group":"week" only when the range is over 45 days.
Only include the segments the question is about. If it names a domain or inbox, use only those (no "All"/"Gmail"/"Outlook" unless also asked).
If nothing specific is named, use ["All"]. For "gmail vs outlook" use ["Gmail","Outlook"].
Match partial names to the closest domain or inbox. If the question names a person (e.g. "sarah"), include every inbox for that name (max 8).
"compare_previous" true when the user asks about change, decline, trend, better/worse, or stability."""
    q = json.loads(openai([{'role': 'system', 'content': sys}, {'role': 'user', 'content': question}], as_json=True))
    valid = set(segments) | {'All', 'Gmail', 'Outlook', 'Purple Gmail', 'Purple Outlook'}
    q['segments'] = [s for s in q.get('segments') or ['All'] if s in valid][:8] or ['All']
    q['metrics'] = [m for m in q.get('metrics') or ['reply', 'bounce'] if m in METRICS][:3] or ['reply', 'bounce']
    return q


def warmup_daily(segment, days):
    c = db()
    if segment.startswith('inbox:'):
        rows = c.execute('select date, sum(sent) s, sum(spam) p from warmup where email=? group by date', (segment[6:],))
    elif segment.startswith('domain:'):
        rows = c.execute("select date, sum(sent) s, sum(spam) p from warmup where email like ? group by date",
                         ('%@' + segment[7:],))
    else:
        t = {'Gmail': 'Gmail', 'Outlook': 'Outlook', 'Purple Gmail': 'Gmail', 'Purple Outlook': 'Outlook'}.get(segment)
        sql = 'select w.date, sum(w.sent) s, sum(w.spam) p from warmup w join accounts a on a.email=w.email'
        args = []
        if t:
            sql += ' where a.type=?'; args.append(t)
            if segment.startswith('Purple'):
                sql += " and a.tags like '%hitch_update_email_infra%'"
        rows = c.execute(sql + ' group by w.date', args)
    m = {r['date']: (r['s'], r['p']) for r in rows}
    c.close()
    return [m.get(d, (0, 0)) for d in days]


def answer(question):
    data = build()
    today = dt.datetime.now(TZ).date()
    segs = [k for k in data['series'] if k.startswith(('domain:', 'inbox:'))]
    q = plan(question, segs, today.isoformat())
    days = data['days']
    try:
        a = max(0, days.index(q['start'])) if q.get('start') in days else max(0, len(days) - 7)
        b = days.index(q['end']) + 1 if q.get('end') in days else len(days)
    except ValueError:
        a, b = len(days) - 7, len(days)
    if b <= a:
        a, b = len(days) - 7, len(days)
    span = b - a
    pa, pb = max(0, a - span), a
    results, charts = [], []
    for s in q['segments']:
        x = data['series'].get(s)
        w = warmup_daily(s, days)

        def tot(i, j):
            if not x:
                return None
            k = {m: sum(x[m][i:j]) for m in ('sent', 'rep', 'pos', 'b', 'sb')}
            ws, wp = sum(v[0] for v in w[i:j]), sum(v[1] for v in w[i:j])
            n = k['sent']
            # reply rate counts people: leads who really replied (no out-of-office) / unique leads emailed
            L, R, P = people(s, days[i], days[j - 1]) if j > i else (0, 0, 0)
            return {'sent': n, 'leads_contacted': L, 'leads_replied': R, 'leads_positive': P, 'bounces': k['b'],
                    'reply': round(R / L * 100, 2) if L else None,
                    'positive_rate': round(P / L * 100, 2) if L else None,
                    'bounce': round(k['b'] / n * 100, 2) if n else None,
                    'sender_bounce': round(k['sb'] / n * 100, 2) if n else None,
                    'warmup_sent': ws, 'warmup_spam': round(wp / ws * 100, 2) if ws else None}
        cur, prev = tot(a, b), (tot(pa, pb) if q.get('compare_previous') else None)
        change = None
        if cur and prev and cur['sent'] >= 50 and prev['sent'] >= 50:
            from report import z_test
            z = z_test(cur['leads_replied'], cur['leads_contacted'], prev['leads_replied'], prev['leads_contacted'])
            change = 'reply rate clearly lower (not noise)' if z < -1.96 else 'reply rate clearly higher (not noise)' if z > 1.96 else 'reply rate change is within normal noise'
        results.append({'segment': s.replace('domain:', 'domain ').replace('inbox:', 'inbox '), 'period': cur,
                        'previous_period': prev, 'reply_change': change})
        # chart series
        labels, pts = [], {m: [] for m in set(q['metrics']) | {'sent'}}
        step = 7 if q.get('group') == 'week' else 1
        for i in range(a, b, step):
            if step == 1 and dt.date.fromisoformat(days[i]).weekday() >= 5:
                continue  # no sending on weekends
            j = min(b, i + step)
            labels.append(days[i])
            t = tot(i, j) or {}
            for m in pts:
                key = {'reply': 'reply', 'positive': 'positive_rate', 'bounce': 'bounce', 'sender_bounce': 'sender_bounce',
                       'sent': 'sent', 'warmup_spam': 'warmup_spam'}[m]
                pts[m].append(t.get(key))
        charts.append({'segment': s, 'labels': labels, 'points': pts})
    lag_note = f"Replies to emails sent in the last {data['lag']} days are still coming in, so those days read low."
    text = openai([
        {'role': 'system', 'content': 'Answer the user\'s question about email deliverability in 2-5 short plain sentences. '
         'Use ONLY the numbers in the JSON. Say "not enough sends to tell" when a period has fewer than 50 emails sent. '
         'Reply rate means leads who replied (out-of-office not counted) divided by unique leads emailed; when you give a reply rate, give it as leads_replied of leads_contacted (e.g. "70 of 2,992 leads"), not next to emails sent. Name each segment you talk about. For reply rate changes use the reply_change field as the verdict; do not judge noise yourself. '
         'Mention warmup_spam when it is 5% or more (warmup emails landing in spam is a deliverability warning). '
         'No preamble, no bullet lists, no em dashes. ' + lag_note},
        {'role': 'user', 'content': json.dumps({'question': question, 'from': days[a], 'to': days[b - 1],
                                                'previous_from': days[pa] if pb > pa else None, 'results': results})}])
    return {'question': question, 'query': q, 'from': days[a], 'to': days[b - 1], 'results': results,
            'charts': charts, 'metric_labels': METRICS, 'text': text}

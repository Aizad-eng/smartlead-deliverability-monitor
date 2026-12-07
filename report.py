"""Turns the SQLite data into the numbers the dashboard shows."""
import json, math, datetime as dt
from collections import defaultdict
from zoneinfo import ZoneInfo

from collector import db

TZ = ZoneInfo('America/New_York')
POS = {'Interested', 'Meeting Request', 'Information Request'}
AUTO = {'Out Of Office'}  # auto-replies: not counted as replies
DAYS = 90          # chart range
LAG = 2            # last days whose replies are still coming in
RECENT = 7         # verdict window
BASE = 28          # comparison window before it
TABLE_RECENT = 14  # domain / inbox window
PURPLE_TAG = 'hitch_update_email_infra'  # purple tag in Smartlead: inboxes in active use
RESERVE_TAG = 'reserve mailbox'          # orange tag: kept on reserve


def day_of(iso):
    return dt.datetime.fromisoformat(iso.replace('Z', '+00:00')).astimezone(TZ).date()


def z_test(k1, n1, k2, n2):
    if not n1 or not n2:
        return 0.0
    p = (k1 + k2) / (n1 + n2)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2)) if 0 < p < 1 else 0
    return ((k1 / n1) - (k2 / n2)) / se if se else 0.0


def pois_le(k, lam):
    """P(X <= k) for a Poisson count with mean lam."""
    term = tot = math.exp(-lam)
    for i in range(1, k + 1):
        term *= lam / i; tot += term
    return min(tot, 1.0)


def rate(k, n):
    return round(k / n * 100, 2) if n else None


PEOPLE = {}  # segment -> date -> {'c': leads emailed, 'r': leads who really replied, 'p': positive}; filled by build()


def people(seg, a, b):
    """Unique leads emailed between dates a and b (inclusive, ISO strings), and how many of them replied / were positive."""
    c, r, p = set(), set(), set()
    for d, v in PEOPLE.get(seg, {}).items():
        if a <= d <= b:
            c |= v['c']; r |= v['r']; p |= v['p']
    return len(c), len(r), len(p)


def unique_leads(seg, spans):
    """[contacted, replied] for each (from, to) date span, plus across all spans together."""
    by_day = PEOPLE.get(seg, {})
    out, ac, ar = [], set(), set()
    for a, b in spans:
        c, r = set(), set()
        for d, v in by_day.items():
            if a <= d <= b:
                c |= v['c']; r |= v['r']
        out.append([len(c), len(r)]); ac |= c; ar |= r
    return out, [len(ac), len(ar)]


def build():
    global PEOPLE
    c = db()
    people_new = defaultdict(lambda: defaultdict(lambda: {'c': set(), 'r': set(), 'p': set()}))
    prov_people = defaultdict(lambda: {'c': set(), 'r': set(), 'p': set()})  # lead mail provider, last 30 days
    steps = defaultdict(lambda: defaultdict(lambda: [0, 0]))  # segment -> sequence step -> [sent, real replies], last 90 days
    hours = defaultdict(lambda: {'sent': [0] * 24, 'rep': [0] * 24})  # send hour (ET), Mon-Fri, last 60 days
    accts = {r['email']: dict(r) for r in c.execute('select * from accounts')}
    for a in accts.values():
        a['tags'] = json.loads(a['tags'] or '[]')
    senders = {(r['campaign_id'], r['lead_email']): r['sender'] for r in c.execute('select * from lead_sender')}
    mx = {r['domain']: r['provider'] for r in c.execute('select * from mx')}
    camps = {r['id']: r['name'] for r in c.execute('select * from campaigns')}
    runs = [dict(r) for r in c.execute('select * from runs order by id desc limit 5')]
    warm = defaultdict(lambda: [0, 0])
    warm_days = defaultdict(dict)  # inbox -> date -> [warmup sent, landed in spam]
    today = dt.datetime.now(TZ).date()
    for r in c.execute('select * from warmup where date >= ?', ((today - dt.timedelta(days=DAYS)).isoformat(),)):
        warm_days[r['email']][r['date']] = [r['sent'], r['spam']]
        if r['date'] >= (today - dt.timedelta(days=8)).isoformat():
            warm[r['email']][0] += r['sent']
            warm[r['email']][1] += r['spam']

    start = today - dt.timedelta(days=DAYS - 1)
    days = [start + dt.timedelta(days=i) for i in range(DAYS)]
    idx = {d: i for i, d in enumerate(days)}
    # segment -> metric -> daily counts
    series = defaultdict(lambda: {k: [0] * DAYS for k in ('sent', 'new', 'rep', 'pos', 'b', 'sb')})  # new = first email to a lead
    lead_prov = defaultdict(lambda: [0, 0, 0, 0])  # sent, rep, pos, b over last 30 days
    seen_inbox = set()
    for r in c.execute('select * from emails where sent_time >= ?', ((start - dt.timedelta(days=1)).isoformat(),)):
        d = day_of(r['sent_time'])
        if d not in idx:
            continue
        i = idx[d]
        s = senders.get((r['campaign_id'], r['lead_email']))
        a = accts.get(s) if s else None
        prov = a['type'] if a else None
        segs = ['All']
        if prov in ('Gmail', 'Outlook'):
            segs.append(prov)
            if PURPLE_TAG in a['tags']:
                segs.append(f'Purple {prov}')
        if s:
            segs += ['domain:' + s.split('@')[-1], 'inbox:' + s]
            seen_inbox.add(s)
        rep = int(bool(r['reply_time']) and not r['bounced'] and r['category'] not in AUTO)
        pos = int(rep and (r['category'] in POS))
        lead = r['lead_email'].lower()
        local = dt.datetime.fromisoformat(r['sent_time'].replace('Z', '+00:00')).astimezone(TZ)
        by_hour = (today - d).days < 60 and local.weekday() < 5
        for g in segs:
            pv = people_new[g][d.isoformat()]
            pv['c'].add(lead)
            if rep: pv['r'].add(lead)
            if pos: pv['p'].add(lead)
            if by_hour:
                hours[g]['sent'][local.hour] += 1; hours[g]['rep'][local.hour] += rep
            st = steps[g][r['seq'] or 0]; st[0] += 1; st[1] += rep
            x = series[g]
            x['sent'][i] += 1; x['new'][i] += int(r['seq'] == 1); x['rep'][i] += rep; x['pos'][i] += pos
            x['b'][i] += r['bounced']; x['sb'][i] += r['sender_bounce']
        if (today - d).days < 30:
            lp = mx.get(r['lead_email'].split('@')[-1], 'Unknown')
            v = lead_prov[lp]; v[0] += 1; v[1] += rep; v[2] += pos; v[3] += r['bounced']
            pp = prov_people[lp]; pp['c'].add(lead)
            if rep: pp['r'].add(lead)
            if pos: pp['p'].add(lead)

    PEOPLE = people_new
    end_i = DAYS - LAG  # exclusive: days still filling in are left out of verdicts

    def window(x, n, back=0, seg=None):
        a, b = max(0, end_i - back - n), end_i - back
        out = {k: sum(x[k][a:b]) for k in ('sent', 'rep', 'pos', 'b', 'sb')}
        # reply numbers count people: unique leads emailed, and how many of them replied
        out['leads'], out['rleads'], out['pleads'] = people(seg, days[a].isoformat(), days[b - 1].isoformat()) if b > a else (0, 0, 0)
        return out

    def verdict(seg):
        x = series.get(seg)
        if not x:
            return None
        r, p = window(x, RECENT, 0, seg), window(x, BASE, RECENT, seg)
        out = {'segment': seg, 'recent': r, 'before': p,
               'reply_now': rate(r['rleads'], r['leads']), 'reply_before': rate(p['rleads'], p['leads']),
               'bounce_now': rate(r['b'], r['sent']), 'bounce_before': rate(p['b'], p['sent']),
               'pos_now': rate(r['pleads'], r['leads']), 'pos_before': rate(p['pleads'], p['leads'])}
        if r['sent'] < 100 or p['sent'] < 100:
            out.update(status='Not enough sends', why='Fewer than 100 emails in one of the two periods.')
            return out
        zr = z_test(r['rleads'], r['leads'], p['rleads'], p['leads'])
        zb = z_test(r['b'], r['sent'], p['b'], p['sent'])
        why = []
        rn, rb = r['rleads'] / max(r['leads'], 1), p['rleads'] / max(p['leads'], 1)
        bn, bb = r['b'] / r['sent'], p['b'] / p['sent']
        dropping = (rb and rn < rb * 0.7 and zr < -1.64)
        bouncing = (bn - bb > 0.01 and zb > 1.64)
        if dropping:
            why.append('reply rate fell clearly below the 4 weeks before')
        if bouncing:
            why.append('bounces rose clearly above the 4 weeks before')
        if dropping or bouncing:
            status = 'Dropping'
        elif rb and rn > rb * 1.3 and zr > 1.64:
            status, why = 'Improving', ['reply rate clearly above the 4 weeks before']
        else:
            status = 'Stable'
            why = ['no change big enough to be more than normal day-to-day noise']
        out.update(status=status, why='; '.join(why))
        return out

    def unit_rows(kind, keys):
        rows = []
        for key in keys:
            x = series.get(f'{kind}:{key}')
            if not x:
                continue
            r, p = window(x, TABLE_RECENT, 0, f'{kind}:{key}'), window(x, BASE, TABLE_RECENT, f'{kind}:{key}')
            if kind == 'domain':
                members = [a for a in accts.values() if a['domain'] == key]
            else:
                members = [accts[key]] if key in accts else []
            prov = members[0]['type'] if members else 'Removed'
            purple = any(PURPLE_TAG in a['tags'] for a in members)
            reps = [a['warmup_rep'] for a in members if a['warmup_rep'] is not None]
            ws = [warm[a['email']] for a in members]
            wsent, wspam = sum(w[0] for w in ws), sum(w[1] for w in ws)
            row = {'key': key, 'provider': prov, 'purple': purple, 'inboxes': len(members) if kind == 'domain' else None,
                   'sent': r['sent'], 'leads': r['leads'], 'replies': r['rleads'], 'positive': r['pleads'],
                   'reply': rate(r['rleads'], r['leads']), 'reply_before': rate(p['rleads'], p['leads']),
                   'bounce': rate(r['b'], r['sent']), 'sender_bounce': rate(r['sb'], r['sent']),
                   'warmup_rep': round(sum(reps) / len(reps)) if reps else None,
                   'warmup_spam': rate(wspam, wsent), 'sent_before': p['sent']}
            reasons, level = [], 0
            if r['sent'] < 40:
                row.update(status='Low volume', why=f"only {r['sent']} sent in {TABLE_RECENT} days", level=-1)
                rows.append(row)
                continue
            if r['sb'] / r['sent'] >= 0.02:
                reasons.append(f"blocked by servers on {row['sender_bounce']}% of sends"); level = 2
            if row['warmup_spam'] is not None and row['warmup_spam'] >= 5:
                reasons.append(f"{row['warmup_spam']}% of warmup landed in spam"); level = 2
            if r['sent'] >= 100 and r['rleads'] == 0:
                reasons.append(f"0 replies from {r['leads']} leads ({r['sent']} emails)"); level = 2
            if r['b'] / r['sent'] >= 0.03:
                reasons.append(f"bounce rate {row['bounce']}%"); level = max(level, 1)
            if p['sent'] >= 60 and p['rleads'] and r['rleads'] / max(r['leads'], 1) < 0.5 * p['rleads'] / p['leads']:
                reasons.append(f"replies down from {row['reply_before']}% to {row['reply']}%"); level = max(level, 1)
            if row['warmup_rep'] is not None and row['warmup_rep'] < 90:
                reasons.append(f"warmup reputation {row['warmup_rep']}%"); level = max(level, 1)
            row.update(status=['OK', 'Watch', 'Problem'][level], why='; '.join(reasons) or 'nothing unusual', level=level)
            rows.append(row)
        rows.sort(key=lambda r: (-r['level'], -(r['sent'] or 0)))
        return rows

    domains = sorted({s.split('@')[-1] for s in seen_inbox})

    # week-by-week history per inbox / domain: [emails sent, unique leads, leads who replied]
    mondays = sorted({d - dt.timedelta(days=d.weekday()) for d in days})
    def weekly(seg):
        x = series.get(seg)
        out = []
        for m in mondays:
            sent = sum(x['sent'][idx[m + dt.timedelta(days=k)]] for k in range(7) if m + dt.timedelta(days=k) in idx) if x else 0
            out.append(list(people(seg, m.isoformat(), (m + dt.timedelta(days=6)).isoformat())[:2]) if sent else [0, 0])
        return out

    def history(kind, keys):
        rows = []
        for key in keys:
            seg = f'{kind}:{key}'
            x = series.get(seg)
            if not x:
                continue
            cells = []
            for m in mondays:
                a, b = m.isoformat(), (m + dt.timedelta(days=6)).isoformat()
                sent = sum(x['sent'][idx[m + dt.timedelta(days=k)]] for k in range(7) if m + dt.timedelta(days=k) in idx)
                lc, lr, _ = people(seg, a, b) if sent else (0, 0, 0)
                cells.append([sent, lc, lr])
            if not any(c[0] for c in cells):
                continue
            prov = accts[key]['type'] if kind == 'inbox' and key in accts else next((a['type'] for a in accts.values() if a['domain'] == key), 'Removed')
            tl, tr, _ = people(seg, mondays[0].isoformat(), (mondays[-1] + dt.timedelta(days=6)).isoformat())
            rows.append({'key': key, 'provider': prov, 'cells': cells, 'total': [sum(c[0] for c in cells), tl, tr]})
        return rows

    # inbox check: is each inbox getting worse compared with its own history?
    def peer_seg(prov):
        return prov if prov in ('Gmail', 'Outlook') else 'All'

    def check(kind, row):
        key, seg = row['key'], f"{kind}:{row['key']}"
        x = series[seg]
        R = window(x, TABLE_RECENT, 0, seg)                       # last 14 days
        H = window(x, end_i - TABLE_RECENT, TABLE_RECENT, seg)    # every earlier day we have
        ps = peer_seg(row['provider'])
        pr = window(series[ps], TABLE_RECENT, 0, ps)
        first = next((days[i].isoformat() for i, v in enumerate(x['sent']) if v), None)
        out = {'now': [R['sent'], R['leads'], R['rleads']], 'before': [H['sent'], H['leads'], H['rleads']],
               'first': first, 'signals': []}
        sig, short = out['signals'], []
        if R['sent'] == 0:
            out.update(status='Not sending', why='sent nothing in the last 14 days')
            return out
        if R['leads'] < 40:
            out.update(status='Too little data', why=f"only {R['leads']} leads emailed in the last 14 days")
            return out
        worse = maybe = better = False
        obs = R['rleads']
        head = f"{obs} of {R['leads']} leads replied in the last 14 days ({rate(obs, R['leads'])}%)."

        def judge(exp, label, what):
            nonlocal worse, maybe, better
            base = f"{head} {what}, so it should have had about {exp:.1f}."
            if obs <= 0.7 * exp and pois_le(obs, exp) < 0.05:
                worse = True; sig.append(['red', label, base + ' Too big a gap to be bad luck.']); short.append(f"replies well below {label[0].lower() + label[1:]}")
            elif obs <= 0.7 * exp and pois_le(obs, exp) < 0.15:
                maybe = True; sig.append(['amber', label, base + ' Lower, but too few replies to be sure it is more than luck.']); short.append(f"replies a bit below {label[0].lower() + label[1:]}")
            elif obs >= 1.3 * exp and 1 - pois_le(obs - 1, exp) < 0.05:
                better = True; sig.append(['green', label, base + ' Clearly better.'])
            else:
                sig.append(['green', label, base + ' Normal.'])

        # 1. replies vs this inbox's own past
        if H['leads'] >= 100:
            judge(R['leads'] * H['rleads'] / H['leads'], 'Its own past',
                  f"Before that it got {rate(H['rleads'], H['leads'])}% ({H['rleads']} of {H['leads']} leads)")
        else:
            sig.append(['grey', 'Its own past', f"No history to compare yet: it started sending on {first} and emailed only {H['leads']} leads before the last 14 days. This fills in as it keeps sending."])
        # 2. replies vs the other inboxes of the same kind over the same 14 days
        ol, orr = pr['leads'] - R['leads'], pr['rleads'] - obs
        if ol >= 200:
            judge(R['leads'] * orr / ol, f"Other {ps} inboxes" if ps != 'All' else 'Other inboxes',
                  f"The other {ps if ps != 'All' else ''} inboxes got {rate(orr, ol)}% over the same days".replace('  ', ' '))
        # 3. warmup emails landing in spam: last 3 days vs the days before
        members = [key] if kind == 'inbox' else [a['email'] for a in accts.values() if a['domain'] == key]
        wd = defaultdict(lambda: [0, 0])
        for m in members:
            for d, v in warm_days.get(m, {}).items():
                wd[d][0] += v[0]; wd[d][1] += v[1]
        wdates = sorted(d for d in wd if wd[d][0] and d < today.isoformat())  # today is still filling in
        if len(wdates) >= 5:
            rec, old = wdates[-3:], wdates[:-3]
            rs, rsp = sum(wd[d][0] for d in rec), sum(wd[d][1] for d in rec)
            os_, osp = sum(wd[d][0] for d in old), sum(wd[d][1] for d in old)
            pn, po = round(rsp / rs * 100, 1), round(osp / os_ * 100, 1)
            out['spam'] = [pn, po]
            txt = (f"{pn}% of warmup emails landed in spam in the last 3 days ({rsp} of {rs}), "
                   f"vs {po}% on the {len(old)} days before.")
            if rsp / rs - osp / os_ >= 0.05 and z_test(rsp, rs, osp, os_) > 1.64:
                worse = True; sig.append(['red', 'Spam folder', txt + ' Rising.']); short.append(f"warmup spam up from {po}% to {pn}%")
            elif rsp / rs >= 0.10:
                maybe = True; sig.append(['amber', 'Spam folder', txt + ' High, though not rising.']); short.append(f"warmup spam high at {pn}%")
            else:
                sig.append(['green', 'Spam folder', txt + ' Fine.'])
            out['warm'] = [[d, wd[d][0], wd[d][1]] for d in wdates]
        # 4. blocked by the receiving server (sender bounces): an inbox problem, not a list problem
        sbh = H['sb'] / H['sent'] if H['sent'] else 0
        if R['sb'] and R['sb'] / R['sent'] >= 0.02 and (not H['sent'] or z_test(R['sb'], R['sent'], H['sb'], H['sent']) > 1.64):
            worse = True; short.append(f"blocked {rate(R['sb'], R['sent'])}%")
            sig.append(['red', 'Blocked', f"{R['sb']} of {R['sent']} emails were blocked by the receiving server ({rate(R['sb'], R['sent'])}%), up from {round(sbh * 100, 1)}% before."])
        else:
            sig.append(['green', 'Blocked', f"{R['sb']} of {R['sent']} emails blocked by the receiving server in the last 14 days. Normal."])
        out['status'] = 'Getting worse' if worse else 'Maybe slipping' if maybe else 'Getting better' if better else 'Holding steady'
        out['why'] = '; '.join(short) or 'replies, spam and blocks all normal'
        return out

    hist_inbox, hist_domain = history('inbox', sorted(seen_inbox)), history('domain', domains)
    for kind, rows_ in (('inbox', hist_inbox), ('domain', hist_domain)):
        for row in rows_:
            row['check'] = check(kind, row)
            members = [accts[row['key']]] if kind == 'inbox' and row['key'] in accts else [a for a in accts.values() if a['domain'] == row['key']]
            tags = {t for a in members for t in a['tags']}
            row['group'] = 'active' if PURPLE_TAG in tags else 'reserve' if RESERVE_TAG in tags else 'unused'

    data = {
        'generated': dt.datetime.now(TZ).strftime('%b %d, %Y %I:%M %p ET'),
        'days': [d.isoformat() for d in days], 'lag': LAG, 'recent_days': RECENT, 'base_days': BASE,
        'table_days': TABLE_RECENT,
        'verdicts': [v for v in (verdict(s) for s in ('All', 'Gmail', 'Outlook')) if v],
        'series': {k: v for k, v in series.items()},
        'hours': dict(hours),
        'steps': {g: {str(k): v for k, v in sorted(st.items())} for g, st in steps.items()},
        'history': {'weeks': [m.isoformat() for m in mondays], 'inbox': hist_inbox, 'domain': hist_domain,
                    'peers': {g: weekly(g) for g in ('All', 'Gmail', 'Outlook')}},
        'domains': unit_rows('domain', domains),
        'inboxes': unit_rows('inbox', sorted(seen_inbox)),
        'lead_providers': sorted([{'provider': k, 'sent': v[0], 'leads': len(prov_people[k]['c']),
                                   'reply': rate(len(prov_people[k]['r']), len(prov_people[k]['c'])),
                                   'positive': rate(len(prov_people[k]['p']), len(prov_people[k]['c'])),
                                   'bounce': rate(v[3], v[0])} for k, v in lead_prov.items()], key=lambda r: -r['sent']),
        'coverage': {'emails': c.execute('select count(*) from emails').fetchone()[0],
                     'leads_with_sender': len(senders), 'campaigns': len(camps)},
        'runs': runs,
    }
    c.close()
    return data

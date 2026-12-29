#!/usr/bin/env python3
"""Face-off data builder. Runs on GitHub Actions and writes a small static site:

  site/kingdoms.json     basic numbers + KvK record for every kingdom (the picker list)
  site/k/<number>.json   boards and top players of one kingdom (loaded when a kingdom is chosen)
  site/status.json       what the last run did

MightPulse captures its boards once a day, a few minutes after the daily reset (00:00 UTC).
The robot is started several times a day. Each start first asks MightPulse when it last captured
(3 requests). Only if that is newer than what the site already shows does the full run follow
(one request per kingdom). So the site gets the new numbers soon after the reset, a late or
dropped start is caught by the next one, and the daily request limit is never used twice.

The MightPulse key comes from the environment variable MIGHTPULSE_KEY (a GitHub secret).
It is never written to any file and never printed.
Only kingdom numbers are sent to MightPulse. Player IDs are read but never stored.

Usage:  python faceoff_fetch.py <output folder> [--only 447,496] [--pause 1.05] [--force]
        --force  do the full run even if the site already has the newest data
"""
import base64, datetime, json, os, sys, time, urllib.error, urllib.request
from collections import defaultdict

API = 'https://api.mightpulse.com/v1'
KVK = 'https://kingshot.net/api/kvk/matches?season=all&limit=100&page=%d'
AV_PREFIX = 'https://got-global-avatar.akamaized.net/avatar/'
KEY = os.environ.get('MIGHTPULSE_KEY', '').strip()
PAUSE = 1.05          # seconds between the starts of two MightPulse requests (the limit is 60 a minute)
_last_call = [0.0]


def pace(seconds):
    """Waits until `seconds` have passed since the previous MightPulse request started."""
    wait = _last_call[0] + seconds - time.time()
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.time()


def iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%MZ')


def ts_of(text):
    """Seconds for a time like 2026-12-29T00:14Z, or None."""
    try:
        return datetime.datetime.strptime(text, '%Y-%m-%dT%H:%MZ').replace(tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def captured(resp):
    """When MightPulse captured the boards of this kingdom (seconds), or None."""
    caps = [b.get('captured_at') for b in (resp or {}).get('boards') or []
            if isinstance(b, dict) and isinstance(b.get('captured_at'), (int, float))]
    return max(caps) if caps else None


RUN_WINDOW = 3 * 3600     # captures less than this apart belong to the same capture run of the source


def source_capture(count, pause):
    """Looks at a few kingdoms to see how far the source's daily capture run is. Returns (time, state):
      'ok'       the run is complete; time = when it began (the oldest capture of this run among the samples)
      'pending'  the run has not reached the last kingdoms yet, or the source is still working on its numbers
      'unknown'  the source names no capture time
    A kingdom that the source no longer captures keeps an old time; such samples are left out."""
    body, tail = [], None
    for kid in sorted({1, max(1, count // 4), max(1, count // 2), max(1, 3 * count // 4)}):
        pace(pause)
        r = get_json('%s/kingdoms/%d?include=boards&limit=1' % (API, kid), auth=True)
        c = captured(r)
        if c:
            body.append((c, bool(((r or {}).get('kingdom') or {}).get('stats_pending'))))
    for kid in range(count, max(count - 6, 1), -1):     # the newest kingdoms are captured last; some have no boards yet
        pace(pause)
        r = get_json('%s/kingdoms/%d?include=boards&limit=1' % (API, kid), auth=True)
        c = captured(r)
        if c and (tail is None or c > tail[0]):
            tail = (c, bool(((r or {}).get('kingdom') or {}).get('stats_pending')))
        if tail and body and tail[0] >= max(x[0] for x in body) - RUN_WINDOW:
            break
    if not body or tail is None:
        return None, 'unknown'
    newest = max([x[0] for x in body] + [tail[0]])
    run = [x for x in body if x[0] >= newest - RUN_WINDOW]
    if tail[0] < newest - RUN_WINDOW or tail[1] or any(x[1] for x in run):
        return newest, 'pending'
    return min([x[0] for x in run] + [tail[0]]), 'ok'


def published_status(here):
    """What the site already has: the newer of its status.json and the copy in the repository
    (log/last-run.json is committed before each deploy; the site itself may answer from a cache for up to ten minutes)."""
    found = []
    repo = os.environ.get('GITHUB_REPOSITORY', '')
    if '/' in repo:
        owner, name = repo.split('/', 1)
        j = get_json('https://%s.github.io/%s/status.json?t=%d' % (owner.lower(), name, time.time()), tries=2)
        if isinstance(j, dict) and j.get('updated'):
            found.append(j)
    try:
        with open(os.path.join(here, 'log', 'last-run.json')) as f:
            j = json.load(f)
        if isinstance(j, dict) and j.get('updated'):
            found.append(j)
    except (OSError, ValueError):
        pass
    return max(found, key=lambda j: (ts_of(j.get('captured')) or 0, ts_of(j.get('updated')) or 0)) if found else {}


def tell_workflow(published):
    """Tells the GitHub workflow whether there is a new site to deploy."""
    path = os.environ.get('GITHUB_OUTPUT')
    if path:
        with open(path, 'a') as f:
            f.write('published=%s\n' % ('yes' if published else 'no'))

# order of the board totals inside kingdoms.json (the page reads the same order from "tt")
TT = ['alliance_power', 'alliance_kills', 'personal_power', 'kills', 'single_hero', 'hero_total', 'troop_power',
      'building_power', 'research_power', 'hero_no_equip', 'hero_equip', 'gov_gear', 'gov_charm', 'pet_power',
      'island_prosperity', 'migrant_score', 'mystic_trial', 'master_power']
COLS = ['kid', 'name', 'icon', 'player_count', 'active_7d', 'active_30d', 'alliance_count', 'power', 'avg_power',
        'power_rank', 'activity_rank', 'age_days', 'power_gain_7d', 'tc_pushers_7d']


class DailyLimit(Exception):
    pass


def get_json(url, auth=False, tries=6):
    """GET a URL and return parsed JSON, or None for 404. Waits politely on 429 and retries on 5xx."""
    last = None
    for n in range(tries):
        req = urllib.request.Request(url, headers={'User-Agent': 'faceoff-data-builder', 'Accept': 'application/json'})
        if auth and KEY:
            req.add_header('Authorization', 'Bearer ' + KEY)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            last = 'HTTP %d' % e.code
            if e.code == 404:
                return None
            if e.code == 429:
                if e.headers.get('X-Ratelimit-Remaining-Day') == '0':
                    raise DailyLimit('daily request limit reached')
                wait = int(e.headers.get('Retry-After') or 30)
                time.sleep(min(max(wait, 5), 90))
                continue
            if e.code in (401, 403):
                raise SystemExit('MightPulse refused the key (HTTP %d). Check the secret MIGHTPULSE_KEY.' % e.code)
            time.sleep(5 * (n + 1))
        except Exception as e:  # network trouble
            last = type(e).__name__
            time.sleep(5 * (n + 1))
    print('giving up on', url.split('?')[0], last, flush=True)
    return None


def shape(resp):
    """Boards and top players of one kingdom, in the compact form the page reads."""
    pl, seen, b, bp = [], {}, {}, {}
    for bd in resp.get('boards') or []:
        rows = bd.get('rows') or []
        b[bd['key']] = [r['score'] for r in rows]
        if bd.get('kind') != 'player':
            continue
        idx = []
        for r in rows:
            who = r.get('uid') if r.get('uid') is not None else r.get('governor_id')
            if who not in seen:
                url = r.get('avatar_url') or ''
                av = url[len(AV_PREFIX):] if url.startswith(AV_PREFIX) else url
                pl.append([r.get('nick_name') or '', av, r.get('alliance_abbr') or ''])
                seen[who] = len(pl) - 1
            idx.append(seen[who])
        bp[bd['key']] = idx
    return {'b': b, 'pl': pl, 'bp': bp}


def kvk_records():
    """KvK record per kingdom from the open kingshot.net API (no key)."""
    per = defaultdict(list)
    page, total = 1, 1
    while page <= total:
        d = get_json(KVK % page)
        if not d:
            print('kvk page', page, 'failed', flush=True)
            break
        total = (d.get('pagination') or {}).get('totalPages') or 1
        for m in d.get('data') or []:
            a, c = m['kingdom_a'], m['kingdom_b']
            if c == -1 or m.get('prep_winner') is None:
                continue
            for k, o in ((a, c), (c, a)):
                cw = m.get('castle_winner')
                per[k].append((m['season_id'], int(m['prep_winner'] == k), None if cw is None else int(cw == k)))
        page += 1
        time.sleep(0.6)

    return make_one(per)


def make_one(per):
    """Builds the KvK record of one kingdom: [total, prep wins, battle wins, form, streak prep, streak battle].
    The form string has two letters per season (prep, battle), newest season first, W/L,
    '-' = not decided yet, '--' = the kingdom did not take part in that season (at most the last 21 seasons)."""
    last = max((x[0] for v in per.values() for x in v), default=0)

    def one(kid):
        L = sorted(per.get(kid, []), reverse=True)
        if not L:
            return None
        by = {x[0]: x for x in L}
        form = ''
        for s in range(last, max(L[-1][0], last - 20) - 1, -1):
            x = by.get(s)
            form += '--' if x is None else ('W' if x[1] else 'L') + ('-' if x[2] is None else ('W' if x[2] else 'L'))
        def streak(i):
            n, started = 0, False
            for x in L:                      # newest first; a castle phase that is still open is skipped
                if x[i] is None and not started:
                    continue
                started = True
                if x[i] == 1:
                    n += 1
                else:
                    break
            return n
        return [len(L), sum(x[1] for x in L), sum(x[2] or 0 for x in L), form, streak(1), streak(2)]
    one.last = last
    return one


def main():
    args = sys.argv[1:]
    if not args:
        raise SystemExit(__doc__)
    out = args[0]
    only = None
    pause = PAUSE
    force = '--force' in args
    if '--only' in args:
        only = [int(x) for x in args[args.index('--only') + 1].split(',')]
    if '--pause' in args:
        pause = float(args[args.index('--pause') + 1])
    here = os.path.dirname(os.path.abspath(__file__))
    icons_all = json.load(open(os.path.join(here, 'icons.json')))
    os.makedirs(os.path.join(out, 'k'), exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc)

    try:
        pace(pause)
        first = get_json(API + '/kingdoms?page=1', auth=True)
        if not first:
            raise SystemExit('Could not read the kingdom list.')
        count = int(first['count'])
        kids = only or list(range(1, count + 21))   # a few extra numbers in case new kingdoms appeared

        # Is there anything new? The source captures once a day; the site may already have that capture.
        src, state = source_capture(count, pause)
        pub = published_status(here)
        pub_cap, pub_run = ts_of(pub.get('captured')), ts_of(pub.get('updated'))
        old = pub_run is None or now.timestamp() - pub_run > 26 * 3600      # safety net: never more than about a day without a run
        if state == 'pending':
            print('MightPulse is still working on its numbers (newest capture %s).' % iso(src), flush=True)
            have = True
        elif state == 'ok':
            have = (pub_cap is not None and pub_cap >= src - 60) or (pub_cap is None and pub_run is not None and pub_run > src)
            print('MightPulse captured %s; the site has %s' % (iso(src), pub.get('captured') or pub.get('updated') or 'nothing'), flush=True)
        else:   # capture time unknown: at most one run per day
            have = pub_run is not None and iso(pub_run)[:10] == now.strftime('%Y-%m-%d')
            print('MightPulse names no capture time; the site was built %s' % (pub.get('updated') or 'never'), flush=True)
        if have and old:
            have = False
            print('Safety net: the last run is more than 26 hours old, so a run is done anyway.', flush=True)
        if have and not force and not only:
            print('The next start tries again.' if state == 'pending' else 'Nothing new: the site already has the newest numbers. No run needed.', flush=True)
            tell_workflow(False)
            return
        if state != 'ok':
            src = None              # no single capture time to stamp the run with: the oldest capture seen in the run is used
        usage = get_json(API + '/usage', auth=True, tries=2) or {}
        left = (usage.get('daily') or {}).get('remaining')
        if isinstance(left, int) and left < len(kids) + 30:
            print('Not enough MightPulse requests left today (%d left, %d needed). The next start tries again.' % (left, len(kids) + 30), flush=True)
            tell_workflow(False)
            return
    except DailyLimit:
        print('The daily MightPulse limit is used up. Nothing was changed; the next start tries again.', flush=True)
        tell_workflow(False)
        return

    rows, failed, got, caps = [], [], 0, []
    t0 = time.time()
    try:
        for i, kid in enumerate(kids):
            pace(pause)
            resp = get_json('%s/kingdoms/%d?include=boards&limit=100' % (API, kid), auth=True)
            if not resp or not resp.get('kingdom'):
                if kid <= (len(kids) - 20 if not only else 10 ** 9):
                    failed.append(kid)
                continue
            K = resp['kingdom']
            got += 1
            deep = shape(resp)
            deep.update({'kid': kid, 'updated': now.strftime('%Y-%m-%dT%H:%MZ')})
            cap = captured(resp)
            if cap:
                deep['cap'] = iso(cap)      # when MightPulse captured these numbers
                caps.append(cap)
            with open(os.path.join(out, 'k', '%d.json' % kid), 'w', encoding='utf-8') as f:
                json.dump(deep, f, ensure_ascii=False, separators=(',', ':'))
            bt = {x['key']: x['total'] for x in (K.get('board_totals') or [])}
            icon = (K.get('banner_url') or '').rsplit('/', 1)[-1]
            rows.append([kid, K.get('name') or None, icon] + [K.get(c) for c in COLS[3:]] + [bt.get(k) for k in TT])
            if got % 100 == 0:
                print('%d kingdoms done, %.0f min' % (got, (time.time() - t0) / 60), flush=True)
    except DailyLimit:
        print('Stopped: the daily MightPulse limit is used up. Nothing was published.', flush=True)
        tell_workflow(False)
        raise SystemExit(2)

    if not only and got < 0.9 * (len(kids) - 20):
        raise SystemExit('Only %d kingdoms could be read. Nothing was published.' % got)

    kv = kvk_records()
    used = sorted({r[2] for r in rows if r[2] in icons_all}, key=lambda n: int(''.join(c for c in n if c.isdigit()) or 0))
    ix = {n: i for i, n in enumerate(used)}
    final = []
    for r in rows:
        row = list(r)
        row[2] = ix.get(r[2], -1)
        row.append(kv(r[0]))
        final.append(row)
    day = now.strftime('%Y-%m-%d')
    # capAt: when MightPulse captured the numbers (the oldest capture seen in this run, normally a few minutes after the reset)
    cap_at = iso(src) if src else (iso(min(caps)) if caps else None)
    idx = {'asOf': day, 'capAt': cap_at, 'kvAsOf': day, 'kvLast': kv.last, 'icons': [icons_all[n] for n in used], 'cols': COLS, 'tt': TT, 'rows': final}
    with open(os.path.join(out, 'kingdoms.json'), 'w', encoding='utf-8') as f:
        json.dump(idx, f, ensure_ascii=False, separators=(',', ':'))
    with open(os.path.join(out, 'status.json'), 'w') as f:
        json.dump({'updated': now.strftime('%Y-%m-%dT%H:%MZ'), 'captured': cap_at, 'kingdoms': got, 'failed': failed[:200],
                   'minutes': round((time.time() - t0) / 60)}, f)
    with open(os.path.join(out, 'index.html'), 'w') as f:
        f.write('<!doctype html><meta charset="utf-8"><title>Face-off data</title><p>Data for the Face-off page. Updated %s, %d kingdoms.</p>' % (now.strftime('%Y-%m-%d %H:%M UTC'), got))
    open(os.path.join(out, '.nojekyll'), 'w').close()
    tell_workflow(True)
    print('done: %d kingdoms, %d failed, %.0f min' % (got, len(failed), (time.time() - t0) / 60), flush=True)


if __name__ == '__main__':
    main()

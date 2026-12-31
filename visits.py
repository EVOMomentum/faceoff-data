#!/usr/bin/env python3
"""Keeps the visit counts of the Face-off page.

The page counts anonymously at the free counting service Abacus (abacus.jasoncameron.dev),
with one counter per day and kind:  <kind>.<YYYYMMDD>  (days in UTC)
  v = page views, u = devices that day, ov/kvk/hu/det = views used,
  img = dashboard image made, lnk = link shared,
  ta/tb/tc = devices that stayed at least 30 seconds / 2 minutes / 5 minutes
This script reads the counters of the last days and stores them in log/visits.json,
so the numbers stay even if the service drops an old counter. No personal data.
It is allowed to fail: the data run does not depend on it.

Usage:  python visits.py [days back, default 3]
"""
import datetime, json, os, sys, time, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
KINDS = ['v', 'u', 'ov', 'kvk', 'hu', 'det', 'img', 'lnk', 'ta', 'tb', 'tc']
API = 'https://abacus.jasoncameron.dev/get/%s/%s.%s'
PAUSE = 0.5      # the service allows 30 requests in 10 seconds
BUDGET = 90      # seconds this script may take in all; the data run must not wait for the counting service


def read(url, deadline):
    """Counter value, 0 if the counter does not exist yet, None if it could not be read."""
    for attempt in range(2):
        if time.time() > deadline:
            return None
        req = urllib.request.Request(url, headers={'User-Agent': 'faceoff-visits', 'Accept': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                v = json.load(r).get('value')
                return v if isinstance(v, int) and v >= 0 else None
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return 0
            if e.code == 429:
                time.sleep(6)
                continue
            time.sleep(2 * (attempt + 1))
        except Exception:
            time.sleep(2 * (attempt + 1))
    return None


def main():
    back = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    with open(os.path.join(HERE, 'counter.json')) as f:
        ns = json.load(f)['ns']
    path = os.path.join(HERE, 'log', 'visits.json')
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    days = data.get('days') if isinstance(data.get('days'), dict) else {}
    before = json.dumps(days, sort_keys=True)
    now = datetime.datetime.now(datetime.timezone.utc)
    got = failed = 0
    deadline = time.time() + BUDGET
    in_a_row = 0
    for n in range(back):
        day = now - datetime.timedelta(days=n)
        key = day.strftime('%Y-%m-%d')
        row = dict(days.get(key) or {})
        for kind in KINDS:
            v = None if in_a_row >= 4 else read(API % (ns, kind, day.strftime('%Y%m%d')), deadline)
            if in_a_row < 4:
                time.sleep(PAUSE)
            if v is None:
                failed += 1
                in_a_row += 1       # after four failures in a row the service is taken as down: no more requests
                continue
            in_a_row = 0
            got += 1
            if v > row.get(kind, 0):        # a count never goes down
                row[kind] = v
        if row:
            days[key] = row
    if not got:
        print('visits: the counting service could not be read; nothing changed')
        return
    today = days.get(now.strftime('%Y-%m-%d'), {})
    print('visits: %d counters read, %d failed; today so far %d views, %d devices' % (got, failed, today.get('v', 0), today.get('u', 0)))
    if json.dumps(days, sort_keys=True) == before:
        print('visits: no new counts; the archive stays as it is')
        return
    out = {'ns': ns, 'updated': now.strftime('%Y-%m-%dT%H:%MZ'), 'days': {k: days[k] for k in sorted(days)}}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        json.dump(out, f, indent=0, separators=(',', ':'))
        f.write('\n')
    print('visits: archive updated')


if __name__ == '__main__':
    main()

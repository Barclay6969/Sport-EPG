"""Optional XMLTV schedules and explicit aliases, only for channels without future EPG."""
import copy
import datetime as dt
import gzip
import json
from pathlib import Path
import urllib.request
import xml.etree.ElementTree as ET

UTC = dt.timezone.utc
MAX_BYTES = 64 * 1024 * 1024
MAX_XML_BYTES = 128 * 1024 * 1024

def stamp(value):
    return dt.datetime.strptime(value, '%Y%m%d%H%M%S %z').astimezone(UTC)

def fetch(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (compatible; Sport-EPG XMLTV reader)'})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError('Feed exceeds download limit')
    if data.startswith(b'\x1f\x8b'):
        import io
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            data = stream.read(MAX_XML_BYTES + 1)
    if len(data) > MAX_XML_BYTES:
        raise ValueError('Feed exceeds XML limit')
    return data

def parse(data, selected, now):
    root = ET.fromstring(data)
    if root.tag != 'tv':
        raise ValueError('Not an XMLTV document')
    result = {key: [] for key in selected}
    invalid = 0
    for p in root.findall('programme'):
        if p.get('channel') not in result:
            continue
        try:
            start, stop = stamp(p.get('start', '')), stamp(p.get('stop', ''))
            if stop <= start or stop - start > dt.timedelta(days=1) or not (p.findtext('title') or '').strip():
                raise ValueError('Invalid programme')
        except (ValueError, TypeError):
            invalid += 1
            continue
        if stop <= now or start > now + dt.timedelta(days=14):
            continue
        p.set('start', start.strftime('%Y%m%d%H%M%S +0000'))
        p.set('stop', stop.strftime('%Y%m%d%H%M%S +0000'))
        result[p.get('channel')].append(p)
    if invalid > 5:
        raise ValueError('Too many invalid selected programmes')
    return result

def apply(database, config, now, loader=fetch):
    """Primary schedules always win. Supplemental failures remain visible in status."""
    now_text = now.astimezone(UTC).strftime('%Y%m%d%H%M%S +0000')
    protected = {row[0] for row in database.execute('SELECT DISTINCT channel FROM programmes WHERE stop > ?', (now_text,))}
    report = {'sources': [], 'channels_added': 0, 'programmes_added': 0, 'unresolved': []}

    def insert(mapping, programmes):
        target = mapping['id']
        if target in protected:
            return 'primary_present', 0
        accepted = 0
        channel = ET.Element('channel', id=target)
        for name in dict.fromkeys(mapping.get('names', []) + [target]):
            ET.SubElement(channel, 'display-name').text = name
        for original in sorted(programmes, key=lambda p: p.get('start', '')):
            p = copy.deepcopy(original)
            p.set('channel', target)
            # Never replace an existing time slot or insert an overlapping event.
            overlap = database.execute('SELECT 1 FROM programmes WHERE channel=? AND start < ? AND stop > ? LIMIT 1', (target, p.get('stop'), p.get('start'))).fetchone()
            if overlap:
                continue
            database.execute('INSERT INTO programmes VALUES (?,?,?,?)', (target, p.get('start'), p.get('stop'), ET.tostring(p, encoding='utf-8')))
            accepted += 1
        if accepted:
            database.execute('INSERT OR IGNORE INTO channels VALUES (?,?)', (target, ET.tostring(channel, encoding='utf-8')))
            protected.add(target)
            report['channels_added'] += 1
            report['programmes_added'] += accepted
            return 'added', accepted
        return 'no_current_data', 0

    for mapping in config.get('aliases', []):
        rows = database.execute('SELECT xml FROM programmes WHERE channel=? AND stop > ? ORDER BY start', (mapping['source_id'], now_text)).fetchall()
        status, count = insert(mapping, [ET.fromstring(row[0]) for row in rows])
        report['sources'].append({'source': 'existing:' + mapping['source_id'], 'channel': mapping['id'], 'status': status, 'added': count})
        if status == 'no_current_data':
            report['unresolved'].append(mapping['id'])
    for source in config.get('sources', []):
        pending = [m for m in source['channels'] if m['id'] not in protected]
        status = {'source': source['name'], 'channels': [], 'status': 'primary_present'}
        report['sources'].append(status)
        if not pending:
            continue
        try:
            programmes = parse(loader(source['url']), {m['source_id'] for m in pending}, now)
        except Exception as exc:
            status.update(status='unavailable', error=type(exc).__name__ + ': ' + str(exc)[:200])
            report['unresolved'].extend(m['id'] for m in pending)
            continue
        status['status'] = 'checked'
        for mapping in pending:
            state, count = insert(mapping, programmes[mapping['source_id']])
            status['channels'].append({'id': mapping['id'], 'status': state, 'added': count})
            if state == 'no_current_data':
                report['unresolved'].append(mapping['id'])
    report['unresolved'] = sorted(set(report['unresolved']) - protected)
    database.commit()
    return report

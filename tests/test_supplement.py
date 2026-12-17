import datetime as dt
import sqlite3
import unittest
import xml.etree.ElementTree as ET
from supplement_epg import apply, parse

NOW = dt.datetime(2026, 12, 17, 16, tzinfo=dt.timezone.utc)
XML = b'<tv><channel id="remote"/><programme channel="remote" start="20261217205000 +0100" stop="20261217230000 +0100"><title>Live match</title><desc>Teams</desc></programme></tv>'

class SupplementTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE channels (id TEXT PRIMARY KEY, xml BLOB)')
        self.db.execute('CREATE TABLE programmes (channel TEXT, start TEXT, stop TEXT, xml BLOB, PRIMARY KEY(channel,start))')
        self.config = {'sources': [{'name': 'test', 'url': 'https://example.invalid', 'channels': [{'source_id': 'remote', 'id': 'local', 'names': ['My station']}]}]}
    def insert(self, channel='local', start='20261217195000 +0000', stop='20261217220000 +0000'):
        p = ET.Element('programme', channel=channel, start=start, stop=stop)
        ET.SubElement(p, 'title').text = 'Primary'
        self.db.execute('INSERT INTO programmes VALUES (?,?,?,?)', (channel,start,stop,ET.tostring(p)))
    def test_fill_missing_and_convert_offset(self):
        r=apply(self.db,self.config,NOW,lambda _: XML)
        self.assertEqual(r['channels_added'],1)
        row=self.db.execute('SELECT channel,start,stop FROM programmes').fetchone()
        self.assertEqual(row,('local','20261217195000 +0000','20261217220000 +0000'))
    def test_primary_wins_even_with_different_start(self):
        self.insert(start='20261217190000 +0000')
        before=list(self.db.execute('SELECT * FROM programmes'))
        def no_download(_): self.fail('Must not fetch protected channel')
        apply(self.db,self.config,NOW,no_download)
        self.assertEqual(list(self.db.execute('SELECT * FROM programmes')),before)
    def test_outage_keeps_primary_and_reports_unresolved(self):
        self.insert(channel='unrelated')
        def outage(_): raise TimeoutError('timeout')
        r=apply(self.db,self.config,NOW,outage)
        self.assertEqual(r['unresolved'],['local'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM programmes').fetchone()[0],1)
    def test_malformed_source_adds_nothing(self):
        r=apply(self.db,self.config,NOW,lambda _: XML[:-5])
        self.assertEqual(r['programmes_added'],0)
        self.assertEqual(r['sources'][0]['status'],'unavailable')
    def test_stale_and_unknown_channels_not_inserted(self):
        r=apply(self.db,self.config,NOW,lambda _: XML.replace(b'20261217',b'20261215'))
        self.assertEqual(r['programmes_added'],0)
        self.assertEqual(r['unresolved'],['local'])
    def test_alias_clones_without_changing_primary(self):
        self.insert(channel='known')
        cfg={'aliases':[{'source_id':'known','id':'legacy','names':['Station']} ]}
        r=apply(self.db,cfg,NOW)
        self.assertEqual(r['programmes_added'],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM programmes').fetchone()[0],2)
        self.assertIn(b'channel="legacy"',self.db.execute('SELECT xml FROM programmes WHERE channel="legacy"').fetchone()[0])
    def test_overlapping_fallback_events_not_duplicated(self):
        root=ET.fromstring(XML)
        p=ET.fromstring(ET.tostring(root.find('programme')))
        p.set('start','20261217210000 +0100');root.append(p)
        r=apply(self.db,self.config,NOW,lambda _:ET.tostring(root))
        self.assertEqual(r['programmes_added'],1)
    def test_invalid_time_and_empty_title_excluded(self):
        self.assertEqual(parse(XML.replace(b'20261217230000',b'20261217200000'),{'remote'},NOW),{'remote':[]})
        self.assertEqual(parse(XML.replace(b'Live match',b''),{'remote'},NOW),{'remote':[]})
    def test_daylight_saving_offsets(self):
        data=XML.replace(b'20261217',b'20260717').replace(b'+0100',b'+0200')
        p=parse(data,{'remote'},NOW.replace(month=7))['remote'][0]
        self.assertEqual(p.get('start'),'20260717185000 +0000')

class DownloadBoundsTests(unittest.TestCase):
    def test_compressed_feed_can_exceed_download_size_after_inflation(self):
        import gzip, io
        from unittest.mock import patch
        from supplement_epg import fetch
        xml=b'<tv>'+b' '*1000+b'</tv>'
        with patch('supplement_epg.MAX_BYTES',100), patch('supplement_epg.MAX_XML_BYTES',2000), patch('supplement_epg.urllib.request.urlopen',return_value=io.BytesIO(gzip.compress(xml))):
            self.assertEqual(fetch('https://example.invalid/feed.gz'),xml)
    def test_compressed_feed_cannot_exceed_xml_limit(self):
        import gzip, io
        from unittest.mock import patch
        from supplement_epg import fetch
        with patch('supplement_epg.MAX_XML_BYTES',100), patch('supplement_epg.urllib.request.urlopen',return_value=io.BytesIO(gzip.compress(b' '*101))):
            with self.assertRaisesRegex(ValueError,'XML limit'):
                fetch('https://example.invalid/feed.gz')

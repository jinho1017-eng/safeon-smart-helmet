"""Optional live API checks: set HELMET_TEST_URL to the running local server."""
from dataclasses import asdict
import json
import os
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from monitor import Settings


@unittest.skipUnless(os.environ.get('HELMET_TEST_URL'), 'Set HELMET_TEST_URL for live server checks')
class ApiTests(unittest.TestCase):
    def request(self, path, body=None, headers=None):
        data=None if body is None else json.dumps(body).encode()
        req=Request(os.environ['HELMET_TEST_URL']+path,data=data,
                    headers={'Content-Type':'application/json', **(headers or {})})
        try:
            with urlopen(req,timeout=3) as response:
                return response.status, response.read(), response.headers
        except HTTPError as response:
            return response.code, response.read(), response.headers

    def test_health_and_assets(self):
        code,body,_=self.request('/api/health')
        self.assertEqual(code,200)
        self.assertEqual(json.loads(body)['app'],'helmet-monitor-local')
        for path in ['/','/assets/app.js','/assets/style.css','/assets/helmet.svg']:
            self.assertEqual(self.request(path)[0],200)

    def test_state_never_fabricates_sensor_values(self):
        code,body,_=self.request('/api/state')
        self.assertEqual(code,200)
        device=json.loads(body)['device']
        if not device['online']:
            self.assertIsNone(device['distance_mm'])
            self.assertIsNone(device['total_g'])

    def test_invalid_port_rejected(self):
        self.assertEqual(self.request('/api/connect',{'port':'COM_NOT_A_REAL_DEVICE'})[0],400)

    def test_invalid_settings_rejected(self):
        values=asdict(Settings());values['impact_g']=0.1
        self.assertEqual(self.request('/api/settings',values)[0],400)

    def test_cross_origin_control_rejected(self):
        self.assertEqual(self.request('/api/disconnect',{}, {'Origin':'https://example.com'})[0],403)

    def test_shutdown_requires_local_launcher_token(self):
        self.assertEqual(self.request('/api/shutdown',{})[0],403)

    def test_clear_requires_confirmation(self):
        self.assertEqual(self.request('/api/incident/clear',{})[0],400)

    def test_csv_and_event_stream(self):
        code,body,_=self.request('/api/events.csv')
        self.assertEqual(code,200)
        self.assertTrue(body.startswith(b'\xef\xbb\xbf'))
        with urlopen(os.environ['HELMET_TEST_URL']+'/api/stream',timeout=3) as response:
            line=response.readline().decode()
            self.assertTrue(line.startswith('data: '))
            self.assertIn('device',json.loads(line[6:]))


if __name__=='__main__': unittest.main()

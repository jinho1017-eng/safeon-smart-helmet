import sys, tempfile, unittest
from pathlib import Path
from monitor import Monitor, Store, Sample

class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.store=Store(Path(self.tmp.name)/'test.db')
        self.now=0; self.m=Monitor(self.store,lambda:self.now)
    def tearDown(self):
        self.store.close(); self.tmp.cleanup()
    def feed(self,n=1,d=80,peak=1,motion=0,gap=False):
        for _ in range(n):
            self.now+=0.125
            self.m.ingest(Sample('json',d,0,0,1,peak_g=peak,motion_g=motion,gap=gap))
    def impact(self):
        self.feed(12); self.feed(peak=6,motion=5)
    def test_unworn_and_unknown_never_start(self):
        for d in [200,None]:
            self.feed(16,d=d); self.feed(d=d,peak=6,motion=5); self.feed(100,d=d)
            self.assertIsNone(self.m.incident)
    def test_worn_still_ten_seconds_latches(self):
        self.impact(); self.feed(80); self.assertFalse(self.m.incident['critical'])
        self.feed(24); self.assertTrue(self.m.incident['critical'])
        self.feed(120,d=200,motion=.5); self.assertTrue(self.m.incident['critical'])
    def test_recovery_keeps_warning_but_cannot_escalate_later(self):
        self.impact(); self.feed(65,motion=.5); self.feed(300)
        self.assertFalse(self.m.incident['critical']); self.assertIsNone(self.m.observation_until)
        self.assertIn('지속 움직임',self.m.incident['observation'])
        self.feed(peak=6,motion=5); self.feed(104); self.assertTrue(self.m.incident['critical'])
    def test_new_impact_after_recovery_has_new_id_and_history(self):
        self.impact()
        first = self.m.incident['id']
        self.feed(65, motion=.5)
        self.assertIsNone(self.m.observation_until)
        self.feed(peak=6, motion=5)
        second = self.m.incident['id']
        self.assertNotEqual(first, second)
        self.assertEqual(self.m.incident['observation'], '관찰 중')
        self.assertEqual([e['kind'] for e in self.store.incident_events(first)],
                         ['observation_end', 'impact'])
        self.assertEqual([e['kind'] for e in self.store.incident_events(second)], ['impact'])
        self.feed(104)
        self.assertTrue(self.m.incident['critical'])
        self.assertEqual(self.m.incident['id'], second)

    def test_impact_during_same_observation_keeps_id(self):
        self.impact()
        first = self.m.incident['id']
        self.feed(peak=1)
        self.feed(peak=6, motion=5)
        self.assertEqual(self.m.incident['id'], first)

    def test_deadline_without_continuous_recovery(self):
        self.impact()
        for _ in range(50):
            self.feed(4,motion=.5); self.feed(9)
        self.feed(120)
        self.assertFalse(self.m.incident['critical']); self.assertEqual(self.m.incident['observation'],'관찰 시간 종료')
    def test_natural_interrupted_movement_ends_observation(self):
        self.impact()
        for _ in range(12):
            self.feed(4,motion=.5)
            self.feed(2)
        self.assertEqual(self.m.incident['observation'], '지속 움직임 확인 · 관찰 종료')
        self.feed(120)
        self.assertFalse(self.m.incident['critical'])

    def test_gaps_do_not_count_as_recovery(self):
        self.impact(); self.feed(20,motion=.5)
        for _ in range(7):
            self.feed(20,motion=.5); self.feed(gap=True)
        self.assertIsNotNone(self.m.observation_until)
    def test_restart_keeps_warning_without_rearming(self):
        self.impact(); self.m=Monitor(self.store,lambda:self.now); self.feed(120)
        self.assertFalse(self.m.incident['critical']); self.assertIsNone(self.m.observation_until)

class TransportGapTests(ReviewTests):
    def warmup(self):
        for seq in range(16):
            self.now += .125
            self.m.ingest(Sample('json',80,0,0,1,peak_g=1,motion_g=0,boot_id='same',seq=seq))
        self.assertEqual(self.m.wear,'worn')
    def test_short_gap_keeps_wear_but_resets_motion(self):
        self.warmup(); self.now += .125
        self.m.ingest(Sample('json',80,0,0,1,peak_g=6,motion_g=5,boot_id='same',seq=17))
        self.assertIsNotNone(self.m.incident)
        self.assertEqual(self.m.wear,'worn')
        self.assertIsNone(self.m.quiet_since)
    def test_long_gap_does_not_keep_wear(self):
        self.warmup(); self.now += 2
        self.m.ingest(Sample('json',80,0,0,1,peak_g=6,motion_g=5,boot_id='same',seq=17))
        self.assertEqual(self.m.wear,'unknown'); self.assertIsNone(self.m.incident)
    def test_reboot_does_not_keep_wear(self):
        self.warmup(); self.now += .125
        self.m.ingest(Sample('json',80,0,0,1,peak_g=6,motion_g=5,boot_id='new',seq=0))
        self.assertEqual(self.m.wear,'unknown'); self.assertIsNone(self.m.incident)

if __name__=='__main__': unittest.main()

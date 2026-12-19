import tempfile
import unittest
from pathlib import Path
import approval_engine as ae

class ApprovalPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db, self.old_pending = ae.DB_PATH, ae.PENDING_DIR
        ae.DB_PATH = Path(self.tmp.name) / 'test.db'
        ae.PENDING_DIR = Path(self.tmp.name) / 'pending'
        ae.connect().close()

    def tearDown(self):
        ae.DB_PATH, ae.PENDING_DIR = self.old_db, self.old_pending
        self.tmp.cleanup()

    def test_color_always_requires_approval(self):
        self.assertEqual(ae.evaluate_policy(1, True, 10)[0], 'pending')
        self.assertEqual(ae.evaluate_policy(100, True, 10)[0], 'pending')

    def test_bw_unconfigured_is_held(self):
        self.assertEqual(ae.evaluate_policy(1, False, None)[0], 'pending')

    def test_bw_equal_limit_auto_approved_and_over_limit_pending(self):
        self.assertEqual(ae.evaluate_policy(10, False, 10)[0], 'auto_approved')
        self.assertEqual(ae.evaluate_policy(11, False, 10)[0], 'pending')

    def test_decision_state_machine(self):
        ae.set_bw_page_limit(5)
        job = ae.create_request('DOMAIN\\user', 'PC-01', 'sample.pdf', 6, False,
                                b'%PDF-1.4\n%%EOF')
        self.assertEqual(job['status'], 'pending')
        done = ae.decide(job['id'], 'approved', 'DOMAIN\\manager', 'approved for test')
        self.assertEqual(done['status'], 'approved')
        with self.assertRaises(ValueError):
            ae.decide(job['id'], 'rejected', 'DOMAIN\\manager')

    def test_reject_non_pdf(self):
        with self.assertRaises(ValueError):
            ae.create_request('u', 'pc', 'x.pdf', 1, False, b'not pdf')

if __name__ == '__main__':
    unittest.main()

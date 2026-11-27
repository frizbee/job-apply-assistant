"""All-source policy activation must not imply submitting or bypassing access."""
import copy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock

import application_policy
from platforms.indeed import IndeedAdapter


class SourcePolicyTests(unittest.TestCase):
    def test_policy_enables_all_boards_without_removing_limits(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'CV_Andre2026.pdf').write_bytes(b'root-cv')
            limits = {'max_applications_per_run': 40, 'per_source': 15}
            core = SimpleNamespace(
                ROOT=root, SETTINGS={}, PROFILE={}, EXTERNAL=False,
                CFG={'application_policy': {'enabled': True}, 'search': {},
                     'sources': {'indeed_domain': 'ar.indeed.com',
                                 'indeed_easy_apply_only': True},
                     'limits': copy.deepcopy(limits)})
            application_policy.activate(core)
            for source in ('linkedin', 'indeed', 'wellfound', 'remoteok',
                            'himalayas', 'weworkremotely', 'railsjobs'):
                self.assertIs(core.CFG['sources'][source], True)
            self.assertFalse(core.CFG['sources']['indeed_easy_apply_only'])
            self.assertEqual(core.CFG['sources']['indeed_domain'], 'ar.indeed.com')
            self.assertEqual(core.CFG['limits'], limits)
            self.assertEqual(core.CFG['search']['keywords'], application_policy.TITLES)
            self.assertIsNone(core.CFG['search']['posted_within_hours'])
            self.assertFalse((root / 'data').exists())

    def test_indeed_unbounded_age_omits_filter_and_preserves_all_queries(self):
        for hours, suffix in ((None, ''), (168, '&fromage=7')):
            with self.subTest(hours=hours):
                core = SimpleNamespace(CFG={
                    'sources': {'indeed_domain': 'www.indeed.com'},
                    'search': {'posted_within_hours': hours,
                               'keywords': list(application_policy.TITLES)}})
                services = SimpleNamespace(core=core, goto=MagicMock(return_value=True))
                page = MagicMock()
                page.locator.return_value.evaluate_all.return_value = []
                self.assertEqual(list(IndeedAdapter(services).indeed(page)), [])
                urls = [call.args[1] for call in services.goto.call_args_list]
                self.assertEqual(len(urls), 9)
                for url in urls:
                    self.assertIn('l=Remote' + suffix + '&sort=date', url)
                    self.assertEqual('fromage=' in url, hours is not None)


if __name__ == '__main__':
    unittest.main()

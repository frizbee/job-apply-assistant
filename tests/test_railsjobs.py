"""Offline Rails Job Board discovery, identity, routing and quota regression tests."""
import datetime as dt
import html
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import apply
import job_metadata
import sources
from platforms.railsjobs import BOARD, FEED, RailsJobsAdapter, listing_id
from test_answer_safety import SafetyTest


URL = 'https://jobs.rubyonrails.org/jobs/123-software-engineer-example'


class RailsJobsTests(SafetyTest):
    def setUp(self):
        super().setUp()
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(apply, 'HOME', self.home))
        self.enterContext(patch.object(apply, 'STOP', threading.Event()))
        self.enterContext(patch.object(apply, 'DEADLINE', float('inf')))
        self.services = SimpleNamespace(core=apply, http=MagicMock(), strip_html=sources.strip_html,
            goto=MagicMock(return_value=True), external=MagicMock(return_value='external_manual'),
            job_metadata=job_metadata)
        self.adapter = RailsJobsAdapter(self.services)

    def test_feed_keeps_generic_titles_and_stable_ids_and_never_sends(self):
        item = f'<item><title>Software Engineer at Example</title><link>{URL}</link><description>Feed text.</description></item>'
        self.services.http.return_value = '<rss><channel>' + item + item.replace('software-engineer-example','renamed') + '</channel></rss>'
        jobs = list(self.adapter.railsjobs(MagicMock()))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0][0]['id'], 'railsjobs:123')
        self.assertEqual(jobs[0][0]['title'], 'Software Engineer')
        self.assertIsNone(jobs[0][0]['metadata']['workplace'])
        self.services.http.assert_called_once_with(FEED)
        self.services.goto.assert_not_called()
        self.services.external.assert_not_called()
        state = json.loads((self.home / 'data/candidates.json').read_text())['searches']['railsjobs:public-rss']
        self.assertEqual(state['status'], 'feed_window_collected')
        self.assertEqual(state['queries_considered'], apply.CFG['search']['keywords'])
        self.assertIn('window', state['coverage'])

    def test_feed_errors_are_preserved_not_reported_as_no_jobs(self):
        self.services.http.side_effect = OSError('offline')
        with self.assertRaises(OSError):
            list(self.adapter.railsjobs(MagicMock()))
        state = json.loads((self.home / 'data/candidates.json').read_text())['searches']['railsjobs:public-rss']
        self.assertEqual(state['status'], 'blocked')

    def test_stop_retains_deferred_cursor(self):
        self.services.http.return_value = f'<rss><channel><item><title>Engineer at Example</title><link>{URL}</link></item></channel></rss>'
        apply.STOP.set()
        with self.assertRaises(apply.Stopped):
            list(self.adapter.railsjobs(MagicMock()))
        state = json.loads((self.home / 'data/candidates.json').read_text())['searches']['railsjobs:public-rss']
        self.assertEqual(state['status'], 'deferred')
        self.assertEqual(state['next_position'], 0)

    def test_identity_rejects_other_hosts_schemes_credentials_and_paths(self):
        self.assertEqual(listing_id(URL), '123')
        for url in ['http://jobs.rubyonrails.org/jobs/123-title', 'https://evil.test/jobs/123-title',
                    'https://jobs.rubyonrails.org.evil.test/jobs/123-title',
                    'https://user@jobs.rubyonrails.org/jobs/123-title',
                    'https://jobs.rubyonrails.org:bad/jobs/123-title',
                    'https://jobs.rubyonrails.org/jobs/new', 'https://jobs.rubyonrails.org/jobs/123-title/apply']:
            with self.subTest(url=url):
                self.assertIsNone(listing_id(url))

    def test_source_is_registered_for_details_gui_and_quotas(self):
        self.assertIs(sources.SOURCES['railsjobs'], sources.railsjobs)
        self.assertIs(sources.DETAIL_LOADERS['railsjobs'], sources.railsjobs_details)
        self.assertEqual(apply.source_for_job('railsjobs:123'), 'railsjobs')
        gui = (Path(__file__).resolve().parents[1] / 'gui.py').read_text()
        self.assertIn('railsjobs:"Rails Job Board"', gui)
        apply.CFG['limits'].update(per_source=1, max_applications_per_run=5)
        self.assertIsNone(apply.reserve_submission_attempt('railsjobs'))
        self.assertEqual(apply.submission_quota_status('railsjobs'), 'skipped_source_limit')
        self.assertIsNone(apply.submission_quota_status('linkedin'))

    def test_existing_cross_board_uncertain_send_is_not_retryable(self):
        history = {'indeed:other': {'status':'submission_unconfirmed', 'company':'Example',
            'title':'Software Engineer', 'key':apply.job_key('Software Engineer','Example'), 'url':'https://ar.indeed.com/viewjob?jk=other'}}
        self.assertTrue(apply.applied_elsewhere(history, 'Software Engineer', 'Example', job_id='railsjobs:123', url=URL))


@unittest.skipUnless(os.getenv('AUTOAPPLY_BROWSER_TESTS') == '1', 'offline Rails Job Board Chrome fixtures')
class RailsJobsBrowserTests(RailsJobsTests):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.pw = sync_playwright().start()
        cls.addClassCleanup(cls.pw.stop)
        cls.browser = cls.pw.chromium.launch(channel='chrome', headless=True)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        super().setUp()
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.job = {'id':'railsjobs:123','title':'Software Engineer','company':'Example','url':URL,
            'desc':'Feed fragment only.', 'metadata':{'posted_at':'2026-01-01','workplace':None}}
        self.posting = {'@type':'JobPosting','identifier':{'value':123},'title':'Software Engineer',
            'hiringOrganization':{'name':'Example'}, 'description':'Full Rails description.',
            'jobLocationType':'TELECOMMUTE', 'applicantLocationRequirements':{'name':'Argentina'},
            'datePosted':'2026-01-01','validThrough':'2099-01-01'}
        self.native = 'Full Rails description.'
        self.target = 'https://jobs.lever.co/example/exact-job'
        self.header = 'Remote, Argentina'
        self.links = None
        self.context.route('**/*', lambda r:r.fulfill(content_type='text/html',body=self.fixture()))
        def goto(page, url, name):
            page.goto(url)
            return True
        self.services.goto.side_effect = goto
        self.manual = self.enterContext(patch.object(apply,'record_manual'))

    def fixture(self):
        links = self.links if self.links is not None else f'<a class="btn" href="{html.escape(self.target)}">Apply now</a>'
        return '<script type="application/ld+json">' + json.dumps(self.posting) + '</script><main><header><h1>Software Engineer at Example</h1><ul><li>' + self.header + '</li></ul></header><div>' + links + '</div><div class="prose">' + html.escape(self.native) + '</div></main><aside><a class="btn" href="https://evil.test/wrong-job">Apply now</a></aside>'

    def test_current_jd_and_local_apply_are_used_not_global_apply(self):
        self.adapter.prepare_job(self.page,self.job)
        self.assertNotIn('detail_issue',self.job)
        self.assertEqual(self.job['desc'],self.native)
        self.assertEqual(self.job['metadata']['location'],'Argentina')
        self.assertEqual(self.job['metadata']['workplace'],'remote')
        self.assertTrue(self.job['metadata']['active'])
        self.adapter.apply_job(self.page,self.job,{})
        self.services.external.assert_called_once_with(self.page,self.job,self.target,BOARD,{})

    def test_unverified_identity_or_full_description_blocks_application(self):
        for field,value in [('identifier',{'value':999}),('hiringOrganization',{'name':'Other'}),('title','Other role')]:
            previous = self.posting[field]
            self.posting[field] = value
            self.adapter.prepare_job(self.page,self.job)
            self.assertEqual(self.job['detail_issue'],'detail_identity_unknown')
            self.posting[field] = previous
        self.native = 'Truncated...'
        self.adapter.prepare_job(self.page,self.job)
        self.assertEqual(self.job['detail_issue'],'description_unknown')
        self.adapter.apply_job(self.page,self.job,{})
        self.services.external.assert_not_called()

    def test_missing_native_apply_does_not_use_sidebar_recommendation(self):
        self.links = ''
        self.adapter.prepare_job(self.page,self.job)
        self.assertEqual(self.job['detail_issue'],'job_closed')
        self.adapter.apply_job(self.page,self.job,{})
        self.services.external.assert_not_called()

    def test_expired_posting_and_hybrid_header_are_not_remote_active(self):
        self.posting['validThrough'] = '2000-01-01'
        self.adapter.prepare_job(self.page,self.job)
        self.assertFalse(self.job['metadata']['active'])
        self.assertEqual(self.job['detail_issue'],'job_closed')
        self.posting['validThrough'] = '2099-01-01'
        self.header = 'Hybrid, New York'
        self.adapter.prepare_job(self.page,self.job)
        self.assertEqual(self.job['metadata']['workplace'],'hybrid')

    def test_invalid_expiry_is_unknown_not_active(self):
        self.posting['validThrough'] = 'not-a-date'
        self.adapter.prepare_job(self.page,self.job)
        self.assertEqual(self.job['detail_issue'],'description_unknown')
        self.assertEqual(self.job['desc'],'')
        self.assertNotIn('_railsjobs_detail',self.job)

    def test_mailto_is_manual_never_sent_or_treated_as_https_ats(self):
        self.target = 'mailto:careers@example.test'
        self.adapter.prepare_job(self.page,self.job)
        self.assertEqual(self.adapter.apply_job(self.page,self.job,{}),'external_manual')
        self.manual.assert_called_once()
        self.services.external.assert_not_called()

    def test_document_change_or_ambiguous_links_do_not_open_external_form(self):
        self.adapter.prepare_job(self.page,self.job)
        self.page.locator('.prose').evaluate('e=>e.textContent="Different job text"')
        self.assertEqual(self.adapter.apply_job(self.page,self.job,{}),'external_manual')
        self.links = '<a class="btn" href="https://one.test">Apply now</a><a class="btn" href="https://two.test">Apply now</a>'
        self.adapter.prepare_job(self.page,self.job)
        self.assertEqual(self.adapter.apply_job(self.page,self.job,{}),'external_manual')
        self.services.external.assert_not_called()

    def test_challenge_stops_detail_source_without_any_external_action(self):
        self.services.goto.side_effect = None
        self.services.goto.return_value = False
        self.adapter.prepare_job(self.page,self.job)
        self.assertTrue(self.job['detail_source_blocked'])
        self.assertEqual(self.job['detail_issue'],'description_unknown')
        self.assertEqual(self.job['desc'],'')
        self.services.external.assert_not_called()

    def test_shared_loop_does_not_navigate_protected_history(self):
        self.services.http.return_value = f'<rss><channel><item><title>Software Engineer at Example</title><link>{URL}</link></item></channel></rss>'
        history = {'railsjobs:123':{'status':'submission_unconfirmed'}}
        apply.CFG['sources']['railsjobs'] = True
        with patch.object(sources,'core',apply), patch.object(sources,'SOURCES',{'railsjobs':self.adapter.railsjobs}), \
             patch.object(sources,'DETAIL_LOADERS',{'railsjobs':self.adapter.prepare_job}):
            self.assertEqual(sources.run(apply,self.page,history,0),0)
        self.services.goto.assert_not_called()
        self.services.external.assert_not_called()

    def test_shared_loop_stops_after_first_blocked_detail(self):
        item = f'<item><title>Software Engineer at Example</title><link>{URL}</link></item>'
        self.services.http.return_value = '<rss><channel>' + item + item.replace('/123-','/124-') + '</channel></rss>'
        self.services.goto.side_effect = None
        self.services.goto.return_value = False
        apply.CFG['sources']['railsjobs'] = True
        with patch.object(sources,'core',apply), patch.object(sources,'SOURCES',{'railsjobs':self.adapter.railsjobs}), \
             patch.object(sources,'DETAIL_LOADERS',{'railsjobs':self.adapter.prepare_job}), \
             patch.object(apply,'check_job_eligibility',return_value=False):
            self.assertEqual(sources.run(apply,self.page,{},0),0)
        self.services.goto.assert_called_once()
        self.services.external.assert_not_called()


if __name__ == '__main__':
    unittest.main()

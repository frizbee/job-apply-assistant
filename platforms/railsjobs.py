"""Rails Foundation job board: public RSS discovery and exact-job detail checks.

RSS is a discovery window, not proof of current activity or exhaustive archives.
Application links are accepted only from the corroborated current job's main.
"""
import datetime as dt
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import urlparse

from application_queue import Store
from .base import PlatformAdapter

BOARD = 'jobs.rubyonrails.org'
FEED = 'https://jobs.rubyonrails.org/jobs.rss'


def listing_id(url):
    try:
        parsed = urlparse(url or '')
        port = parsed.port
    except (TypeError, ValueError):
        return None
    match = re.fullmatch(r'/jobs/(\d+)-[^/]+/?', parsed.path)
    if (parsed.scheme == 'https' and parsed.hostname == BOARD and not parsed.username
            and not parsed.password and port in (None, 443) and match):
        return match[1]
    return None


DETAIL_JS = r"""() => {
    const clean = s => (s || '').replace(/\s+/g, ' ').trim();
    const id = location.pathname.match(/^\/jobs\/(\d+)-[^/]+\/?$/)?.[1];
    if (location.protocol !== 'https:' || location.hostname !== 'jobs.rubyonrails.org' || !id)
        return {issue:'wrong_document'};
    const mains = document.querySelectorAll('main');
    if (mains.length !== 1) return {issue:'ambiguous_main'};
    const root = mains[0], headings = root.querySelectorAll('h1'), descriptions = root.querySelectorAll('.prose');
    if (headings.length !== 1 || descriptions.length !== 1) return {issue:'missing_local_detail'};
    const postings = [];
    const visit = value => {
        if (Array.isArray(value)) return value.forEach(visit);
        if (!value || typeof value !== 'object') return;
        const types = [].concat(value['@type'] || []);
        const key = value.identifier?.value ?? value.identifier;
        if (types.includes('JobPosting') && String(key) === id) postings.push(value);
        if (value['@graph']) visit(value['@graph']);
    };
    for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
        try { visit(JSON.parse(script.textContent)); } catch (_) {}
    }
    if (postings.length !== 1) return {issue:'jobposting_identity_unknown'};
    const posting = postings[0];
    const links = [...root.querySelectorAll('a.btn')].filter(a =>
        /^(?:apply now|apply for (?:this )?job)$/i.test(clean(a.innerText)) && a.getClientRects().length);
    return {id, heading:clean(headings[0].innerText), posting,
        description:descriptions[0].innerText.trim(),
        header:root.querySelector('header')?.innerText || '',
        links:links.map(a => ({url:a.href, disabled:a.getAttribute('aria-disabled') === 'true'}))};
}"""


class RailsJobsAdapter(PlatformAdapter):
    def __init__(self, services):
        super().__init__(services.core, services)

    def progress(self, **fields):
        Store(self.core.HOME / 'data' / 'candidates.json').progress(
            'railsjobs:public-rss', source='railsjobs', url=FEED,
            region='Global discovery; per-vacancy eligibility unverified',
            queries_considered=list(self.core.CFG['search']['keywords']),
            coverage='Current public RSS window only; archives not declared exhausted', **fields)

    def railsjobs(self, page):
        self.progress(status='fetching', next_position=0)
        try:
            root = ET.fromstring(self.services.http(FEED))
        except Exception as error:
            self.progress(status='blocked', reason='RSS unavailable: ' + type(error).__name__)
            raise
        seen = set()
        items = list(root.iter('item'))
        for position, item in enumerate(items):
            if self.core.STOP.is_set():
                self.progress(status='deferred', next_position=position, reason='stopped')
                raise self.core.Stopped
            if time.time() > self.core.DEADLINE:
                self.progress(status='deferred', next_position=position, reason='runtime_limit')
                return
            url = item.findtext('link') or ''
            numeric = listing_id(url)
            title, separator, company = (item.findtext('title') or '').rpartition(' at ')
            if not numeric or not separator or not title.strip() or not company.strip() or numeric in seen:
                self.progress(status='processing', next_position=position + 1,
                              last_item_issue='invalid_or_duplicate_feed_identity')
                continue
            seen.add(numeric)
            job = {'id':'railsjobs:' + numeric, 'url':url, 'title':title.strip(), 'company':company.strip(),
                   'desc':self.services.strip_html(item.findtext('description') or ''),
                   'metadata':{'posted_at':item.findtext('pubDate'), 'workplace':None, 'location':'',
                               'diagnostic':{'source':'railsjobs_rss', 'position':position,
                                             'full_current_jd_verified':False}}}
            # This queryless, Rails-specific feed also contains generic titles
            # such as Software Engineer. Do not discard them by title keywords.
            self.progress(status='processing', next_position=position, current_job_id=job['id'])
            yield job, lambda applied=None, job=job: self.apply_job(page, job, applied)
            self.progress(status='processing', next_position=position + 1, last_job_id=job['id'])
        self.progress(status='feed_window_collected', next_position=len(items), items_seen=len(items))

    def prepare_job(self, page, job):
        job.setdefault('_railsjobs_feed_description', job.get('desc', ''))
        job['desc'] = ''  # Never assess stale feed text when current JD verification fails.
        job.pop('detail_source_blocked', None)
        job['detail_issue'] = 'description_unknown'
        job.pop('_railsjobs_detail', None)
        try:
            if self.core.STOP.is_set():
                raise self.core.Stopped
            if time.time() > self.core.DEADLINE:
                raise self.core.LimitReached
            numeric = listing_id(job.get('url'))
            if not numeric or job.get('id') != 'railsjobs:' + numeric:
                job['detail_issue'] = 'detail_identity_unknown'
                return
            if not self.services.goto(page, job['url'], 'Rails Job Board'):
                job['detail_source_blocked'] = True
                self.progress(status='blocked', reason='Detail access needs user verification', current_job_id=job['id'])
                return
            detail = page.evaluate(DETAIL_JS)
            posting = detail.get('posting') or {}
            same = lambda a, b: ' '.join((a or '').split()).casefold() == ' '.join((b or '').split()).casefold()
            if (detail.get('issue') or detail.get('id') != numeric
                    or not same(posting.get('title'), job['title'])
                    or not same((posting.get('hiringOrganization') or {}).get('name'), job['company'])
                    or not same(detail.get('heading'), job['title'] + ' at ' + job['company'])):
                job['detail_issue'] = 'detail_identity_unknown'
                return
            description = detail.get('description') or ''
            structured = self.services.strip_html(posting.get('description') or '')
            if not description.strip() or description.rstrip().endswith(('...', '…')) or not same(description, structured):
                return
            locations = posting.get('applicantLocationRequirements') or posting.get('jobLocation') or []
            locations = locations if isinstance(locations, list) else [locations]
            labels = []
            for value in locations:
                if not isinstance(value, dict):
                    continue
                address = value.get('address') or {}
                labels.extend(str(x) for x in (value.get('name'), address.get('addressLocality'),
                                              address.get('addressRegion'), address.get('addressCountry')) if x)
            header = detail.get('header') or ''
            location = ', '.join(dict.fromkeys(labels))
            if not location:
                location = next((line.strip() for line in header.splitlines()
                                 if re.match(r'^(?:Remote|Hybrid|On.?site)[, :]', line.strip(), re.I)), '')
            expires = posting.get('validThrough')
            expiry = self.services.job_metadata.posting_time(expires) if expires else None
            if expires and expiry is None:
                job['metadata'].setdefault('diagnostic', {})['reason'] = 'Invalid current-job validThrough'
                return
            now = dt.datetime.now(dt.timezone.utc)
            expired = bool(expiry and (str(expires) < now.date().isoformat()
                if re.fullmatch(r'\d{4}-\d{2}-\d{2}', str(expires)) else expiry < now))
            job['desc'] = description
            job['metadata'] = {'posted_at':posting.get('datePosted') or job['metadata'].get('posted_at'),
                'active':False if expired else bool(detail.get('links')),
                'workplace':self.services.job_metadata.workplace_kind(posting.get('jobLocationType'), header),
                'location':location, 'diagnostic':{'source':'railsjobs_current_job', 'scoped_job_id':numeric,
                    'full_current_jd_verified':True, 'valid_through':expires, 'header_text':header}}
            if expired or not detail.get('links'):
                job['detail_issue'] = 'job_closed'
                return
            job['_railsjobs_detail'] = detail
            job.pop('detail_issue', None)
        except (self.core.Stopped, self.core.LimitReached, self.core.BrowserClosed):
            raise
        except Exception as error:
            if self.core.browser_closed(error):
                raise self.core.BrowserClosed() from None
            job['metadata'].setdefault('diagnostic', {}).update(
                reason='Rails Job Board detail inspection failed', error_type=type(error).__name__)

    def apply_job(self, page, job, applied=None):
        loaded = job.get('_railsjobs_detail')
        current = page.evaluate(DETAIL_JS) if loaded else None
        if not loaded or job.get('detail_issue') or current != loaded:
            self.core.record_manual(job['id'], job['title'], job['company'], job['url'], 'current_job_reverification_required')
            return 'external_manual'
        links = loaded.get('links') or []
        targets = {link['url'] for link in links if not link.get('disabled')}
        if len(targets) != 1 or any(link.get('disabled') for link in links):
            self.core.record_manual(job['id'], job['title'], job['company'], job['url'], 'application_link_ambiguous')
            return 'external_manual'
        url = targets.pop()
        parsed = urlparse(url)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.hostname == BOARD:
            self.core.record_manual(job['id'], job['title'], job['company'], job['url'],
                                    'Email/manual application; inspect the current job application instructions')
            return 'external_manual'
        job['application_url'] = url
        # Common ATS identity/trust checks, deduplication and send quotas remain
        # authoritative. Unknown forms remain manual; no new site is trusted.
        return self.services.external(page, job, url, BOARD, applied)

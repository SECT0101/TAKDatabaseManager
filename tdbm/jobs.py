# SPDX-License-Identifier: AGPL-3.0-or-later
"""Long jobs (backup, verify, restore, scans, vacuum) run one at a time in the background.

The page polls /api/jobs/<id> for the log. A job that is running when TDBM stops is shown as
"interrupted" next time.
"""
import json
import os
import threading
import time
import traceback

_lock = threading.Lock()


class JobError(Exception):
    pass


class Jobs:
    def __init__(self, store, audit):
        self.store = store
        self.audit = audit
        self.dir = store.path('jobs')
        self.current = None
        self._heavy = threading.Lock()
        for f in os.listdir(self.dir):
            if f.endswith('.json'):
                p = os.path.join(self.dir, f)
                try:
                    with open(p, encoding='utf-8') as fh:
                        j = json.load(fh)
                    if j.get('state') == 'running':
                        j['state'] = 'interrupted'
                        j['log'].append('[%s] TDBM stopped while this job was running.' % time.strftime('%H:%M:%S'))
                        self._save(j)
                except (OSError, ValueError):
                    pass

    def _save(self, j):
        p = os.path.join(self.dir, j['id'] + '.json')
        tmp = p + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(j, f, default=str)
        os.replace(tmp, p)

    def start(self, kind, title, user, fn, heavy=True, **kw):
        """fn(job, **kw) runs in a thread; job.say(text) logs, job.result is kept. Returns the job id."""
        if heavy and not self._heavy.acquire(blocking=False):
            cur = self.current
            raise JobError('Another job is running (%s). Wait for it to finish.' % (cur['title'] if cur else 'a job'))
        jid = time.strftime('j%Y%m%d-%H%M%S-') + '%03d' % (int(time.time() * 1000) % 1000)
        j = {'id': jid, 'kind': kind, 'title': title, 'user': user, 'state': 'running', 'started': time.time(),
             'log': [], 'result': None, 'progress': None}
        job = Job(j, self)
        if heavy:
            self.current = j
        self._save(j)

        def run():
            try:
                job.result = fn(job, **kw)
                j['state'] = 'done'
                job.say('Done.')
            except Exception as e:          # the job's log is where the admin sees what went wrong
                j['state'] = 'failed'
                j['error'] = str(e) or e.__class__.__name__
                job.say('FAILED: %s' % j['error'])
                if not isinstance(e, (JobError,)) and os.environ.get('TDBM_DEBUG'):
                    job.say(traceback.format_exc())
            finally:
                j['ended'] = time.time()
                j['result'] = job.result
                self._save(j)
                self.audit(user, 'job %s %s' % (kind, j['state']), {'title': title, 'job': jid, 'error': j.get('error')})
                if heavy:
                    self.current = None
                    self._heavy.release()
        threading.Thread(target=run, daemon=True, name='job-' + jid).start()
        return jid

    def get(self, jid):
        if self.current and self.current['id'] == jid:
            return self.current
        try:
            with open(os.path.join(self.dir, os.path.basename(jid) + '.json'), encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def list(self, limit=50):
        out = []
        for f in sorted(os.listdir(self.dir), reverse=True):
            if f.endswith('.json'):
                j = self.get(f[:-5])
                if j:
                    j = dict(j)
                    j['log'] = j['log'][-3:]
                    out.append(j)
            if len(out) >= limit:
                break
        # older job files beyond 300 are removed
        files = sorted(f for f in os.listdir(self.dir) if f.endswith('.json'))
        for f in files[:-300]:
            try:
                os.unlink(os.path.join(self.dir, f))
            except OSError:
                pass
        return out

    @property
    def busy(self):
        return self.current is not None


class Job:
    def __init__(self, j, jobs):
        self.j = j
        self.jobs = jobs
        self.result = None
        self._last = 0

    def say(self, text):
        self.j['log'].append('[%s] %s' % (time.strftime('%H:%M:%S'), text))
        if len(self.j['log']) > 3000:
            del self.j['log'][:500]
        if time.time() - self._last > 1:
            self._last = time.time()
            self.jobs._save(self.j)

    def progress(self, done, total, text=''):
        self.j['progress'] = {'done': done, 'total': total, 'text': text}

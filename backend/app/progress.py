"""Bounded progress snapshots for the existing synchronous upload endpoint."""

from threading import Lock
from time import monotonic

RETENTION_SECONDS = 3600
MAX_SESSIONS = 64


class AuditProgress:
    def __init__(self):
        self.lock = Lock()
        self.started = monotonic()
        self.finished = None
        self.active = {}
        self.completed = set()
        self.data = {'status': 'running', 'phase': 'upload', 'files': 0, 'file_number': 0,
                     'detected': 0, 'completed': 0, 'confirmed': 0, 'unconfirmed': 0, 'errors': 0,
                     'matched_without_terms': 0, 'incomplete': 0,
                     'links': {'processed': 0, 'pending': 0}}

    def update(self, **values):
        with self.lock:
            self.data.update(values)

    def start_file(self, position, filename):
        with self.lock:
            self.active.clear()
            self.completed.clear()
            self.data.update(phase='extraction', filename=filename, file_number=position, detected=0,
                             completed=0, confirmed=0, unconfirmed=0, errors=0, matched_without_terms=0, incomplete=0,
                             links={'processed': 0, 'pending': 0})

    def links(self, stats):
        with self.lock:
            self.data['links'] = {key: stats[key] for key in ('processed', 'pending')}

    def image(self, identifier, stage):
        with self.lock:
            if stage is None:
                self.active.pop(identifier, None)
            else:
                self.active[identifier] = stage

    def finish_image(self, identifier, *, confirmed, error, matched=False, incomplete=False):
        with self.lock:
            if identifier in self.completed:
                return
            self.completed.add(identifier)
            self.active.pop(identifier, None)
            self.data['completed'] += not incomplete
            self.data['confirmed'] += confirmed
            self.data['unconfirmed'] += not confirmed
            self.data['errors'] += error
            self.data['matched_without_terms'] += matched and not confirmed
            self.data['incomplete'] += incomplete

    def finish(self, *, result=None, message=None):
        with self.lock:
            self.finished = monotonic()
            self.active.clear()
            self.data.update(status='done' if result is not None else 'failed', phase='done')
            if result is not None:
                self.data['result'] = result
            if message:
                self.data['message'] = message

    def snapshot(self):
        with self.lock:
            return self.data | {'active': list(self.active.values()),
                                'seconds': int((self.finished or monotonic()) - self.started)}


_records = {}
_records_lock = Lock()


def _prune():
    expire_before = monotonic() - RETENTION_SECONDS
    for key, tracker in list(_records.items()):
        if tracker.finished is not None and tracker.finished < expire_before:
            del _records[key]


def start_progress(key):
    with _records_lock:
        _prune()
        if key in _records:
            raise ValueError('Идентификатор проверки уже используется.')
        if len(_records) >= MAX_SESSIONS:
            oldest = next((identity for identity, tracker in _records.items() if tracker.finished is not None), None)
            if oldest is None:
                raise ValueError('Слишком много одновременно отслеживаемых проверок.')
            del _records[oldest]
        _records[key] = tracker = AuditProgress()
        return tracker


def audit_progress(key):
    with _records_lock:
        _prune()
        tracker = _records.get(key)
    return tracker.snapshot() if tracker else None

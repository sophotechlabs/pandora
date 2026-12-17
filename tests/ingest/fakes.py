import dataclasses
from typing import ClassVar

from pandora.ingest import processor

INLINE_ROWS = []


class RecordingEventStore:
    def __init__(self, rows=None):
        if rows is None:
            rows = []
        self.rows = rows

    def insert(self, events):
        self.rows.extend(events)

    def reassign(self, project_id, episode_ids, issue_id):
        wanted = {str(episode_id) for episode_id in episode_ids}
        moved = [row for row in self.rows if row.episode_id in wanted]
        for row in moved:
            self.rows[self.rows.index(row)] = dataclasses.replace(
                row, issue_id=issue_id
            )
        return len(moved)

    def reassign_events(self, project_id, event_ids, issue_id):
        wanted = {str(event_id) for event_id in event_ids}
        moved = [row for row in self.rows if row.id in wanted]
        for row in moved:
            self.rows[self.rows.index(row)] = dataclasses.replace(
                row, issue_id=issue_id
            )
        return len(moved)

    def fetch(
        self, project_id, *, issue_id=None, episode_id=None, before=None, limit=100
    ):
        return list(self.rows)

    def search(self, project_id, tags, since, until, limit=100):
        return list(self.rows)

    def rewrite(self, project_id, events):
        by_id = {event.id: event for event in events}
        replaced = 0
        for index, row in enumerate(self.rows):
            if row.id in by_id:
                self.rows[index] = by_id[row.id]
                replaced += 1
        return replaced

    def delete(self, project_id, events):
        wanted = {event.id for event in events}
        before = len(self.rows)
        self.rows = [row for row in self.rows if row.id not in wanted]
        return before - len(self.rows)

    def prune(self, before):
        return 0

    def thin(self, issue_id, keep):
        return 0

    def empty_beyond(self, project_id, issue_id, keep):
        return 0

    def ensure_partitions(self, months_ahead=2):
        return None


class FailingEventStore(RecordingEventStore):
    def insert(self, events):
        raise RuntimeError("event store is unreachable")


class FlakyEventStore(RecordingEventStore):
    def __init__(self, rows=None, failures=1):
        super().__init__(rows)
        self.failures = failures

    def insert(self, events):
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("event store is unreachable")
        super().insert(events)


class InlineQueue:
    def publish(self, envelope_id):
        processor.process_envelope(envelope_id, store=RecordingEventStore(INLINE_ROWS))


class RecordingQueue:
    published: ClassVar[list[int]] = []

    def publish(self, envelope_id):
        RecordingQueue.published.append(envelope_id)

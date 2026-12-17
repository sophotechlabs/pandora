import datetime
import json

import pytest

from pandora.core import models as core_models
from pandora.events import store as events_store
from pandora.ingest import models as ingest_models
from pandora.ingest import processor, regroup, replay
from pandora.issues import models as issue_models
from tests.ingest import fakes

RECEIVED_AT = datetime.datetime(2026, 8, 4, 19, 32, tzinfo=datetime.UTC)
STALE_HASH = "f" * 64
KEPT = 3

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def kept(settings):
    settings.PANDORA_ISSUE_COPIES = KEPT
    return settings


@pytest.fixture
def event_store(db):
    return events_store.get_store()


def payload(number, kind="ProgrammingError", padding=""):
    return {
        "event_id": f"{number:032x}",
        "level": "error",
        "timestamp": (RECEIVED_AT + datetime.timedelta(seconds=number)).isoformat(),
        "exception": {
            "values": [
                {"type": kind, "value": "no such column", "module": "app.services"}
            ]
        },
        "extra": {"padding": padding},
    }


def store_envelope(project, body, source=core_models.TokenSource.SDK):
    return ingest_models.RawEnvelope.objects.create(
        project=project,
        source=source,
        environment="p-mk1",
        payload=body,
        received_at=RECEIVED_AT,
    )


def deliver(project, body, store, source=core_models.TokenSource.SDK):
    envelope = store_envelope(project, body, source)
    processor.process_envelope(envelope.pk, store=store)
    envelope.refresh_from_db()
    return envelope


def flood(project, store, count, start=1, **kwargs):
    return [
        deliver(project, payload(number, **kwargs), store)
        for number in range(start, start + count)
    ]


def events_with_a_payload(project, event_store):
    rows = event_store.fetch(project.pk, limit=100)
    return sorted(int(row.extra["event_id"], 16) for row in rows if row.payload)


def numbers_with_a_payload():
    rows = ingest_models.RawEnvelope.objects.exclude(payload={}).order_by("pk")
    return [int(row.payload["event_id"], 16) for row in rows]


def stored_bytes(project, event_store):
    rows = list(ingest_models.RawEnvelope.objects.values_list("payload", flat=True))
    for event in event_store.fetch(project.pk, limit=100):
        rows.append({"payload": event.payload, "extra": event.extra})
    return sum(len(json.dumps(row)) for row in rows)


# what one issue may keep


def test_a_flood_keeps_only_the_newest_copies(project, event_store):
    """Should hold the newest copies in the inbox and in the store, and empty the rest."""
    flood(project, event_store, count=10)

    result = (numbers_with_a_payload(), events_with_a_payload(project, event_store))
    expected = ([8, 9, 10], [8, 9, 10])

    assert result == expected


def test_a_longer_flood_takes_no_more_room(project, event_store):
    """Should stop growing once the issue holds its copies."""
    flood(project, event_store, count=5, padding="x" * 20_000)
    before = stored_bytes(project, event_store)
    flood(project, event_store, count=20, start=6, padding="x" * 20_000)

    result = (stored_bytes(project, event_store) - before) / 20

    assert result < 100


def test_an_issue_within_its_copies_keeps_them_all(project, event_store):
    """Should leave a rare error exactly as it was stored."""
    flood(project, event_store, count=KEPT)

    result = (numbers_with_a_payload(), events_with_a_payload(project, event_store))
    expected = ([1, 2, 3], [1, 2, 3])

    assert result == expected


def test_a_flood_never_costs_another_issue_its_copies(project, event_store):
    """Should count copies per issue, so the rare one survives the noisy one."""
    deliver(project, payload(1, kind="RareError"), event_store)
    flood(project, event_store, count=10, start=2)

    result = (numbers_with_a_payload(), events_with_a_payload(project, event_store))
    expected = ([1, 9, 10, 11], [1, 9, 10, 11])

    assert result == expected


@pytest.mark.parametrize(
    "source", [core_models.TokenSource.LOG, core_models.TokenSource.OTLP]
)
def test_log_and_otlp_floods_are_held_to_the_same_count(project, event_store, source):
    """Should cover every door that stores one envelope per event."""
    for number in range(1, 7):
        deliver(project, payload(number), event_store, source=source)

    result = numbers_with_a_payload()
    expected = [4, 5, 6]

    assert result == expected


def test_a_resent_event_is_held_to_the_same_count(project, event_store):
    """Should not let one event id sent over and over pile up."""
    for _ in range(10):
        deliver(project, payload(1), event_store)

    result = (
        len(numbers_with_a_payload()),
        issue_models.Issue.objects.get().event_count,
    )
    expected = (KEPT, 1)

    assert result == expected


# what the flood must not change


def test_a_flood_is_still_counted_in_full(project, event_store):
    """Should count every event although it holds only some of them."""
    flood(project, event_store, count=10)

    issue = issue_models.Issue.objects.get()
    result = {
        "counted": issue.event_count,
        "events": len(event_store.fetch(project.pk, limit=100)),
        "envelopes_done": ingest_models.RawEnvelope.objects.filter(
            state=ingest_models.EnvelopeState.DONE
        ).count(),
    }
    expected = {"counted": 10, "events": 10, "envelopes_done": 10}

    assert result == expected


def test_a_failed_envelope_keeps_its_payload(project, event_store):
    """Should never empty what replay still has to read."""
    failed = store_envelope(project, payload(1))
    processor.process_envelope(failed.pk, store=fakes.FailingEventStore())
    flood(project, event_store, count=10, start=2)

    failed.refresh_from_db()
    result = (failed.state, failed.payload["event_id"])
    expected = (ingest_models.EnvelopeState.FAILED, f"{1:032x}")

    assert result == expected


def test_an_old_failure_replays_after_the_flood(project, event_store):
    """Should apply a late replay although newer copies already fill the issue."""
    failed = store_envelope(project, payload(1))
    processor.process_envelope(failed.pk, store=fakes.FailingEventStore())
    flood(project, event_store, count=10, start=2)

    report = replay.replay([ingest_models.EnvelopeState.FAILED], limit=10)

    result = (
        report.done,
        report.failed,
        issue_models.Issue.objects.get().event_count,
        len(numbers_with_a_payload()),
    )
    expected = (1, 0, 11, KEPT)

    assert result == expected


def test_an_alertmanager_envelope_is_never_emptied(token, am_fixture, event_store):
    """Should leave webhooks to their own retention, one covers many issues."""
    for _ in range(KEPT + 2):
        envelope = ingest_models.RawEnvelope.objects.create(
            project=token.project,
            source=core_models.TokenSource.AM,
            environment=token.environment,
            payload=am_fixture("firing_group"),
        )
        processor.process_envelope(envelope.pk, store=event_store)

    result = ingest_models.RawEnvelope.objects.exclude(payload={}).count()
    expected = KEPT + 2

    assert result == expected


def test_an_event_whose_issue_is_gone_empties_nothing_else(project, event_store):
    """Should not take every envelope without an issue for copies of one."""
    flood(project, event_store, count=KEPT)
    issue_models.Issue.objects.all().delete()
    deliver(project, payload(1), event_store)

    result = numbers_with_a_payload()
    expected = [1, 2, 3, 1]

    assert result == expected


def test_a_count_of_one_keeps_the_newest(project, event_store, settings):
    """Should hold the lowest setting without emptying the copy just written."""
    settings.PANDORA_ISSUE_COPIES = 1
    flood(project, event_store, count=4)

    result = numbers_with_a_payload()
    expected = [4]

    assert result == expected


# regrouping what is left


def test_regrouping_skips_the_emptied_copies(project, event_store):
    """Should read only the payloads it can use and call none unreadable."""
    flood(project, event_store, count=10)

    report = regroup.regroup_events(store=event_store)

    result = (report.envelopes, report.unreadable)
    expected = (KEPT, 0)

    assert result == expected


def test_a_flooded_issue_still_regroups_whole(project, event_store):
    """Should move every stored event with the copies that can still be read."""
    flood(project, event_store, count=10)
    issue = issue_models.Issue.objects.get()
    fresh_hash = issue.fingerprint_hash
    issue_models.Issue.objects.filter(pk=issue.pk).update(fingerprint_hash=STALE_HASH)

    regroup.regroup_events(store=event_store)

    regrouped = issue_models.Issue.objects.get()
    result = (regrouped.pk, regrouped.fingerprint_hash, regrouped.event_count)
    expected = (issue.pk, fresh_hash, 10)

    assert result == expected

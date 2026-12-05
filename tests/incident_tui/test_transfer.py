from dataclasses import replace

from apps.incident_tui.fixture import Demo, fixture_id
from apps.incident_tui.graph import ARROW, Canvas, Layout, offset, spark
from apps.incident_tui.transfer import TRAVEL_SECONDS, Playback, transfers


def activities():
    return Demo().cases[fixture_id(1)].activity


def test_only_verified_roles_and_ids_can_make_a_moving_edge():
    records = activities()
    confirmed = next(
        event for event in records if event.stage == "diagnosis" and not event.inferred
    )
    inferred = next(event for event in records if event.stage == "diagnosis" and event.inferred)
    wrong = replace(confirmed, edge=("Worker", "Diagnostic"))
    missing = replace(confirmed, message=None)
    playback = Playback()
    playback.observe(())
    playback.observe(transfers((inferred, wrong, missing)))
    assert playback.frame(5) == (None, None)
    (projected,) = transfers((confirmed,))
    playback.observe(transfers((confirmed, inferred)))
    assert playback.frame(8) == (projected, 0)
    assert projected.returning and projected.route == ("Diagnostic", "Orchestrator")


def test_a_history_result_is_deduplicated_when_audit_and_later_polls_match():
    event = next(
        event
        for event in activities()
        if event.label == "Результат агента" and event.stage == "diagnosis"
    )
    history = replace(event, key=("history", event.message), kind="result", attempt=None)
    playback = Playback()
    playback.observe(())
    playback.observe(transfers((history,)))
    transfer, progress = playback.frame(1)
    assert transfer.event.key[0] == "history" and progress == 0
    playback.observe(transfers((history, event)))
    assert len(playback.recorded) == 1
    playback.observe(transfers(()))
    playback.observe(transfers((event,)))
    assert playback.frame(3) == (None, None)


def test_return_track_runs_from_agent_to_hub_and_outbound_runs_the_other_way():
    layout = Layout.board(94, False)
    paths = [layout.tracks["diagnosis", direction] for direction in (False, True)]
    assert spark(paths[0], 0)[1] < spark(paths[0], 1)[1]
    assert spark(paths[1], 0)[1] > spark(paths[1], 1)[1]
    assert set(paths[0]).isdisjoint(paths[1])
    for path in paths:
        canvas = Canvas(layout.width, layout.height)
        canvas.edge(path, "class:graph-link", arrow=True)
        end_x, end_y = path[-1]
        assert canvas.cells[end_y][end_x][1] == ARROW[offset(path[-2], path[-1])]


def test_pause_freezes_presentation_and_step_uses_existing_record():
    playback = Playback()
    playback.observe(transfers(activities()))
    assert playback.frame(0) == (None, None)  # Initial data doesn't create live traffic.
    playback.replay()
    route, fraction = playback.frame(10)
    assert route == playback.recorded[0] and fraction == 0
    playback.toggle_pause(10.3)
    assert playback.frame(20) == playback.frame(40)
    playback.toggle_pause(40)
    assert playback.frame(40.2)[1] > 0.3 / TRAVEL_SECONDS
    playback.step(40.4)
    assert playback.frame(100) == (playback.recorded[1], None)
    playback.live()
    assert playback.frame(101) == (None, None)


def test_reduced_motion_never_starts_a_moving_frame():
    playback = Playback(motion=False)
    playback.observe(())
    playback.observe(transfers(activities()))
    assert playback.frame(0) == (None, None)
    playback.step(1)
    assert playback.frame(3) == (playback.recorded[0], None)
    playback.toggle_pause(4)
    assert playback.frame(100) == (playback.recorded[0], None)

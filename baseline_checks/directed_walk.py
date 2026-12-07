from pathlib import Path
from tempfile import TemporaryDirectory

from reading_room import reader, routing
from reading_room.edition import seal_issue
from reading_room.fixtures import write_fixtures, write_station
from reading_room.supply import SupplyStation
from reading_room.wire import load_mailbox

with TemporaryDirectory() as directory:
    root = Path(directory)
    write_fixtures(root / "inputs")
    station = root / "images"
    write_station(station)
    with SupplyStation(station, root / "requests.log") as server:
        edition = seal_issue(
            load_mailbox(root / "inputs" / "issue_revised_map.json"),
            root / "edition",
            base_url=server.base_url,
        )
    route = reader.plan(edition, edition.letter("letter_a"), "A-101", mode=routing.STEP_FREE)
    steps = {(step.edge.u, step.edge.v) for step in route.steps}
    assert not route.has_stairs
    assert ("lobby", "west_corridor") not in steps
    assert ("east_corridor", "venue") in steps
print("The revised one-way evidence is consumed by the offline step-free route.")

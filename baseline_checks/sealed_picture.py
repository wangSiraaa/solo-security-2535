from pathlib import Path
from tempfile import TemporaryDirectory

from reading_room import reader
from reading_room.edition import load_edition, seal_issue
from reading_room.fixtures import write_fixtures, write_station
from reading_room.supply import SupplyStation
from reading_room.wire import load_mailbox

with TemporaryDirectory() as directory:
    root = Path(directory)
    write_fixtures(root / "inputs")
    station = root / "images"
    write_station(station)
    with SupplyStation(station, root / "requests.log") as server:
        seal_issue(
            load_mailbox(root / "inputs" / "issue.json"),
            root / "edition",
            base_url=server.base_url,
        )
        assert all(x["path"].startswith("/public/") for x in server.log.entries())
    edition = load_edition(root / "edition")
    assert edition.asset("letter_a::promo_a").provenance == "inline"
    assert edition.asset("letter_b::promo_b").substituted
    assert "<img" in reader.render_letter_html(edition, edition.letter("letter_a"))
print("An offline reopened edition retains the separate embedded picture and substitute.")

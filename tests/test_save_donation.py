import hashlib
import os
import uuid
import zipfile
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.api import server
from backend.core.save_donation import (
    describe_donation_save,
    list_donation_candidates,
    prepare_donation,
)

META = b'version="Corvus v4.2.4"\nname="Synthetic Union"\ndate="2250.01.01"\n'
SINGLE = b'player=\n{\n\t{\n\t\tname="Alice"\n\t\tcountry=0\n\t}\n}\n'
MULTI = (
    b"player=\n{\n"
    b'\t{\n\t\tname="Bob {the} \\"Great\\""\n\t\tcountry=0\n\t}\n'
    b'\t{\n\t\tname="Carol"\n\t\tcountry=3\n\t}\n'
    b"}\n"
)
BODY = b'country=\n{\n\t0=\n\t{\n\t\tname="Alice"\n\t\tships=12\n\t}\n}\n'


def make_save(path, players=SINGLE, *, mtime=None):
    gamestate = b'version="Corvus v4.2.4"\ndate="2250.01.01"\n' + players + BODY
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("meta", META)
        archive.writestr("gamestate", gamestate)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return gamestate


def staged(tmp_path):
    folder = tmp_path / "staging"
    folder.mkdir(exist_ok=True)
    return folder / f"{uuid.uuid4()}.sav"


def test_describes_players_and_lists_campaign_newest_first(tmp_path):
    campaign = tmp_path / "campaign_123"
    campaign.mkdir()
    make_save(campaign / "2250.01.01.sav", mtime=1000)
    make_save(campaign / "2251.01.01.sav", MULTI, mtime=2000)
    (campaign / "broken.sav").write_bytes(b"not a zip")
    info = describe_donation_save(campaign / "2251.01.01.sav")
    assert info["playerCount"] == 2 and info["multiplayer"] is True
    assert info["empireName"] == "Synthetic Union" and info["gameVersion"] == "Corvus v4.2.4"
    listed = list_donation_candidates(campaign / "2250.01.01.sav")
    assert listed["campaign"] == "campaign_123"
    assert [s["filename"] for s in listed["saves"]] == ["2251.01.01.sav", "2250.01.01.sav"]
    assert listed["saves"][1]["multiplayer"] is False


def test_prepared_copy_replaces_only_player_names(tmp_path):
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    source = campaign / "mp.sav"
    original = make_save(source, MULTI)
    destination = staged(tmp_path)
    result = prepare_donation(source, destination, campaign_folder=campaign)
    with zipfile.ZipFile(destination) as archive:
        assert archive.read("meta") == META
        gamestate = archive.read("gamestate")
    assert b'name="Player 1"' in gamestate and b'name="Player 2"' in gamestate
    assert b"Bob" not in gamestate and b"Carol" not in gamestate
    # Everything outside the player block is untouched, including an empire
    # name that happens to equal a player name.
    assert gamestate.endswith(BODY)
    assert gamestate.split(b"player=")[0] == original.split(b"player=")[0]
    assert result["sha256"] == hashlib.sha256(destination.read_bytes()).hexdigest()
    assert result["sizeBytes"] == destination.stat().st_size
    assert result["playerCount"] == 2 and "path" not in result
    # The same save always gives the same bytes, so duplicates can be detected.
    again = staged(tmp_path)
    assert prepare_donation(source, again, campaign_folder=campaign)["sha256"] == result["sha256"]


def test_prepare_refuses_other_folders_bad_destinations_and_unreadable_saves(tmp_path):
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    make_save(campaign / "a.sav")
    make_save(other / "b.sav")
    with pytest.raises(ValueError, match="loaded campaign"):
        prepare_donation(other / "b.sav", staged(tmp_path), campaign_folder=campaign)
    with pytest.raises(ValueError, match="destination"):
        prepare_donation(campaign / "a.sav", tmp_path / "x.sav", campaign_folder=campaign)
    existing = staged(tmp_path)
    existing.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        prepare_donation(campaign / "a.sav", existing, campaign_folder=campaign)
    assert existing.read_bytes() == b"keep"
    make_save(campaign / "noplayers.sav", b"")
    destination = staged(tmp_path)
    with pytest.raises(ValueError, match="player list"):
        prepare_donation(campaign / "noplayers.sav", destination, campaign_folder=campaign)
    assert not destination.exists()


BARE = (
    b"player=\n{\n"
    b'\t{\n\t\tname="Dave"\n\t\tcountry=0\n\t}\n'
    b"\t{\n\t\tname=Erin\n\t\tcountry=2\n\t}\n"
    b"}\n"
)
NAMELESS = b'player=\n{\n\t{\n\t\tname="Fay"\n\t\tcountry=0\n\t}\n\t{\n\t\tcountry=4\n\t}\n}\n'


def test_prepare_refuses_player_lists_it_cannot_fully_redact(tmp_path):
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    for name, players in (("bare.sav", BARE), ("nameless.sav", NAMELESS)):
        make_save(campaign / name, players)
        # Every entry counts as a player, so the preview still warns about multiplayer.
        assert describe_donation_save(campaign / name)["playerCount"] == 2
        destination = staged(tmp_path)
        with pytest.raises(ValueError, match="player list"):
            prepare_donation(campaign / name, destination, campaign_folder=campaign)
        assert not destination.exists()


def test_prepare_refuses_a_save_changed_since_the_preview_and_links(tmp_path):
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    source = campaign / "ironman.sav"
    make_save(source, mtime=1000)
    preview = describe_donation_save(source)
    make_save(source, MULTI, mtime=2000)
    destination = staged(tmp_path)
    with pytest.raises(ValueError, match="changed since"):
        prepare_donation(
            source,
            destination,
            campaign_folder=campaign,
            expected_size=preview["sizeBytes"],
            expected_modified_at=preview["modifiedAt"],
        )
    assert not destination.exists()
    current = describe_donation_save(source)
    assert prepare_donation(
        source,
        staged(tmp_path),
        campaign_folder=campaign,
        expected_size=current["sizeBytes"],
        expected_modified_at=current["modifiedAt"],
    )["multiplayer"]
    other = tmp_path / "other"
    other.mkdir()
    make_save(other / "elsewhere.sav")
    (campaign / "link.sav").symlink_to(other / "elsewhere.sav")
    listed = list_donation_candidates(source)
    assert [s["filename"] for s in listed["saves"]] == ["ironman.sav"]
    with pytest.raises(ValueError, match="loaded campaign"):
        prepare_donation(campaign / "link.sav", staged(tmp_path), campaign_folder=campaign)


def test_endpoints_require_auth_and_stay_in_the_loaded_campaign(monkeypatch, tmp_path):
    monkeypatch.setenv(server.ENV_API_TOKEN, "donation-test")
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    make_save(campaign / "a.sav")
    outside = tmp_path / "outside.sav"
    make_save(outside)
    app = server.create_app()
    app.state.companion = SimpleNamespace(is_loaded=True, save_path=campaign / "a.sav")
    auth = {"Authorization": "Bearer donation-test"}
    with TestClient(app) as client:
        assert client.get("/api/save-donations/candidates").status_code == 401
        listed = client.get("/api/save-donations/candidates", headers=auth).json()
        assert [s["filename"] for s in listed["saves"]] == ["a.sav"]
        destination = staged(tmp_path)
        body = {"path": str(campaign / "a.sav"), "destination": str(destination)}
        assert client.post("/api/save-donations/prepare", json=body).status_code == 401
        prepared = client.post("/api/save-donations/prepare", json=body, headers=auth)
        assert prepared.status_code == 200 and destination.exists()
        assert prepared.json()["sizeBytes"] == destination.stat().st_size
        body = {"path": str(outside), "destination": str(staged(tmp_path))}
        refused = client.post("/api/save-donations/prepare", json=body, headers=auth)
        assert refused.status_code == 409


def test_corpus_helper_pages_verifies_and_stores_each_donation_separately(tmp_path):
    import io
    import json

    from scripts import fetch_donated_saves as corpus

    data = b"PK\x03\x04donated"
    entry = {
        "id": "00000000-0000-4000-8000-000000000001",
        "sha256": hashlib.sha256(data).hexdigest(),
        "sizeBytes": len(data),
        "note": "late game",
        "multiplayer": False,
    }
    pages = {
        "": {"donations": [entry], "next": "c1"},
        "c1": {
            "donations": [{**entry, "id": "00000000-0000-4000-8000-000000000002"}],
            "next": None,
        },
    }

    class Response(io.BytesIO):
        headers = SimpleNamespace(get_content_type=lambda: "application/octet-stream")

    def open_(request, timeout):
        url = request.full_url
        if "/download" in url:
            return Response(data)
        cursor = url.split("after=")[1] if "after=" in url else ""
        return Response(json.dumps(pages[cursor]).encode())

    opener = SimpleNamespace(open=open_)
    donations = corpus.list_donations({}, opener)
    assert [d["id"][-1] for d in donations] == ["1", "2"]
    target, new = corpus.download(donations[0], tmp_path, {}, opener)
    assert new and target == tmp_path / entry["id"] / f"{entry['id']}.sav"
    assert corpus.download(donations[0], tmp_path, {}, opener) == (target, False)
    with pytest.raises(ValueError):
        corpus.validate({**entry, "id": "../../escape"})
    bad = {**donations[1], "sha256": "0" * 64}
    with pytest.raises(ValueError, match="checksum"):
        corpus.download(bad, tmp_path, {}, opener)
    assert not list((tmp_path / bad["id"]).iterdir())

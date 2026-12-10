"""Public Discord /ask isolation and authoritative empire_name on /api/chat."""

import json
from types import SimpleNamespace

from fastapi.testclient import TestClient

import backend.api.server as server
from backend.core.advisor_providers import AdvisorGenerationResult
from backend.core.companion import Companion
from backend.core.database import GameDatabase
from backend.core.history import compute_save_id

HEADERS = {"Authorization": "Bearer public-isolation-test"}


class RecordingGenerator:
    def __init__(self):
        self.prompts: list[str] = []

    def generate(self, **kwargs):
        self.prompts.append(kwargs["user_prompt"])
        return AdvisorGenerationResult(
            text="Strategic summary ready.",
            model=kwargs.get("model") or "test/strategist",
            requested_model="test/strategist",
            provider="custom",
        )


def test_stateless_public_chat_isolates_private_history_and_returns_authoritative_empire_name(
    monkeypatch, tmp_path
):
    monkeypatch.setenv(server.ENV_API_TOKEN, "public-isolation-test")
    monkeypatch.setenv("STELLARIS_DB_PATH", str(tmp_path / "legacy.db"))

    generator = RecordingGenerator()
    companion = Companion(
        auto_precompute=False,
        advisor_provider="custom",
        advisor_model="test/strategist",
        advisor_base_url="http://127.0.0.1:8080/v1",
        advisor_generator=generator,
    )
    db = GameDatabase(tmp_path / "history.db")
    app = server.create_app()
    app.state.db = db
    app.state.companion = companion

    save_path = tmp_path / "terran.sav"
    save_path.write_text("fixture")
    save_id = compute_save_id(
        campaign_id="camp-1",
        player_id=1,
        empire_name="Terran Directorate",
        save_path=save_path,
    )
    db.create_session(
        save_id=save_id,
        save_path=str(save_path),
        empire_name="Terran Directorate",
        last_game_date="2285.04.01",
    )
    briefing = json.dumps(
        {
            "meta": {
                "campaign_id": "camp-1",
                "player_id": 1,
                "empire_name": "Terran Directorate",
                "date": "2285.04.01",
            },
            "economy": {"net_monthly": {"alloys": 42}},
        }
    )
    companion.extractor = SimpleNamespace(get_player_empire_id=lambda: 1)
    companion.apply_precomputed_briefing(
        save_path=save_path,
        briefing_json=briefing,
        game_date="2285.04.01",
        identity={},
        situation={},
        metadata={
            "campaign_id": "camp-1",
            "name": "Terran Directorate",
            "date": "2285.04.01",
        },
    )

    client = TestClient(app)
    secret_phrase = "SECRET_AMBUSH_AT_VEGA_99"

    # 1. Private Discord turn saves history and returns authoritative empire_name
    private_res = client.post(
        "/api/chat",
        headers=HEADERS,
        json={
            "message": f"Keep this quiet: {secret_phrase}",
            "session_key": "discord:u1:g1:c1",
            "language": "en",
        },
    )
    assert private_res.status_code == 200
    private_body = private_res.json()
    assert private_body["empire_name"] == "Terran Directorate"
    assert private_body["game_date"] == "2285.04.01"
    assert private_body["history_saved"] is True

    # 2. Public Discord turn on same empire/channel must NOT receive private history or save to DB
    public_res = client.post(
        "/api/chat",
        headers=HEADERS,
        json={
            "message": "Summarize our fleet status publicly.",
            "session_key": "discord-public:u1:g1:c1",
            "language": "en",
            "stateless_public": True,
        },
    )
    assert public_res.status_code == 200
    public_body = public_res.json()
    assert public_body["empire_name"] == "Terran Directorate"
    assert public_body["history_saved"] is False
    assert secret_phrase not in generator.prompts[-1]

    # Public turn must not create a persisted conversation in the campaign DB
    conversations = db.list_advisor_conversations(save_id)
    assert len(conversations) == 1

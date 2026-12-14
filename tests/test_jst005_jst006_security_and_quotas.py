from pathlib import Path
import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.routes import create_api_router
from backend.schemas import UserContext
from conversation import InMemoryStore, SQLiteConversationStore
from jester_core import (
    ContextBuilder,
    InMemoryQuotaService,
    OutputFilter,
    PersonaManager,
    SQLiteQuotaService,
)
from llm_provider import LLMConnectionError, MockProvider


TEST_JWT_SECRET = "jester-test-jwt-secret-key-minimum-32-bytes"
PERSONA_DIR = Path(__file__).resolve().parent.parent / "persona"


def make_jwt(user_id: str, secret: str = TEST_JWT_SECRET) -> str:
    return jwt.encode({"sub": user_id, "role": "authenticated"}, secret, algorithm="HS256")


@pytest.fixture
def secure_app(tmp_path):
    pm = PersonaManager(persona_dir=PERSONA_DIR)
    cb = ContextBuilder(persona_manager=pm, max_history_messages=10)
    provider = MockProvider(model="mock-qwen3.6", default_response="მასხარის გონებამახვილური პასუხი.")
    db_file = tmp_path / "jester_ai_test.sqlite"
    memory = SQLiteConversationStore(db_path=db_file)
    quota = SQLiteQuotaService(db_path=db_file, free_questions_limit=3, gift_questions_limit=5, enforce=True)
    flt = OutputFilter()

    app = FastAPI()
    router = create_api_router(
        persona_manager=pm,
        context_builder=cb,
        llm_provider=provider,
        memory=memory,
        output_filter=flt,
        quota_service=quota,
        jwt_secret=TEST_JWT_SECRET,
        require_jwt=True,
    )
    app.include_router(router)
    yield {
        "router": router,
        "client": TestClient(app),
        "provider": provider,
        "memory": memory,
        "quota": quota,
        "cb": cb,
        "db_file": db_file,
    }
    memory.close()
    quota.close()


# ==============================================================================
# JST-005: JWT Identity, Conversation Ownership, and Private Context Boundaries
# ==============================================================================


def test_jst005_jwt_verification_and_impersonation_prevention(secure_app):
    client = secure_app["client"]
    token_alice = make_jwt("user_alice")

    # 1. Missing JWT when require_jwt=True -> 401
    res_no_jwt = client.post("/api/chat", json={"user_id": "user_alice", "message": "გამარჯობა"})
    assert res_no_jwt.status_code == 401
    assert res_no_jwt.json()["detail"]["error"] == "MISSING_JWT"

    # 2. Invalid JWT -> 401
    res_bad_jwt = client.post(
        "/api/chat",
        headers={"Authorization": "Bearer invalid.jwt.token"},
        json={"user_id": "user_alice", "message": "გამარჯობა"},
    )
    assert res_bad_jwt.status_code == 401
    assert res_bad_jwt.json()["detail"]["error"] == "INVALID_JWT"

    # 3. Identity mismatch (Alice's JWT trying to impersonate Bob in payload.user_id) -> 403
    res_impersonate = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {token_alice}"},
        json={"user_id": "user_bob", "message": "გამარჯობა"},
    )
    assert res_impersonate.status_code == 403
    assert res_impersonate.json()["detail"]["error"] == "USER_IDENTITY_MISMATCH"

    # 4. Quota check impersonation prevention -> 403
    res_quota_impersonate = client.get(
        "/api/quota/user_bob",
        headers={"Authorization": f"Bearer {token_alice}"},
    )
    assert res_quota_impersonate.status_code == 403
    assert res_quota_impersonate.json()["detail"]["error"] == "USER_IDENTITY_MISMATCH"

    # 5. Matching JWT and user_id -> 200 OK
    res_ok = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {token_alice}"},
        json={"user_id": "user_alice", "message": "გამარჯობა, მასხარავ!"},
    )
    assert res_ok.status_code == 200
    assert res_ok.json()["usage"]["remaining_free_questions"] == 2


def test_jst005_conversation_ownership_enforcement(secure_app):
    client = secure_app["client"]
    token_alice = make_jwt("user_alice")
    token_bob = make_jwt("user_bob")

    # Alice starts a conversation
    res_alice = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {token_alice}"},
        json={"user_id": "user_alice", "message": "ეს ჩემი პირადი საუბარია."},
    )
    assert res_alice.status_code == 200
    conv_id = res_alice.json()["conversation_id"]

    # Alice can read her own conversation
    res_hist_alice = client.get(
        f"/api/conversations/{conv_id}",
        headers={"Authorization": f"Bearer {token_alice}"},
    )
    assert res_hist_alice.status_code == 200
    assert len(res_hist_alice.json()["messages"]) == 2

    # Bob CANNOT read Alice's conversation -> 403
    res_hist_bob = client.get(
        f"/api/conversations/{conv_id}",
        headers={"Authorization": f"Bearer {token_bob}"},
    )
    assert res_hist_bob.status_code == 403
    assert res_hist_bob.json()["detail"]["error"] == "CONVERSATION_OWNERSHIP_VIOLATION"

    # Bob CANNOT post a message into Alice's conversation -> 403 (and Bob's quota is untouched!)
    res_chat_bob = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {token_bob}"},
        json={
            "user_id": "user_bob",
            "conversation_id": conv_id,
            "message": "სხვის საუბარში შეჭრა",
        },
    )
    assert res_chat_bob.status_code == 403
    assert res_chat_bob.json()["detail"]["error"] == "CONVERSATION_OWNERSHIP_VIOLATION"

    bob_quota = client.get("/api/quota/user_bob", headers={"Authorization": f"Bearer {token_bob}"}).json()
    assert bob_quota["remaining_free_questions"] == 3

    # Bob CANNOT delete Alice's conversation -> 403
    res_del_bob = client.delete(
        f"/api/conversations/{conv_id}",
        headers={"Authorization": f"Bearer {token_bob}"},
    )
    assert res_del_bob.status_code == 403
    assert res_del_bob.json()["detail"]["error"] == "CONVERSATION_OWNERSHIP_VIOLATION"


def test_jst005_private_context_boundaries(secure_app):
    cb: ContextBuilder = secure_app["cb"]

    user_ctx = UserContext(
        name="ნინო",
        birth_date="1995-07-19",
        zodiac="კირჩხიბი",
        daily_energy=77,
        custom_attributes={
            "city": "თბილისი",
            "birth_time": "14:25:00",
            "birth_timezone": "Asia/Tbilisi",
            "latitude": 41.7151,
            "longitude": 44.8271,
            "astro_private": {"sun_lon": 116.42},
            "houses": [10.0, 40.0],
            "email": "nino@private.ge",
            "jwt_token": "secret.jwt",
        },
    )

    formatted = cb.format_sovereign_context(user_ctx)
    # Safe signals are included
    assert "ნინო" in formatted
    assert "კირჩხიბი" in formatted
    assert "77 / 100" in formatted
    assert "თბილისი" in formatted

    # Private birth records, coordinates, and PII are strictly excluded
    assert "1995-07-19" not in formatted
    assert "14:25:00" not in formatted
    assert "41.7151" not in formatted
    assert "44.8271" not in formatted
    assert "116.42" not in formatted
    assert "nino@private.ge" not in formatted
    assert "secret.jwt" not in formatted


# ==============================================================================
# JST-006: Persistent Chat History, 3+5 Quotas, Idempotency, and Refund
# ==============================================================================


def test_jst006_three_plus_five_quota_lifecycle(secure_app):
    client = secure_app["client"]
    user_id = "user_quota_3_plus_5"
    headers = {"Authorization": f"Bearer {make_jwt(user_id)}"}

    # Cannot claim gift BEFORE exhausting initial 3 questions -> 400
    early_claim = client.post(f"/api/quota/{user_id}/claim-gift", headers=headers)
    assert early_claim.status_code == 400
    assert early_claim.json()["detail"]["error"] == "GIFT_NOT_ELIGIBLE"

    # Consume initial 3 free questions
    for expected_remaining in (2, 1, 0):
        res = client.post(
            "/api/chat",
            headers=headers,
            json={"user_id": user_id, "message": f"საწყისი კითხვა (დარჩა {expected_remaining})"},
        )
        assert res.status_code == 200
        usage = res.json()["usage"]
        assert usage["remaining_free_questions"] == expected_remaining
        if expected_remaining == 0:
            assert usage["gift_available"] is True
            assert usage["gift_claimed"] is False

    # 4th question before claiming gift is blocked with 402 and advertises gift_available=True
    res_blocked = client.post(
        "/api/chat",
        headers=headers,
        json={"user_id": user_id, "message": "მეოთხე კითხვა საჩუქრამდე"},
    )
    assert res_blocked.status_code == 402
    body_402 = res_blocked.json()
    assert body_402["error"] == "QUOTA_EXCEEDED"
    assert body_402["gift_available"] is True
    assert body_402["gift_claimed"] is False
    assert body_402["gift_questions_amount"] == 5

    # Claim the one-time 5 gift questions
    claim_res = client.post(f"/api/quota/{user_id}/claim-gift", headers=headers)
    assert claim_res.status_code == 200
    claim_data = claim_res.json()
    assert claim_data["allowed"] is True
    assert claim_data["remaining_free_questions"] == 5
    assert claim_data["gift_claimed"] is True
    assert claim_data["gift_available"] is False

    # Calling claim-gift a second time is idempotent and does NOT add another +5
    claim_again = client.post(f"/api/quota/{user_id}/claim-gift", headers=headers)
    assert claim_again.status_code == 200
    assert claim_again.json()["remaining_free_questions"] == 5

    # Consume all 5 gift questions (turns 4 through 8)
    for expected_remaining in (4, 3, 2, 1, 0):
        res = client.post(
            "/api/chat",
            headers=headers,
            json={"user_id": user_id, "message": f"საჩუქრის კითხვა (დარჩა {expected_remaining})"},
        )
        assert res.status_code == 200
        assert res.json()["usage"]["remaining_free_questions"] == expected_remaining
        assert res.json()["usage"]["gift_claimed"] is True
        assert res.json()["usage"]["gift_available"] is False

    # 9th question is blocked with 402 and gift_available=False
    res_final_block = client.post(
        "/api/chat",
        headers=headers,
        json={"user_id": user_id, "message": "მეცხრე კითხვა"},
    )
    assert res_final_block.status_code == 402
    assert res_final_block.json()["gift_available"] is False
    assert res_final_block.json()["gift_claimed"] is True


def test_jst006_idempotency_and_refund_and_persistence(secure_app):
    client = secure_app["client"]
    provider = secure_app["provider"]
    db_file = secure_app["db_file"]
    user_id = "user_idem_persist"
    headers = {"Authorization": f"Bearer {make_jwt(user_id)}"}

    # 1. Idempotency key prevents duplicate LLM call and duplicate quota deduction
    res1 = client.post(
        "/api/chat",
        headers=headers,
        json={
            "user_id": user_id,
            "message": "იდემპოტენტური კითხვა",
            "idempotency_key": "idem-key-001",
        },
    )
    assert res1.status_code == 200
    conv_id = res1.json()["conversation_id"]
    assert res1.json()["usage"]["remaining_free_questions"] == 2

    # Retry with exact same idempotency_key -> still 2 remaining!
    res1_retry = client.post(
        "/api/chat",
        headers=headers,
        json={
            "user_id": user_id,
            "message": "იდემპოტენტური კითხვა",
            "idempotency_key": "idem-key-001",
        },
    )
    assert res1_retry.status_code == 200
    assert res1_retry.json()["conversation_id"] == conv_id
    assert res1_retry.json()["usage"]["remaining_free_questions"] == 2

    # 2. Provider failure automatically releases reservation (no quota lost)
    provider.simulated_error = LLMConnectionError("Connection lost", provider="mock")
    res_fail = client.post(
        "/api/chat",
        headers=headers,
        json={"user_id": user_id, "conversation_id": conv_id, "message": "წარუმატებელი კითხვა"},
    )
    assert res_fail.status_code == 503
    provider.simulated_error = None

    quota_after_fail = client.get(f"/api/quota/{user_id}", headers=headers).json()
    assert quota_after_fail["remaining_free_questions"] == 2

    # 3. Explicit refund restores 1 committed turn (2 -> 3)
    refund_res = client.post(f"/api/quota/{user_id}/refund", headers=headers)
    assert refund_res.status_code == 200
    assert refund_res.json()["remaining_free_questions"] == 3

    # 4. Verify SQLite persistence across new store instances (simulated restart)
    reopened_memory = SQLiteConversationStore(db_path=db_file)
    reopened_quota = SQLiteQuotaService(db_path=db_file, free_questions_limit=3, gift_questions_limit=5)
    try:
        assert reopened_memory.get_owner(conv_id) == user_id
        persisted_history = reopened_memory.get_history(conv_id)
        assert len(persisted_history) == 2
        assert persisted_history[0]["content"] == "იდემპოტენტური კითხვა"
        cached = reopened_quota.get_idempotent_response(user_id, "idem-key-001")
        assert cached is not None
        assert cached["conversation_id"] == conv_id
    finally:
        reopened_memory.close()
        reopened_quota.close()


def test_paid_pack_grant_promo_toggle_and_sse_streaming(secure_app):
    client = secure_app["client"]
    user_id = "user_wallet_stream"
    headers = {"Authorization": f"Bearer {make_jwt(user_id)}"}

    # 1. Stream 1st question via /api/chat/stream SSE
    with client.stream(
        "POST",
        "/api/chat/stream",
        headers=headers,
        json={"user_id": user_id, "message": "პირველი სტრიმ კითხვა"},
    ) as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())
        assert '"type": "meta"' in body
        assert '"type": "delta"' in body
        assert '"type": "done"' in body
        assert '"remaining_free_questions": 2' in body

    # 2. Grant +5 paid pack idempotently (2 + 5 = 7 remaining)
    g1 = client.post(
        f"/api/quota/{user_id}/grant-paid",
        headers=headers,
        json={"questions": 5, "idempotency_key": "pack-001"},
    )
    assert g1.status_code == 200
    assert g1.json()["paid_credits"] == 5
    assert g1.json()["remaining_free_questions"] == 7

    g2 = client.post(
        f"/api/quota/{user_id}/grant-paid",
        headers=headers,
        json={"questions": 5, "idempotency_key": "pack-001"},
    )
    assert g2.status_code == 200
    assert g2.json()["paid_credits"] == 5
    assert g2.json()["remaining_free_questions"] == 7

    # 3. Promo gift toggle disables claim-gift when promo_gift_enabled=False
    promo_off = InMemoryQuotaService(free_questions_limit=3, gift_questions_limit=5, promo_gift_enabled=False)
    promo_off.set_usage(user_id, 3)
    import asyncio
    decision_off = asyncio.run(promo_off.check_access(user_id))
    assert decision_off.promo_gift_enabled is False
    assert decision_off.gift_available is False
    with pytest.raises(ValueError):
        asyncio.run(promo_off.claim_gift(user_id))

def test_stream_disconnect_releases_unspent_question(secure_app):
    import asyncio

    from backend.schemas import ChatRequest

    user_id = "isolated_stream_disconnect"
    quota = secure_app["quota"]
    router = secure_app["router"]
    endpoint = next(route.endpoint for route in router.routes if route.path == "/api/chat/stream")

    async def check():
        response = await endpoint(
            ChatRequest(user_id=user_id, message="A test question"),
            jwt_user_id=user_id,
            idempotency_header=None,
        )
        meta = await anext(response.body_iterator)
        assert '"type": "meta"' in meta
        assert (await quota.check_access(user_id)).remaining_free_questions == 2

        await response.body_iterator.aclose()
        assert (await quota.check_access(user_id)).remaining_free_questions == 3

    asyncio.run(check())


@pytest.mark.parametrize("stream", [False, True])
def test_numeric_compatibility_stays_in_compare(secure_app, monkeypatch, stream):
    import json

    async def provider_must_not_run(*args, **kwargs):
        raise AssertionError("The model must not invent a score")

    monkeypatch.setattr(secure_app["provider"], "chat", provider_must_not_run)
    monkeypatch.setattr(secure_app["provider"], "stream_chat", provider_must_not_run)
    user_id = "qa_compatibility_guard"
    headers = {"Authorization": f"Bearer {make_jwt(user_id)}"}
    route = "/api/chat/stream" if stream else "/api/chat"
    result = secure_app["client"].post(
        route,
        headers=headers,
        json={"user_id": user_id, "message": "რამდენი პროცენტით ვეწყობი ამ ადამიანს?"},
    )
    assert result.status_code == 200
    if stream:
        events = [json.loads(line[6:]) for line in result.text.splitlines() if line.startswith("data: ")]
        assert [event["type"] for event in events] == ["meta", "delta", "done"]
        done = events[-1]
        assert events[1]["content"] == done["response"]
    else:
        done = result.json()
    assert done["model"] == "compatibility-guard"
    assert "შედარების გვერდზე" in done["response"]
    assert not any(c.isdecimal() or c == "%" for c in done["response"])

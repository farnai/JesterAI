import json
import time
import uuid
from typing import Optional
import jwt
from anyio import CancelScope
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import JSONResponse, StreamingResponse

from .schemas import (
    ChatRequest,
    ChatResponse,
    ConversationHistoryResponse,
    GrantPaidQuotaRequest,
    HealthResponse,
    MessageItem,
    PersonaResponse,
    QuotaExceededResponse,
    QuotaStatusResponse,
    UsageInfo,
)
from conversation import ConversationMemory
from jester_core import ContextBuilder, OutputFilter, PersonaManager
from jester_core.compatibility_guard import comparison_score_reply
from jester_core.observability import log_request_audit
from jester_core.quota import EntitlementService
from llm_provider import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMProvider,
    LLMProviderError,
    LLMRateLimitError,
    LLMRequest,
    LLMResponse,
    LLMResponseMalformedError,
    LLMTimeoutError,
)


def create_api_router(
    persona_manager: PersonaManager,
    context_builder: ContextBuilder,
    llm_provider: LLMProvider,
    memory: ConversationMemory,
    output_filter: OutputFilter,
    quota_service: EntitlementService,
    api_key: Optional[str] = "",
    require_auth: bool = False,
    jwt_secret: Optional[str] = "",
    require_jwt: bool = False,
) -> APIRouter:
    # Fail fast at startup if authentication is required but no key is configured
    if require_auth and not (api_key and api_key.strip()):
        raise ValueError(
            "Security configuration error: require_auth=True requires a non-empty JESTER_API_KEY. "
            "Refusing to start in an insecure or misconfigured state."
        )
    if require_jwt and not (jwt_secret and jwt_secret.strip()):
        raise ValueError(
            "Security configuration error: require_jwt=True requires a non-empty jwt_secret."
        )

    router = APIRouter(prefix="/api")

    def verify_auth(x_jester_api_key: Optional[str] = None):
        if not require_auth:
            return
        if not api_key or not api_key.strip():
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={"error": "CONFIG_ERROR", "message": "სერვისის ავტორიზაციის გასაღები კონფიგურირებული არაა."},
            )
        if not x_jester_api_key or x_jester_api_key != api_key:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"error": "UNAUTHORIZED", "message": "ავტორიზაცია ვერ მოხერხდა: არასწორი ან არარსებული API გასაღები."},
            )

    def auth_guard(x_jester_api_key: Optional[str] = Header(default=None, alias="X-Jester-API-Key")):
        verify_auth(x_jester_api_key)
        return x_jester_api_key

    def resolve_jwt_user(
        authorization: Optional[str] = Header(default=None, alias="Authorization"),
    ) -> Optional[str]:
        if not authorization:
            if require_jwt:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail={"error": "MISSING_JWT", "message": "საჭიროა მომხმარებლის JWT ტოკენი."},
                )
            return None

        parts = authorization.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"error": "INVALID_JWT", "message": "არასწორი Authorization Bearer ფორმატი."},
            )

        token = parts[1].strip()
        secret = (jwt_secret or "").strip()
        if not secret:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"error": "JWT_NOT_CONFIGURED", "message": "JWT ვერიფიკაციის გასაღები კონფიგურირებული არაა."},
            )
        try:
            claims = jwt.decode(
                token,
                secret,
                algorithms=["HS256", "RS256", "ES256"],
                options={"verify_aud": False},
            )
        except jwt.PyJWTError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"error": "INVALID_JWT", "message": "არასწორი ან ვადაგასული JWT ტოკენი."},
            )

        sub = str(claims.get("sub") or claims.get("user_id") or "").strip()
        if not sub:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"error": "INVALID_JWT_SUBJECT", "message": "JWT ტოკენი არ შეიცავს მომხმარებლის იდენტიფიკატორს (sub)."},
            )
        return sub

    def enforce_user_identity(claimed_user_id: str, jwt_user_id: Optional[str]) -> str:
        clean_claimed = (claimed_user_id or "").strip()
        if jwt_user_id is not None:
            if clean_claimed and clean_claimed != jwt_user_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "error": "USER_IDENTITY_MISMATCH",
                        "message": "მომხმარებლის იდენტობა არ ემთხვევა ვერიფიცირებულ JWT ტოკენს.",
                    },
                )
            return jwt_user_id
        return clean_claimed

    def enforce_conversation_ownership(conversation_id: str, caller_user_id: Optional[str]) -> None:
        owner_id = memory.get_owner(conversation_id)
        if owner_id is None:
            return
        if caller_user_id is not None and caller_user_id != owner_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "CONVERSATION_OWNERSHIP_VIOLATION",
                    "message": "სხვისი საუბრის ისტორიაზე წვდომა აკრძალულია.",
                },
            )
        if require_jwt and caller_user_id != owner_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "CONVERSATION_OWNERSHIP_VIOLATION",
                    "message": "საუბრის მფლობელობა ვერ დადასტურდა.",
                },
            )

    @router.post(
        "/chat",
        response_model=ChatResponse,
        responses={402: {"model": QuotaExceededResponse}},
        dependencies=[Depends(auth_guard)],
    )
    async def chat_endpoint(
        payload: ChatRequest,
        jwt_user_id: Optional[str] = Depends(resolve_jwt_user),
        idempotency_header: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ):
        user_message = payload.message.strip()
        if not user_message:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"error": "BAD_REQUEST", "message": "Message cannot be empty."},
            )

        user_id = enforce_user_identity(payload.user_id, jwt_user_id)
        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"error": "BAD_REQUEST", "message": "user_id cannot be empty."},
            )

        conv_id = payload.conversation_id or str(uuid.uuid4())
        req_id = str(uuid.uuid4())[:8]

        # Enforce conversation ownership before any quota or LLM execution
        enforce_conversation_ownership(conv_id, user_id)

        # 0. IDEMPOTENCY CHECK (Prevent double-charging on retry)
        idem_key = (payload.idempotency_key or idempotency_header or "").strip()
        if idem_key:
            cached_resp = quota_service.get_idempotent_response(user_id, idem_key)
            if cached_resp is not None:
                return ChatResponse(**cached_resp)

        # 1. ATOMIC PRE-INFERENCE QUOTA RESERVATION (Race-free reservation)
        decision = await quota_service.reserve_quota(user_id)
        if not decision.allowed:
            log_request_audit(
                request_id=req_id,
                user_id=user_id,
                conversation_id=conv_id,
                provider=llm_provider.provider_name,
                model=llm_provider.model_name,
                latency_ms=0.0,
                prompt_tokens=0,
                completion_tokens=0,
                quota_status="blocked_paywall",
                remaining_free_questions=0,
                http_status=402,
                error="QUOTA_EXCEEDED",
            )
            paywall_response = QuotaExceededResponse(
                error="QUOTA_EXCEEDED",
                message=decision.rejection_message
                or "თქვენ ამოწურეთ 3 უფასო შეკითხვა. მასხარასთან საუბრის გასაგრძელებლად საჭიროა წვდომის განახლება.",
                user_id=user_id,
                remaining_free_questions=0,
                gift_available=decision.gift_available,
                gift_claimed=decision.gift_claimed,
                gift_questions_amount=decision.gift_questions_amount,
                paid_credits=decision.paid_credits,
                promo_gift_enabled=decision.promo_gift_enabled,
                upgrade_url="/billing/plans",
            )
            return JSONResponse(status_code=402, content=paywall_response.model_dump())

        # 2. Retrieve conversation history
        history = memory.get_history(conv_id)

        # 3. Assemble prompt context (System + Sovereign UserContext + Examples + History + Query)
        llm_messages = context_builder.build_llm_messages(
            current_message=user_message,
            history=history,
            include_examples=True,
            user_context=payload.user_context,
        )

        llm_request = LLMRequest(messages=llm_messages)

        # 4. Invoke LLM Provider with Failure Observability and Automatic Quota Release
        start_inference_time = time.perf_counter()
        try:
            score_reply = comparison_score_reply(user_message, payload.user_context)
            llm_response = (
                LLMResponse(content=score_reply, model="compatibility-guard", provider="jester", latency_ms=0)
                if score_reply is not None
                else await llm_provider.chat(llm_request)
            )
        except LLMConnectionError:
            await quota_service.release_quota(user_id)
            elapsed_ms = round((time.perf_counter() - start_inference_time) * 1000, 2)
            log_request_audit(
                request_id=req_id,
                user_id=user_id,
                conversation_id=conv_id,
                provider=llm_provider.provider_name,
                model=llm_provider.model_name,
                latency_ms=elapsed_ms,
                prompt_tokens=0,
                completion_tokens=0,
                quota_status="reservation_released",
                remaining_free_questions=decision.remaining_free_questions + 1,
                http_status=status.HTTP_503_SERVICE_UNAVAILABLE,
                error="PROVIDER_UNAVAILABLE",
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error": "PROVIDER_UNAVAILABLE",
                    "message": "სააზროვნო ძრავთან კავშირი შეწყდა.",
                    "provider": llm_provider.provider_name,
                    "retryable": True,
                },
            )
        except LLMTimeoutError:
            await quota_service.release_quota(user_id)
            elapsed_ms = round((time.perf_counter() - start_inference_time) * 1000, 2)
            log_request_audit(
                request_id=req_id,
                user_id=user_id,
                conversation_id=conv_id,
                provider=llm_provider.provider_name,
                model=llm_provider.model_name,
                latency_ms=elapsed_ms,
                prompt_tokens=0,
                completion_tokens=0,
                quota_status="reservation_released",
                remaining_free_questions=decision.remaining_free_questions + 1,
                http_status=status.HTTP_504_GATEWAY_TIMEOUT,
                error="PROVIDER_TIMEOUT",
            )
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail={
                    "error": "PROVIDER_TIMEOUT",
                    "message": "პასუხის მოლოდინის დრო ამოიწურა.",
                    "provider": llm_provider.provider_name,
                },
            )
        except LLMAuthenticationError:
            await quota_service.release_quota(user_id)
            elapsed_ms = round((time.perf_counter() - start_inference_time) * 1000, 2)
            log_request_audit(
                request_id=req_id,
                user_id=user_id,
                conversation_id=conv_id,
                provider=llm_provider.provider_name,
                model=llm_provider.model_name,
                latency_ms=elapsed_ms,
                prompt_tokens=0,
                completion_tokens=0,
                quota_status="reservation_released",
                remaining_free_questions=decision.remaining_free_questions + 1,
                http_status=status.HTTP_502_BAD_GATEWAY,
                error="PROVIDER_AUTH_ERROR",
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={
                    "error": "PROVIDER_AUTH_ERROR",
                    "message": "სააზროვნო ძრავის ავტორიზაციის შეცდომა.",
                    "provider": llm_provider.provider_name,
                },
            )
        except LLMRateLimitError:
            await quota_service.release_quota(user_id)
            elapsed_ms = round((time.perf_counter() - start_inference_time) * 1000, 2)
            log_request_audit(
                request_id=req_id,
                user_id=user_id,
                conversation_id=conv_id,
                provider=llm_provider.provider_name,
                model=llm_provider.model_name,
                latency_ms=elapsed_ms,
                prompt_tokens=0,
                completion_tokens=0,
                quota_status="reservation_released",
                remaining_free_questions=decision.remaining_free_questions + 1,
                http_status=status.HTTP_429_TOO_MANY_REQUESTS,
                error="PROVIDER_RATE_LIMIT",
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "error": "PROVIDER_RATE_LIMIT",
                    "message": "სააზროვნო ძრავის ლიმიტი ამოიწურა.",
                    "provider": llm_provider.provider_name,
                },
            )
        except LLMResponseMalformedError:
            await quota_service.release_quota(user_id)
            elapsed_ms = round((time.perf_counter() - start_inference_time) * 1000, 2)
            log_request_audit(
                request_id=req_id,
                user_id=user_id,
                conversation_id=conv_id,
                provider=llm_provider.provider_name,
                model=llm_provider.model_name,
                latency_ms=elapsed_ms,
                prompt_tokens=0,
                completion_tokens=0,
                quota_status="reservation_released",
                remaining_free_questions=decision.remaining_free_questions + 1,
                http_status=status.HTTP_502_BAD_GATEWAY,
                error="PROVIDER_MALFORMED_RESPONSE",
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={
                    "error": "PROVIDER_MALFORMED_RESPONSE",
                    "message": "დაზიანებული პასუხი სააზროვნო ძრავიდან.",
                    "provider": llm_provider.provider_name,
                },
            )
        except LLMProviderError:
            await quota_service.release_quota(user_id)
            elapsed_ms = round((time.perf_counter() - start_inference_time) * 1000, 2)
            log_request_audit(
                request_id=req_id,
                user_id=user_id,
                conversation_id=conv_id,
                provider=llm_provider.provider_name,
                model=llm_provider.model_name,
                latency_ms=elapsed_ms,
                prompt_tokens=0,
                completion_tokens=0,
                quota_status="reservation_released",
                remaining_free_questions=decision.remaining_free_questions + 1,
                http_status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error="PROVIDER_ERROR",
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "error": "PROVIDER_ERROR",
                    "message": "სააზროვნო შეცდომა მოხდა.",
                    "provider": llm_provider.provider_name,
                },
            )
        except Exception:
            await quota_service.release_quota(user_id)
            elapsed_ms = round((time.perf_counter() - start_inference_time) * 1000, 2)
            log_request_audit(
                request_id=req_id,
                user_id=user_id,
                conversation_id=conv_id,
                provider=llm_provider.provider_name,
                model=llm_provider.model_name,
                latency_ms=elapsed_ms,
                prompt_tokens=0,
                completion_tokens=0,
                quota_status="reservation_released",
                remaining_free_questions=decision.remaining_free_questions + 1,
                http_status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error="INTERNAL_ERROR",
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "error": "INTERNAL_ERROR",
                    "message": "შიდა სერვერული შეცდომა მოხდა დამუშავებისას.",
                },
            )

        # 5. Sanitize stage directions (*laughs*, *(იცინის)*)
        sanitized_response = output_filter.sanitize(llm_response.content)

        # 6. Finalize atomic consumption
        await quota_service.commit_quota(user_id)
        post_decision = await quota_service.check_access(user_id)

        # 7. Commit interaction turn to Conversation Memory bound to user_id
        memory.add_message(conv_id, "user", user_message, user_id=user_id)
        memory.add_message(conv_id, "assistant", sanitized_response, user_id=user_id)

        # 8. Audit Logging for success turn
        prompt_tokens = llm_response.usage.prompt_tokens if llm_response.usage else None
        completion_tokens = llm_response.usage.completion_tokens if llm_response.usage else None
        log_request_audit(
            request_id=req_id,
            user_id=user_id,
            conversation_id=conv_id,
            provider=llm_response.provider,
            model=llm_response.model,
            latency_ms=llm_response.latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            quota_status="active" if post_decision.allowed else "exhausted",
            remaining_free_questions=post_decision.remaining_free_questions,
            http_status=200,
        )

        # 9. Build and cache idempotent response
        chat_resp = ChatResponse(
            conversation_id=conv_id,
            response=sanitized_response,
            model=llm_response.model,
            provider=llm_response.provider,
            usage=UsageInfo(
                remaining_free_questions=post_decision.remaining_free_questions,
                is_paid_user=post_decision.is_subscribed,
                gift_available=post_decision.gift_available,
                gift_claimed=post_decision.gift_claimed,
                gift_questions_amount=post_decision.gift_questions_amount,
                paid_credits=post_decision.paid_credits,
                promo_gift_enabled=post_decision.promo_gift_enabled,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                latency_ms=llm_response.latency_ms,
            ),
        )
        if idem_key:
            quota_service.save_idempotent_response(user_id, idem_key, chat_resp.model_dump())

        return chat_resp

    @router.post(
        "/chat/stream",
        responses={402: {"model": QuotaExceededResponse}},
        dependencies=[Depends(auth_guard)],
    )
    async def chat_stream_endpoint(
        payload: ChatRequest,
        jwt_user_id: Optional[str] = Depends(resolve_jwt_user),
        idempotency_header: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ):
        user_message = payload.message.strip()
        if not user_message:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"error": "BAD_REQUEST", "message": "Message cannot be empty."},
            )

        user_id = enforce_user_identity(payload.user_id, jwt_user_id)
        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"error": "BAD_REQUEST", "message": "user_id cannot be empty."},
            )

        conv_id = payload.conversation_id or str(uuid.uuid4())
        req_id = str(uuid.uuid4())[:8]
        enforce_conversation_ownership(conv_id, user_id)

        idem_key = (payload.idempotency_key or idempotency_header or "").strip()
        if idem_key:
            cached_resp = quota_service.get_idempotent_response(user_id, idem_key)
            if cached_resp is not None:
                async def _replay_stream():
                    yield f"data: {json.dumps({'type': 'meta', 'conversation_id': cached_resp['conversation_id']}, ensure_ascii=False)}\n\n"
                    yield f"data: {json.dumps({'type': 'delta', 'content': cached_resp['response']}, ensure_ascii=False)}\n\n"
                    yield f"data: {json.dumps({'type': 'done', **cached_resp}, ensure_ascii=False)}\n\n"
                return StreamingResponse(_replay_stream(), media_type="text/event-stream")

        decision = await quota_service.reserve_quota(user_id)
        if not decision.allowed:
            paywall_response = QuotaExceededResponse(
                error="QUOTA_EXCEEDED",
                message=decision.rejection_message
                or "თქვენ ამოწურეთ 3 უფასო შეკითხვა. მასხარასთან საუბრის გასაგრძელებლად საჭიროა წვდომის განახლება.",
                user_id=user_id,
                remaining_free_questions=0,
                gift_available=decision.gift_available,
                gift_claimed=decision.gift_claimed,
                gift_questions_amount=decision.gift_questions_amount,
                paid_credits=decision.paid_credits,
                promo_gift_enabled=decision.promo_gift_enabled,
                upgrade_url="/billing/plans",
            )
            return JSONResponse(status_code=402, content=paywall_response.model_dump())

        async def _sse_generator():
            start_t = time.perf_counter()
            chunks: list[str] = []
            committed = False
            try:
                yield f"data: {json.dumps({'type': 'meta', 'conversation_id': conv_id}, ensure_ascii=False)}\n\n"
                score_reply = comparison_score_reply(user_message, payload.user_context)
                if score_reply is not None:
                    chunks.append(score_reply)
                    yield f"data: {json.dumps({'type': 'delta', 'content': score_reply}, ensure_ascii=False)}\n\n"
                else:
                    history = memory.get_history(conv_id)
                    llm_messages = context_builder.build_llm_messages(
                        current_message=user_message,
                        history=history,
                        include_examples=True,
                        user_context=payload.user_context,
                    )
                    llm_request = LLMRequest(messages=llm_messages, stream=True)
                    async for piece in llm_provider.stream_chat(llm_request):
                        if piece:
                            chunks.append(piece)
                            yield f"data: {json.dumps({'type': 'delta', 'content': piece}, ensure_ascii=False)}\n\n"

                reply_provider = "jester" if score_reply is not None else llm_provider.provider_name
                reply_model = "compatibility-guard" if score_reply is not None else llm_provider.model_name
                raw_text = "".join(chunks)
                sanitized_response = output_filter.sanitize(raw_text)
                if not sanitized_response:
                    raise LLMResponseMalformedError("ცარიელი პასუხი სააზროვნო ძრავიდან.", provider=llm_provider.provider_name)

                await quota_service.commit_quota(user_id)
                committed = True
                post_decision = await quota_service.check_access(user_id)
                memory.add_message(conv_id, "user", user_message, user_id=user_id)
                memory.add_message(conv_id, "assistant", sanitized_response, user_id=user_id)

                elapsed_ms = round((time.perf_counter() - start_t) * 1000, 2)
                log_request_audit(
                    request_id=req_id,
                    user_id=user_id,
                    conversation_id=conv_id,
                    provider=reply_provider,
                    model=reply_model,
                    latency_ms=elapsed_ms,
                    prompt_tokens=0,
                    completion_tokens=0,
                    quota_status="active" if post_decision.allowed else "exhausted",
                    remaining_free_questions=post_decision.remaining_free_questions,
                    http_status=200,
                )

                chat_resp = ChatResponse(
                    conversation_id=conv_id,
                    response=sanitized_response,
                    model=reply_model,
                    provider=reply_provider,
                    usage=UsageInfo(
                        remaining_free_questions=post_decision.remaining_free_questions,
                        is_paid_user=post_decision.is_subscribed,
                        gift_available=post_decision.gift_available,
                        gift_claimed=post_decision.gift_claimed,
                        gift_questions_amount=post_decision.gift_questions_amount,
                        paid_credits=post_decision.paid_credits,
                        promo_gift_enabled=post_decision.promo_gift_enabled,
                        latency_ms=elapsed_ms,
                    ),
                )
                if idem_key:
                    quota_service.save_idempotent_response(user_id, idem_key, chat_resp.model_dump())

                yield f"data: {json.dumps({'type': 'done', **chat_resp.model_dump()}, ensure_ascii=False)}\n\n"
            except Exception as exc:
                err_code = "PROVIDER_UNAVAILABLE" if isinstance(exc, (LLMConnectionError, LLMTimeoutError)) else "PROVIDER_ERROR"
                err_msg = "სააზროვნო ძრავთან კავშირი ვერ მოხერხდა ან პასუხი შეწყდა."
            else:
                return
            finally:
                if not committed:
                    # Disconnects close or cancel the generator without raising Exception.
                    # Never release another request's reservation after this one commits.
                    with CancelScope(shield=True):
                        await quota_service.release_quota(user_id)

            yield f"data: {json.dumps({'type': 'error', 'error': err_code, 'message': err_msg}, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            _sse_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.get(
        "/quota/{user_id}",
        response_model=QuotaStatusResponse,
        dependencies=[Depends(auth_guard)],
    )
    async def get_user_quota(
        user_id: str,
        jwt_user_id: Optional[str] = Depends(resolve_jwt_user),
    ):
        effective_user_id = enforce_user_identity(user_id, jwt_user_id)
        decision = await quota_service.check_access(effective_user_id)
        return QuotaStatusResponse(
            user_id=effective_user_id,
            remaining_free_questions=decision.remaining_free_questions,
            is_paid_user=decision.is_subscribed,
            allowed=decision.allowed,
            gift_available=decision.gift_available,
            gift_claimed=decision.gift_claimed,
            gift_questions_amount=decision.gift_questions_amount,
            paid_credits=decision.paid_credits,
            promo_gift_enabled=decision.promo_gift_enabled,
        )

    @router.post(
        "/quota/{user_id}/claim-gift",
        response_model=QuotaStatusResponse,
        dependencies=[Depends(auth_guard)],
    )
    async def claim_user_gift(
        user_id: str,
        jwt_user_id: Optional[str] = Depends(resolve_jwt_user),
    ):
        effective_user_id = enforce_user_identity(user_id, jwt_user_id)
        try:
            decision = await quota_service.claim_gift(effective_user_id)
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"error": "GIFT_NOT_ELIGIBLE", "message": str(e)},
            )
        return QuotaStatusResponse(
            user_id=effective_user_id,
            remaining_free_questions=decision.remaining_free_questions,
            is_paid_user=decision.is_subscribed,
            allowed=decision.allowed,
            gift_available=decision.gift_available,
            gift_claimed=decision.gift_claimed,
            gift_questions_amount=decision.gift_questions_amount,
            paid_credits=decision.paid_credits,
            promo_gift_enabled=decision.promo_gift_enabled,
        )

    @router.post(
        "/quota/{user_id}/grant-paid",
        response_model=QuotaStatusResponse,
        dependencies=[Depends(auth_guard)],
    )
    async def grant_paid_user_quota(
        user_id: str,
        payload: GrantPaidQuotaRequest,
        jwt_user_id: Optional[str] = Depends(resolve_jwt_user),
    ):
        effective_user_id = enforce_user_identity(user_id, jwt_user_id)
        decision = await quota_service.grant_paid_questions(
            effective_user_id,
            questions=payload.questions,
            idempotency_key=payload.idempotency_key,
        )
        return QuotaStatusResponse(
            user_id=effective_user_id,
            remaining_free_questions=decision.remaining_free_questions,
            is_paid_user=decision.is_subscribed,
            allowed=decision.allowed,
            gift_available=decision.gift_available,
            gift_claimed=decision.gift_claimed,
            gift_questions_amount=decision.gift_questions_amount,
            paid_credits=decision.paid_credits,
            promo_gift_enabled=decision.promo_gift_enabled,
        )

    @router.post(
        "/quota/{user_id}/refund",
        response_model=QuotaStatusResponse,
        dependencies=[Depends(auth_guard)],
    )
    async def refund_user_quota(
        user_id: str,
        jwt_user_id: Optional[str] = Depends(resolve_jwt_user),
    ):
        effective_user_id = enforce_user_identity(user_id, jwt_user_id)
        decision = await quota_service.refund_quota(effective_user_id)
        return QuotaStatusResponse(
            user_id=effective_user_id,
            remaining_free_questions=decision.remaining_free_questions,
            is_paid_user=decision.is_subscribed,
            allowed=decision.allowed,
            gift_available=decision.gift_available,
            gift_claimed=decision.gift_claimed,
            gift_questions_amount=decision.gift_questions_amount,
            paid_credits=decision.paid_credits,
            promo_gift_enabled=decision.promo_gift_enabled,
        )

    @router.get(
        "/conversations/{conversation_id}",
        response_model=ConversationHistoryResponse,
        dependencies=[Depends(auth_guard)],
    )
    async def get_conversation(
        conversation_id: str,
        user_id: Optional[str] = Query(default=None),
        x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
        jwt_user_id: Optional[str] = Depends(resolve_jwt_user),
    ):
        caller_user = jwt_user_id or (x_user_id.strip() if x_user_id else None) or (user_id.strip() if user_id else None)
        if jwt_user_id and user_id and user_id.strip() != jwt_user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"error": "USER_IDENTITY_MISMATCH", "message": "მომხმარებლის იდენტობა არ ემთხვევა JWT ტოკენს."},
            )
        enforce_conversation_ownership(conversation_id, caller_user)
        history = memory.get_history(conversation_id)
        return ConversationHistoryResponse(
            conversation_id=conversation_id,
            messages=[MessageItem(role=m["role"], content=m["content"]) for m in history],
        )

    @router.delete(
        "/conversations/{conversation_id}",
        dependencies=[Depends(auth_guard)],
    )
    async def clear_conversation(
        conversation_id: str,
        user_id: Optional[str] = Query(default=None),
        x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
        jwt_user_id: Optional[str] = Depends(resolve_jwt_user),
    ):
        caller_user = jwt_user_id or (x_user_id.strip() if x_user_id else None) or (user_id.strip() if user_id else None)
        if jwt_user_id and user_id and user_id.strip() != jwt_user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"error": "USER_IDENTITY_MISMATCH", "message": "მომხმარებლის იდენტობა არ ემთხვევა JWT ტოკენს."},
            )
        enforce_conversation_ownership(conversation_id, caller_user)
        memory.clear(conversation_id)
        return {"status": "cleared", "conversation_id": conversation_id}

    @router.get("/health", response_model=HealthResponse)
    async def health_check():
        meta = await llm_provider.health_check()
        return HealthResponse(
            status="healthy" if meta.healthy else "degraded",
            model=meta.current_model,
            provider=meta.name,
            provider_details=meta.details,
        )

    @router.get("/persona", response_model=PersonaResponse)
    async def get_persona_details():
        return PersonaResponse(
            system_prompt=persona_manager.get_compiled_system_prompt(),
            rules_summary=persona_manager.get_rules_summary(),
        )

    @router.post(
        "/persona/reload",
        dependencies=[Depends(auth_guard)],
    )
    async def reload_persona():
        persona_manager.reload()
        return {
            "status": "reloaded",
            "message": "Persona configuration files reloaded successfully from disk.",
        }

    return router

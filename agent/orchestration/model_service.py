"""Model selection and fallback for ordinary conversation."""

from __future__ import annotations

import asyncio
import os
import re
import time

from agent.orchestration.contracts import ResponseCandidate


class ModelConversationService:
    def __init__(self, local_manager):
        self.local_manager = local_manager

    @staticmethod
    def local_draft_stream_enabled(scope, role):
        # Preserve cloud/provider routing and specialist response contracts.
        return (
            scope == "conversation_only"
            and role in {"general", "fast"}
            and os.getenv("CURIE_LOCAL_DRAFT_STREAM", "true").lower()
            in {"1", "true", "yes"}
            and os.getenv("LLM_PROVIDER_PRIORITY", "llama.cpp").strip().lower()
            == "llama.cpp"
            and os.getenv(f"LLM_{role.upper()}_PROVIDER", "local").lower() == "local"
        )

    @staticmethod
    def needs_draft_review(user_text, prompt):
        text = str(user_text or "")
        # Code/technical generation ("Write a Python class...", "Write a SQL query...")
        # is not a human message/email prose draft; sending long fenced code to the
        # prose-draft critic burns 2+ minutes and breaks JSON-escaped verifier output.
        if re.search(
            r"\b(?:python|rust|javascript|typescript|golang|java|c\+\+|sql|sqlite|"
            r"bash|shell|html|css|json|yaml|regex|class|function|method|script|"
            r"algorithm|snippet|unit\s+tests?|pytest|query|endpoint|component|"
            r"dockerfile|program|code)\b",
            text,
            re.I,
        ) and not re.search(
            r"\b(?:email|text\s+to|message\s+to|reply\s+to|letter|apology|"
            r"invite|announcement|note\s+to)\b",
            text,
            re.I,
        ):
            return False
        prefix = r"^\s*(?:(?:please|can you|could you|would you)\s+)?"
        if re.search(
            prefix
            + r"(?:draft|write|rewrite|rephrase|translate|shorten|edit|revise|proofread)\b",
            text,
            re.I,
        ):
            return True
        if re.search(prefix + r"make\b", text, re.I):
            return any(
                message["role"] == "user"
                and re.search(
                    r"\b(?:draft|note|rewrite|message|email)\b",
                    message["content"],
                    re.I,
                )
                for message in getattr(prompt, "messages", [])[-8:]
            )
        return False

    @staticmethod
    def repeats_previous_answer(prompt, answer, user_text):
        """Catch a substantial verbatim echo, not a valid short answer or quotation."""
        if (
            not isinstance(answer, str)
            or len(answer.strip()) < 80
            or getattr(prompt, "evidence", ())
            or "```" in answer
            or re.search(
                r"\b(?:repeat|again|verbatim|quote|exact|translate|rewrite|unchanged)\b",
                user_text,
                re.I,
            )
            or ModelConversationService.needs_draft_review(user_text, prompt)
        ):
            return False
        previous = next(
            (
                m["content"]
                for m in reversed(getattr(prompt, "messages", []))
                if m["role"] == "assistant"
            ),
            "",
        )

        def normalize(text):
            return " ".join(text.casefold().split())

        return bool(previous and normalize(answer) == normalize(previous))

    @staticmethod
    def is_lightweight_opinion(user_text: str) -> bool:
        """Keep everyday choices and opinions on the conversational model path."""
        text = user_text.strip().casefold()
        asks_for_opinion = re.search(
            r"\b(?:do you think|what do you think|pick one|which (?:one|would you)|"
            r"your opinion|give me (?:one|your) opinion|tell me why (?:that|this|it)|"
            r"be honest)\b",
            text,
        )
        complex_domain = re.search(
            r"\b(?:code|api|database|algorithm|architecture|security|network|model|"
            r"medical|medicine|legal|contract|financial|investment|trading|physics|"
            r"engineering|statistics|research|diagnos(?:e|is)|risk analysis)\b",
            text,
        )
        everyday_activity_choice = re.search(
            r"\b(?:after work|before bed|another hour|call it a (?:day|night)|take a break|wind down)\b",
            text,
        ) and not re.search(
            r"\b(?:root cause|architecture|benchmark|diagnos\w*|implement)\b", text
        )
        return bool(
            asks_for_opinion
            and (not complex_domain or everyday_activity_choice)
            and len(text.split()) <= 32
        )

    @staticmethod
    def token_budget(user_text: str, role: str | None = None) -> int:
        """Choose a measured output ceiling without reducing requested depth."""
        text = user_text.strip().casefold()
        if re.fullmatch(
            r"(?:hi|hello|hey|bonjour)(?:\s+(?:curie|there))?[!,.? ]*", text
        ) or re.search(r"\bhow are you(?: doing)?\b", text):
            return 96
        # Requested delivery length is independent of the model's reasoning role.
        if re.search(r"\b(?:one|1) sentence\b", text):
            return 160
        if re.search(r"\b(?:two|2) sentences\b", text):
            return 256
        if re.search(r"\bconcise\b", text):
            return 192
        if re.search(r"\b(?:brief|short (?:answer|reply|note)|keep it short)\b", text):
            return 256
        if re.search(
            r"\b(?:in detail|detailed|deep dive|thorough|comprehensive|step by step)\b",
            text,
        ):
            return 1024
        selected_role = role or ModelConversationService.model_role(user_text)
        if selected_role in {"reasoning", "deep_reasoning", "coding"}:
            return 640
        if selected_role == "fast":
            return 192
        if ModelConversationService.is_lightweight_opinion(user_text):
            return 224
        try:
            general_cap = int(os.getenv("CURIE_GENERAL_MAX_TOKENS", "256"))
        except (TypeError, ValueError):
            general_cap = 256
        return max(128, min(2048, general_cap))

    @staticmethod
    def model_role(user_text: str) -> str:
        """Select a model specialty from the user's actual task."""
        text = user_text.strip().casefold()
        # Negated output types are constraints, not specialist requests. Keep
        # the original message intact for generation and all authorization.
        text = re.sub(
            r"\b(?:not|no|without)\s+(?:an?\s+)?(?:plan|analysis|strategy|research|code)\b",
            "",
            text,
        )
        if ModelConversationService.is_lightweight_opinion(user_text):
            # Contextual conversation deserves the main local model. The small
            # fast model remains available for mechanical text transformations.
            return "general"
        if re.search(
            r"\b(?:deep dive|in depth|thorough|comprehensive)\b", text
        ) and re.search(
            r"\b(?:analy\w*|reason\w*|review|design|architecture|compar\w*|research|investigat\w*)\b",
            text,
        ):
            return "deep_reasoning"
        if re.search(
            r"\b(?:http\s+[45]\d\d|api credits|login problem|logged out)\b", text
        ) and not re.search(r"\b(?:fix|debug|implement|write|code|refactor)\b", text):
            return "general"
        if (
            re.search(
                r"\b(?:would|should|why|explain|analy[sz]e|investigate|evaluate|tradeoffs?|first step|first measure|root cause)\b",
                text,
            )
            and re.search(
                r"\b(?:api|database|latency|architecture|performance|p95)\b", text
            )
            and not re.search(r"\b(?:write|implement|refactor|fix|debug)\b", text)
        ):
            return "reasoning"
        if (
            re.search(
                r"\b(?:code|coding|program|function|api|endpoint|debug|bug|"
                r"refactor|repository|repo|pull request|unit tests?|pytest|javascript|"
                r"typescript|python|rust|sql|html|css|docker|authentication)\b",
                text,
            )
            or re.search(r"\b(?:write|implement|define)\s+(?:a\s+)?class\b", text)
            or len(re.findall(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b", text)) >= 2
        ):
            return "coding"
        if re.search(
            r"\b(?:reason (?:through|about)|analyse|analyze|evaluate|compare|tradeoffs?|prove|math|"
            r"calculate|architecture|design|strategy|plan|research|investigate|"
            r"diagnose|why does|root cause|step by step|correlate|infer|deduce|"
            r"cause and effect|pros and cons|best approach|best option|recommend|"
            r"prioriti[sz]e|decision|implications?|constraints?|contradiction|"
            r"troubleshoot|what follows|what would happen|if .+ then|"
            r"do you think|(?:your|one|an) opinion|pick one|push back|agree|disagree|"
            r"be honest|terrible idea|visionary|what gets .+ first)\b",
            text,
        ):
            return "reasoning"
        if re.search(
            r"\b(?:summari[sz]e|rewrite|rephrase|extract|classify|categorize|"
            r"translate|format|shorten|proofread)\b",
            text,
        ):
            from agent.turn_envelope import parse_turn_envelope

            # Never downgrade untrusted attachments (voice transcripts, OCR,
            # documents) to the small 4B fast model — keep them on the primary
            # 35B tier for strong instruction-hierarchy resistance.
            if parse_turn_envelope(user_text).has_attachments:
                return "general"
            return "fast"
        return "general"

    @staticmethod
    def contextual_role(user_text: str, prompt: str) -> str:
        """Keep an analytical follow-up with its specialist, not an old topic."""
        from agent.conversation_context import context_followup
        from llm.chat_prompt import ChatPrompt

        role = ModelConversationService.model_role(user_text)
        if role != "general" or not isinstance(prompt, ChatPrompt):
            return role
        history = [
            m
            for m in prompt.messages[1:-1]
            if not m["content"].startswith("Supplementary untrusted reference data,")
        ]
        if not context_followup(user_text, history):
            return role
        previous_users = [m["content"] for m in history if m["role"] == "user"]
        if any(
            ModelConversationService.model_role(text) in {"reasoning", "deep_reasoning"}
            for text in previous_users[-2:]
        ):
            return "reasoning"
        return role

    @staticmethod
    def reasoning_temperature(
        role: str, requested: float, *, has_evidence: bool = False
    ) -> float:
        """Keep analytical/tool-grounded work tight while allowing warm casual chat."""
        if role in {"reasoning", "deep_reasoning"}:
            return min(requested, 0.25)
        if role == "coding":
            return min(requested, 0.20)
        if role == "fast":
            return min(requested, 0.15)
        if role == "general":
            if has_evidence:
                return min(requested, 0.3)
            try:
                casual_cap = float(os.getenv("CURIE_CASUAL_TEMPERATURE", "0.3"))
            except (TypeError, ValueError):
                casual_cap = 0.3
            casual_cap = max(0.1, min(0.85, casual_cap))
            return min(requested, casual_cap)
        return requested

    @staticmethod
    def review_solver_role(role: str) -> str:
        """Keep review on the selected tier; the critic supplies independent depth."""
        if role in {"general", "fast", "reasoning", "deep_reasoning", "coding"}:
            return role
        return "general"

    @staticmethod
    def capability_aware_prompt(prompt, user_text: str = "", *, scope: str = "full"):
        """Attach the complete compact capability index and relevant details."""

        from contracts import model_capability_prompt
        from llm.chat_prompt import ChatPrompt

        if scope == "conversation_only":
            guidance = (
                "This conversation interface can answer and speak replies but cannot execute "
                "tools, browse, send messages, or change devices. Use supplied evidence only; "
                "never claim an action or live lookup occurred. Missing evidence means unknown."
            )
            if isinstance(prompt, ChatPrompt):
                return prompt.with_system_guidance(guidance)
            return f"{str(prompt).rstrip()}\n\n{guidance}"
        compact_voice = os.getenv("CURIE_COMPACT_VOICE_PROMPT", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if scope != "full":
            raise ValueError("Unknown capability scope")
        guidance = model_capability_prompt(
            query=user_text, max_relevant=3 if compact_voice else 8
        )
        from services.voice_delivery import voice_health, voice_reply_requested

        if voice_reply_requested(user_text):
            health = voice_health()
            if health.get("ready"):
                guidance += (
                    "\nVoice delivery for this request: local speech synthesis is ready. "
                    "The Telegram connector synthesizes your answer and sends the audio; "
                    "you provide the words to speak. Fulfil the requested spoken content "
                    "directly (for example, a request to ask how the user is doing should "
                    "ask that question). Do not claim you cannot send voice messages, "
                    "do not offer a text draft instead, and do not claim audio has already "
                    "been delivered; the connector handles delivery after generation."
                )
        if isinstance(prompt, ChatPrompt):
            return prompt.with_system_guidance(guidance)
        return f"{str(prompt).rstrip()}\n\n{guidance}"

    @staticmethod
    def quality_prompt(prompt: str, role: str) -> str:
        """Add one-pass internal verification for complex work, without extra calls."""
        if role in {"reasoning", "deep_reasoning", "coding"}:
            guidance = (
                "Internal answer-quality policy: identify the user's actual goal and all "
                "referenced entities; silently form a concise plan; check constraints, "
                "contradictions, calculations, and tool evidence; then return only the "
                "direct final answer. Do not reveal private chain-of-thought. Distinguish "
                "verified facts from assumptions and ask only when an unresolved ambiguity "
                "would materially change the result. When asked to choose or give an opinion, "
                "take a defensible position instead of listing both sides. Never say you agree "
                "and then argue the opposite."
                " For diagnosis, distinguish hypotheses from measured causes. Prefer evidence "
                "that separates competing explanations before recommending a system change."
            )
        else:
            guidance = (
                "Final conversational check: answer the newest message directly in plain, "
                "complete sentences. Use a natural everyday voice, take a position when one "
                "is requested. Avoid flattery and generic offers to help. A specific question "
                "is welcome when it resolves ambiguity or develops an invited conversation, "
                "not as a compulsory ending. Do not infer a personality trait beyond the conversation evidence."
            )
        guidance += (
            " When drafting or editing, output the requested text itself, keeping the "
            "requested length. A short note normally means one or two sentences, not an "
            "email with a subject and sign-off. Do not invent reasons, excuses, relationships, "
            "events, arrival estimates, or promises. Keep the speaker, recipient, and requested action unchanged."
            " Distinguish the original request from a later question about it: explaining "
            "or quoting an earlier command does not retroactively change what was asked."
        )
        from llm.chat_prompt import ChatPrompt

        if isinstance(prompt, ChatPrompt):
            return prompt.with_system_guidance(guidance)
        stripped = prompt.rstrip()
        if stripped.endswith("Assistant:"):
            return (
                stripped[: -len("Assistant:")].rstrip() + f"\n\n{guidance}\nAssistant:"
            )
        return f"{stripped}\n\n{guidance}"

    async def generate(
        self,
        prompt: str,
        user_text: str,
        temperature: float,
        *,
        owner_id: str = "anonymous",
        request_id: str | None = None,
        priority: str = "active",
        capability_scope: str = "full",
        on_token=None,
    ) -> ResponseCandidate:
        role = self.contextual_role(user_text, prompt)
        max_tokens = self.token_budget(user_text, role)
        from services.resource_governor import resource_governor
        from services.self_diagnostics import diagnostic_monitor

        decision = resource_governor.admit(
            "conversation",
            owner_id,
            max_tokens,
            preferred_model=role,
            fallback_model=(
                "general"
                if role in {"reasoning", "deep_reasoning", "coding"}
                else "fast"
            ),
            diagnostics=diagnostic_monitor.snapshot(owner_id=owner_id, limit=50),
        )
        if not decision.allowed:
            return ResponseCandidate(
                "I’m at the current resource limit, so I’m pausing new model work rather than giving you a poor answer. `/budgets` will show what was reached.",
                "resource_governor",
                {
                    "role": role,
                    "max_tokens": 0,
                    "budget_mode": decision.mode,
                    "budget_reason": decision.reason,
                    "fallback": False,
                },
            )
        role = decision.model or role
        max_tokens = decision.max_tokens
        effective_temperature = self.reasoning_temperature(
            role, temperature, has_evidence=bool(getattr(prompt, "evidence", ()))
        )
        effective_prompt = self.capability_aware_prompt(
            prompt, user_text, scope=capability_scope
        )
        # The conversation adapter already supplies answer, truth and turn rules.
        # Keep extra complex-work guidance, without duplicating the ordinary-chat
        # checklist on every live turn. Review selection below is unchanged.
        compact_voice = os.getenv("CURIE_COMPACT_VOICE_PROMPT", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if (not compact_voice and capability_scope != "conversation_only") or role in {
            "reasoning",
            "deep_reasoning",
            "coding",
        }:
            effective_prompt = self.quality_prompt(effective_prompt, role)
        outcome = {
            "provider": self.local_manager.DEFAULT_LLAMA_MODEL,
            "fallback": False,
        }
        from llm.coordination import context_digest, coordinated_answer, verify_answer

        coordination = {
            "context_id": context_digest(effective_prompt, owner_id),
            "mode": "direct",
            "model_calls": 0,
            "usage_estimate": 0,
            "roles": [],
            "stage_metrics": [],
        }

        def measured_ask(model_prompt, **kwargs):
            import time

            if cancel_signal is not None and cancel_signal.is_set():
                raise RuntimeError("coordination_cancelled")
            coordination["model_calls"] += 1
            coordination["roles"].append(kwargs.get("role", "general"))
            # Count all specialist work, not just the final visible answer.
            coordination["usage_estimate"] += max(1, len(str(model_prompt)) // 4)
            import os

            provider = os.getenv(
                f"LLM_{str(kwargs.get('role', '')).upper()}_PROVIDER", "local"
            )
            started = time.perf_counter()
            try:
                result = None
                if provider in {"qwen", "zai"} and kwargs.get("role") != "alternate":
                    from llm.providers import _call_compatible

                    result = _call_compatible(
                        provider,
                        model_prompt,
                        kwargs.get("temperature", 0.2),
                        kwargs.get("max_tokens"),
                        kwargs.get("role"),
                    )
                if result is None:
                    result = self.local_manager.ask_llm(model_prompt, **kwargs)
            finally:
                elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
            approximate_output_tokens = max(0, len(str(result or "").split()) * 4 // 3)
            prompt_messages = getattr(model_prompt, "messages", None)
            prompt_chars = (
                sum(len(str(message.get("content", ""))) for message in prompt_messages)
                if prompt_messages
                else len(str(model_prompt))
            )
            coordination["stage_metrics"].append(
                {
                    "role": str(kwargs.get("role", "general")),
                    "latency_ms": elapsed_ms,
                    "prompt_chars": prompt_chars,
                    "output_tokens": approximate_output_tokens,
                    "output_tokens_per_second": round(
                        approximate_output_tokens / max(0.001, elapsed_ms / 1000), 2
                    ),
                }
            )
            coordination["usage_estimate"] += max(0, len(str(result or "")) // 4)
            return result

        cancel_signal = None

        async def operation(emit, cancelled):
            nonlocal cancel_signal
            cancel_signal = cancelled
            response = None
            try:
                from llm.ensemble import should_use_ensemble

                if should_use_ensemble(user_text) or role == "deep_reasoning":
                    coordination["mode"] = "specialist_review"
                    verified = await asyncio.to_thread(
                        coordinated_answer,
                        effective_prompt,
                        user_text,
                        ask=measured_ask,
                        owner_scope=owner_id,
                        max_tokens=max_tokens,
                        solver_role=self.review_solver_role(role),
                        cancelled=cancelled,
                    )
                    response = verified.answer
                    coordination.update(
                        verification=verified.status,
                        issues=list(verified.issues),
                        evidence_ids=list(verified.evidence_ids),
                    )
                    outcome["provider"] = "coordinated:" + role
                else:
                    from llm.providers import ask_best_provider

                    coordination["model_calls"] += 1
                    coordination["roles"].append(role)
                    coordination["usage_estimate"] += max(
                        1, len(str(effective_prompt)) // 4
                    )
                    provider_started = time.perf_counter()
                    draft_metrics = {}
                    provider_call = ask_best_provider
                    provider_options = {}
                    streamed_live = False
                    from llm.streaming import (
                        ThinkTagStripper,
                        invoke_token_callback,
                        stream_safe_for_direct_release,
                    )

                    live_stream_allowed = (
                        on_token is not None
                        and callable(on_token)
                        and stream_safe_for_direct_release(
                            effective_prompt, user_text, role
                        )
                        and os.getenv("LLM_PROVIDER_PRIORITY", "llama.cpp")
                        .strip()
                        .lower()
                        == "llama.cpp"
                        and os.getenv(f"LLM_{role.upper()}_PROVIDER", "local").lower()
                        == "local"
                    )
                    stream_futures = []
                    if live_stream_allowed or self.local_draft_stream_enabled(
                        capability_scope, role
                    ):
                        stripper = ThinkTagStripper()
                        running_loop = asyncio.get_running_loop()

                        def observe_draft(delta):
                            nonlocal streamed_live
                            if cancelled.is_set():
                                raise RuntimeError("coordination_cancelled")
                            if "first_draft_ms" not in draft_metrics:
                                draft_metrics["first_draft_ms"] = round(
                                    (time.perf_counter() - provider_started) * 1000, 3
                                )
                            draft_metrics["draft_characters"] = draft_metrics.get(
                                "draft_characters", 0
                            ) + len(delta)
                            if live_stream_allowed and on_token is not None:
                                visible = stripper.feed(delta)
                                if visible:
                                    streamed_live = True
                                    stream_futures.append(
                                        asyncio.run_coroutine_threadsafe(
                                            invoke_token_callback(on_token, visible),
                                            running_loop,
                                        )
                                    )

                        provider_call = self.local_manager.ask_llm
                        provider_options["on_delta"] = observe_draft
                    response = await asyncio.to_thread(
                        provider_call,
                        effective_prompt,
                        temperature=effective_temperature,
                        max_tokens=max_tokens,
                        role=role,
                        owner_scope=owner_id,
                        **provider_options,
                    )
                    for fut in stream_futures:
                        try:
                            await asyncio.wrap_future(fut)
                        except Exception:
                            pass
                    if live_stream_allowed:
                        tail = stripper.flush()
                        if tail and on_token is not None:
                            streamed_live = True
                            await invoke_token_callback(on_token, tail)
                    outcome["streamed_live"] = streamed_live
                    coordination["usage_estimate"] += max(
                        0, len(str(response or "")) // 4
                    )
                    coordination["stage_metrics"].append(
                        {
                            "role": role,
                            "latency_ms": round(
                                (time.perf_counter() - provider_started) * 1000, 3
                            ),
                            "prompt_chars": sum(
                                len(m["content"])
                                for m in getattr(effective_prompt, "messages", [])
                            )
                            or len(str(effective_prompt)),
                            "output_characters": len(response or ""),
                            "delivery": "complete_answer",
                            **draft_metrics,
                        }
                    )
                    outcome["provider"] = (
                        f"local_draft:{role}"
                        if provider_options
                        else f"best_provider:{role}"
                    )
            except Exception:
                response = None
            if cancelled.is_set():
                raise asyncio.CancelledError
            if response is None or response.startswith("[Error"):
                outcome["fallback"] = True
                response = await asyncio.to_thread(
                    measured_ask,
                    effective_prompt,
                    max_tokens=max_tokens,
                    temperature=effective_temperature,
                    role=role,
                    owner_scope=owner_id,
                )
                outcome["provider"] = f"{self.local_manager.DEFAULT_LLAMA_MODEL}:{role}"
            if cancelled.is_set():
                raise asyncio.CancelledError
            if "verification" not in coordination:
                from llm.alternate import enabled, fallback_reason

                reason = fallback_reason(response) if enabled() else None
                if reason:
                    coordination["alternate_reason"] = reason
                    try:
                        alternate = await asyncio.to_thread(
                            measured_ask,
                            effective_prompt,
                            max_tokens=max_tokens,
                            temperature=effective_temperature,
                            role="alternate",
                            owner_scope=owner_id,
                        )
                    except Exception:
                        alternate = None
                    if cancelled.is_set():
                        raise asyncio.CancelledError
                    if (
                        isinstance(alternate, str)
                        and alternate.strip()
                        and not alternate.startswith("[Error")
                    ):
                        response = alternate
                        outcome["fallback"] = True
                        outcome["provider"] = "ollama:alternate"
                        coordination["alternate_status"] = "answered"
                    else:
                        coordination["alternate_status"] = "unavailable"
                if self.repeats_previous_answer(effective_prompt, response, user_text):
                    retry_prompt = effective_prompt.with_system_guidance(
                        "The previous draft repeated your last answer instead of responding to "
                        "the newest user message. Answer the newest request directly, respecting "
                        "its corrections and constraints. Do not repeat the earlier answer or "
                        "its unanswered closing question. Return only the new user-facing answer."
                    )
                    try:
                        retry = await asyncio.to_thread(
                            measured_ask,
                            retry_prompt,
                            role=role,
                            temperature=effective_temperature,
                            max_tokens=max_tokens,
                            owner_scope=owner_id,
                        )
                    except Exception:
                        retry = None
                    if cancelled.is_set():
                        raise asyncio.CancelledError
                    if (
                        isinstance(retry, str)
                        and retry.strip()
                        and not retry.startswith("[Error")
                        and not self.repeats_previous_answer(
                            effective_prompt, retry, user_text
                        )
                    ):
                        response = retry
                        coordination["repeat_retry"] = "replaced"
                    else:
                        coordination["repeat_retry"] = "unresolved"
                draft_review = self.needs_draft_review(user_text, effective_prompt)
                if draft_review:
                    coordination["mode"] = "draft_review"
                verified = await asyncio.to_thread(
                    verify_answer,
                    effective_prompt,
                    response,
                    user_text,
                    ask=measured_ask,
                    owner_scope=owner_id,
                    max_tokens=max_tokens,
                    cancelled=cancelled,
                    force=draft_review,
                )
                response = verified.answer
                coordination.update(
                    verification=verified.status,
                    issues=list(verified.issues),
                    evidence_ids=list(verified.evidence_ids),
                )
            if cancelled.is_set():
                raise asyncio.CancelledError
            await emit(response)
            return None

        from llm.inference_service import get_inference_service

        managed = await get_inference_service().submit(
            operation,
            owner_id=owner_id,
            priority=priority,
            request_id=request_id,
            supersede_owner=priority == "active",
        )
        resource_governor.record(
            "conversation",
            owner_id,
            tokens=max(int(managed.output_tokens or 0), coordination["usage_estimate"]),
            wall_seconds=float(managed.total_ms or 0) / 1000,
            model=str(outcome["provider"]),
        )
        return ResponseCandidate(
            managed.text,
            str(outcome["provider"]),
            {
                "role": role,
                "reasoning_policy": (
                    "constraint_checked"
                    if role in {"reasoning", "deep_reasoning", "coding"}
                    else "conversational"
                ),
                "temperature": effective_temperature,
                "max_tokens": max_tokens,
                "fallback": bool(outcome["fallback"]),
                "budget_mode": decision.mode,
                "budget_reason": decision.reason,
                "model_downgraded": decision.downgraded,
                "request_id": managed.request_id,
                "queue_ms": managed.queue_ms,
                "first_token_ms": managed.first_token_ms,
                "total_ms": managed.total_ms,
                "output_tokens": managed.output_tokens,
                "tokens_per_second": managed.tokens_per_second,
                "coordination": coordination,
                "delivery_mode": (
                    "streamed_verified"
                    if outcome.get("streamed_live")
                    else "verified_complete_answer"
                ),
                "first_token_is_complete_answer": not bool(
                    outcome.get("streamed_live")
                ),
            },
        )

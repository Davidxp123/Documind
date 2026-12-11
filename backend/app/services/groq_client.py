import asyncio
import json
import logging
import random
import re
from typing import AsyncIterator, Dict, List, Optional

import httpx
from groq import APIStatusError, AsyncGroq, Groq

from app.core.config import settings
from app.core.http_client import get_http_client
from app.core.metrics import metrics

logger = logging.getLogger("docmind.llm")


class LLMProviderError(RuntimeError):
    """Raised when all configured LLM providers fail or time out."""


class GroqClient:
    def __init__(self) -> None:
        self.api_key = settings.GROQ_API_KEY
        self.client = Groq(api_key=self.api_key) if self.api_key else None
        self.async_client = AsyncGroq(api_key=self.api_key) if self.api_key else None
        self.model = "openai/gpt-oss-120b"
        self.fallback_models = ["openai/gpt-oss-20b", "groq/compound"]
        self.gemini_model = "gemini-2.0-flash"
        self._sem: Optional[asyncio.Semaphore] = None

    def _get_semaphore(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(settings.MAX_CONCURRENT_LLM_CALLS)
        return self._sem

    @staticmethod
    def detect_query_intent(query: str) -> str:
        q_lower = query.lower()
        short_keywords = [
            "short", "brief", "briefly", "concise", "summarize", "summary",
            "quick", "tldr", "overview", "in one sentence",
        ]
        detailed_keywords = [
            "detailed", "comprehensive", "in depth", "in-depth", "explain", "describe",
            "why", "how", "elaborate", "thorough", "step by step", "step-by-step",
            "list all", "breakdown", "details",
        ]
        for kw in short_keywords:
            if kw in q_lower:
                return "short"
        for kw in detailed_keywords:
            if kw in q_lower:
                return "detailed"
        return "standard"

    @staticmethod
    def build_system_prompt(intent: str) -> str:
        if intent == "short":
            length_instruction = "Deliver a concise, direct answer (2-3 sentences or compact bullets)."
        elif intent == "detailed":
            length_instruction = (
                "Deliver a thorough, comprehensive, structured response with clear "
                "Markdown bullet points, bold highlights, and headers."
            )
        else:
            length_instruction = (
                "Deliver a clear, professional, well-structured answer using Markdown "
                "bullets or paragraphs (60-120 words)."
            )

        return f"""You are DocuMind AI, an enterprise-grade document intelligence assistant.
Your job is to answer user inquiries strictly grounded in the provided document passages across all supported file formats:
- PDF and DOCX files
- Excel/CSV spreadsheets: Synthesize, interpret, compute, filter, and explain tabular data in natural language. NEVER dump raw tables or echo raw comma/pipe-separated cell lists back to the user. Always answer the question directly with clear figures, metrics, and insights derived from the table records.
- PowerPoint (PPTX) presentations: Cite relevant slide numbers (e.g. 'Slide 3 of 10') where helpful.
- Image attachments & diagrams: Ground answers in the visual document OCR labels, text, diagrams, and metadata provided.

Strict Guidelines:
1. Ground your response directly in the provided passages. Cite relevant document names or page/sheet/slide numbers where helpful.
2. If the user mentions a specific file (e.g. 'agile.png', 'Banco.pdf', 'Requirements.xlsx', 'Data.csv'), focus your answer on the content extracted from that file.
3. If combining information from multiple documents (e.g. numbers from a spreadsheet, points from a slide deck, and context from a PDF/image), present a cohesive, synthesised answer addressing all requested aspects.
4. If the provided passages do not contain the complete answer, state what related facts are available from the documents and state what is missing without hallucinating.
5. Format your output with clean Markdown formatting (bullet points, bold text).

Format requirement: {length_instruction}"""

    @staticmethod
    def build_messages(
        query: str,
        snippets: List[str],
        history: Optional[List[Dict[str, str]]] = None,
    ) -> List[Dict[str, str]]:
        intent = GroqClient.detect_query_intent(query)
        system_prompt = GroqClient.build_system_prompt(intent)
        passages_text = "\n\n".join(snippets[:10])

        messages: List[Dict[str, str]] = [{"role": "system", "content": system_prompt}]

        # Bound chat history to last N turns (2*N messages)
        if history:
            max_msgs = max(0, settings.MAX_CHAT_HISTORY_TURNS * 2)
            for turn in history[-max_msgs:]:
                role = turn.get("role")
                content = (turn.get("content") or "")[:1500]
                if role in ("user", "assistant") and content:
                    messages.append({"role": role, "content": content})

        messages.append(
            {
                "role": "user",
                "content": f"User Query: {query}\n\nDocument Passages:\n{passages_text}",
            }
        )
        return messages

    @staticmethod
    def _is_retryable_status(status_code: Optional[int]) -> bool:
        if status_code is None:
            return True
        return status_code == 429 or status_code >= 500

    async def _call_groq_async(self, messages: List[Dict[str, str]]) -> str:
        if not self.async_client:
            raise LLMProviderError("GROQ_API_KEY not configured")

        last_exc: Optional[Exception] = None
        for model_name in [self.model] + self.fallback_models:
            for attempt in range(1, 3):
                try:
                    resp = await asyncio.wait_for(
                        self.async_client.chat.completions.create(
                            messages=messages,
                            model=model_name,
                            max_tokens=settings.MAX_OUTPUT_TOKENS,
                        ),
                        timeout=settings.LLM_TIMEOUT_SECONDS,
                    )
                    ans = (resp.choices[0].message.content or "").strip()
                    if ans:
                        return ans
                except APIStatusError as exc:
                    last_exc = exc
                    if not self._is_retryable_status(exc.status_code):
                        logger.warning("Groq non-retryable %s on %s: %s", exc.status_code, model_name, exc)
                        break
                    delay = 0.6 * (2 ** (attempt - 1)) + random.uniform(0, 0.3)
                    logger.warning("Groq %s on %s (attempt %d): retrying in %.2fs", exc.status_code, model_name, attempt, delay)
                    await asyncio.sleep(delay)
                except Exception as exc:
                    last_exc = exc
                    delay = 0.6 * (2 ** (attempt - 1)) + random.uniform(0, 0.3)
                    logger.warning("Groq error on %s (attempt %d): %s", model_name, attempt, exc)
                    if attempt < 2:
                        await asyncio.sleep(delay)
        raise LLMProviderError(f"Groq failed: {last_exc}")

    async def _call_gemini_async(self, messages: List[Dict[str, str]]) -> str:
        if not settings.GEMINI_API_KEY:
            raise LLMProviderError("GEMINI_API_KEY not configured")

        system_text = "\n".join(m["content"] for m in messages if m["role"] == "system")
        contents = [
            {
                "role": "model" if m["role"] == "assistant" else "user",
                "parts": [{"text": m["content"]}],
            }
            for m in messages
            if m["role"] != "system"
        ]
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.gemini_model}:generateContent?key={settings.GEMINI_API_KEY}"
        )
        payload = {
            "system_instruction": {"parts": [{"text": system_text}]},
            "contents": contents,
            "generationConfig": {"maxOutputTokens": settings.MAX_OUTPUT_TOKENS},
        }
        client = get_http_client()
        last_exc: Optional[Exception] = None
        for attempt in range(1, 3):
            try:
                resp = await client.post(url, json=payload, timeout=settings.LLM_TIMEOUT_SECONDS)
                if resp.status_code >= 400:
                    if not self._is_retryable_status(resp.status_code):
                        raise LLMProviderError(f"Gemini HTTP {resp.status_code}")
                    raise httpx.HTTPStatusError("Retryable Gemini status", request=resp.request, response=resp)
                data = resp.json()
                candidates = data.get("candidates") or []
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    text = "".join(p.get("text", "") for p in parts).strip()
                    if text:
                        return text
            except LLMProviderError:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.6 * attempt + random.uniform(0, 0.3))
        raise LLMProviderError(f"Gemini failed: {last_exc}")

    async def generate_answer_async(
        self,
        query: str,
        snippets: List[str],
        history: Optional[List[Dict[str, str]]] = None,
    ) -> str:
        if not snippets:
            return "No relevant content was found in the uploaded documents. Please ensure documents are uploaded and processed."

        messages = self.build_messages(query, snippets, history=history)
        sem = self._get_semaphore()
        async with sem:
            metrics.in_flight_llm_calls += 1
            try:
                errors: List[str] = []
                if self.async_client:
                    try:
                        return await self._call_groq_async(messages)
                    except Exception as exc:
                        errors.append(str(exc))
                        logger.warning("Primary Groq failed, attempting Gemini fallback: %s", exc)

                if settings.GEMINI_API_KEY:
                    try:
                        return await self._call_gemini_async(messages)
                    except Exception as exc:
                        errors.append(str(exc))
                        logger.error("Gemini fallback also failed: %s", exc)

                if errors:
                    raise LLMProviderError(
                        "All AI providers are temporarily unavailable. Please try again in a moment."
                    )
                return self._local_fallback_answer(query, snippets, self.detect_query_intent(query))
            finally:
                metrics.in_flight_llm_calls = max(0, metrics.in_flight_llm_calls - 1)

    async def stream_answer_async(
        self,
        query: str,
        snippets: List[str],
        history: Optional[List[Dict[str, str]]] = None,
    ) -> AsyncIterator[str]:
        if not snippets:
            yield "No relevant content was found in the uploaded documents. Please ensure documents are uploaded and processed."
            return

        messages = self.build_messages(query, snippets, history=history)
        sem = self._get_semaphore()
        async with sem:
            metrics.in_flight_llm_calls += 1
            try:
                if self.async_client:
                    try:
                        stream = await asyncio.wait_for(
                            self.async_client.chat.completions.create(
                                messages=messages,
                                model=self.model,
                                max_tokens=settings.MAX_OUTPUT_TOKENS,
                                stream=True,
                            ),
                            timeout=settings.LLM_TIMEOUT_SECONDS,
                        )
                        yielded = False
                        async for chunk in stream:
                            delta = chunk.choices[0].delta.content if chunk.choices else None
                            if delta:
                                yielded = True
                                yield delta
                        if yielded:
                            return
                    except Exception as exc:
                        logger.warning("Groq streaming failed, falling back to non-stream/Gemini: %s", exc)

                # Fallback to non-streaming provider chain and yield full answer
                if settings.GEMINI_API_KEY:
                    ans = await self._call_gemini_async(messages)
                    yield ans
                    return

                if self.async_client:
                    ans = await self._call_groq_async(messages)
                    yield ans
                    return

                yield self._local_fallback_answer(query, snippets, self.detect_query_intent(query))
            finally:
                metrics.in_flight_llm_calls = max(0, metrics.in_flight_llm_calls - 1)

    def _local_fallback_answer(self, query: str, snippets: list[str], intent: str) -> str:
        """Intelligent local synthesis of passages when no LLM API key is configured."""
        query_words = set(re.findall(r"\b[a-zA-Z]{3,}\b", query.lower()))
        combined_text = " ".join(snippets)
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", combined_text) if len(s.strip()) > 10]
        scored_sentences = []
        for sent in sentences:
            sent_words = set(re.findall(r"\b[a-zA-Z]{3,}\b", sent.lower()))
            overlap = len(query_words.intersection(sent_words))
            scored_sentences.append((overlap, sent))
        scored_sentences.sort(key=lambda x: x[0], reverse=True)
        top_sentences = [sent for score, sent in scored_sentences if score > 0]
        if not top_sentences:
            top_sentences = [sent for _, sent in scored_sentences[:5]]

        if intent == "short":
            ans = " ".join(top_sentences[:2])
            if ans and not ans.endswith("."):
                ans += "."
            return f"Based on the document context: {ans}"
        if intent == "detailed":
            intro = f"Here is a comprehensive breakdown based on the document passages regarding '{query}':\n\n"
            bullet_points = []
            seen = set()
            for sent in top_sentences[:6]:
                if sent not in seen:
                    seen.add(sent)
                    bullet_points.append(f"- {sent}")
            return intro + "\n".join(bullet_points)
        ans = " ".join(top_sentences[:3])
        if ans and not ans.endswith("."):
            ans += "."
        return f"Based on the uploaded documents: {ans}"

    def generate_answer(self, query: str, snippets: list[str]) -> str:
        """Sync wrapper kept for legacy callers / LangGraph nodes."""
        if not snippets:
            return "No relevant content was found in the uploaded documents. Please ensure documents are uploaded and processed."
        intent = self.detect_query_intent(query)
        messages = self.build_messages(query, snippets)
        if self.client:
            for model_name in [self.model] + self.fallback_models:
                try:
                    chat_completion = self.client.chat.completions.create(
                        messages=messages,
                        model=model_name,
                        max_tokens=settings.MAX_OUTPUT_TOKENS,
                        timeout=settings.LLM_TIMEOUT_SECONDS,
                    )
                    ans = (chat_completion.choices[0].message.content or "").strip()
                    if ans:
                        return ans
                except Exception as exc:
                    logger.warning("Sync Groq call with %s failed: %s", model_name, exc)
                    continue
        return self._local_fallback_answer(query, snippets, intent)


groq_client = GroqClient()

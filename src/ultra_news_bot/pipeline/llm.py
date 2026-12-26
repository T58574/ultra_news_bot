"""Gemini router with Decision 1 evaluator, generative fallback, pacing, and quota logging."""

import asyncio
import json
import logging
import random
import re
import time
from collections import defaultdict
from typing import Any

from google import genai
from google.genai import types

from ..config import Settings
from ..db import BotDatabase
from ..models import DigestEntry, NewsItem, SelectedItem

logger = logging.getLogger(__name__)

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_monotonic = time.monotonic
DECISION_API_VERSION = "v1beta"
DECISION_DUP_THRESHOLD = 0.65
_DECISION_SCORE_CRITERIA = (
    "Skip: UX/design/marketing, phone/gadget review, local crime, gossip, or niche dev/CI",
    "Low impact",
    "Moderate interest",
    "Strong global/economy, biology/botany, space/science, or AI/robotics story",
    "Must-read major world event, scientific discovery, or AI/robotics breakthrough",
)


def is_decision_model(model: str) -> bool:
    """Return True if the model uses the Gemini Decisions API instead of generate_content."""
    return model.strip().lower().startswith("gemini-decision")


def _answer_field(answer: Any, field: str, default: Any = None) -> Any:
    if answer is None:
        return default
    if isinstance(answer, dict):
        return answer.get(field, default)
    return getattr(answer, field, default)


def is_rate_limit_error(exc: Exception) -> bool:
    """Return True if the exception indicates an API rate limit or quota exhaustion."""
    code = getattr(exc, "code", None)
    if code == 429:
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in ("429", "resource_exhausted", "quota", "rate limit", "rate_limit")
    )


def is_transient_error(exc: Exception) -> bool:
    """Return True for temporary overload, timeout, or rate-limit errors worth retrying."""
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    if is_rate_limit_error(exc):
        return True
    code = getattr(exc, "code", None)
    if code in (500, 502, 503, 504):
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in ("503", "unavailable", "high demand", "overloaded", "timeout", "timed out")
    )


class GeminiAllModelsFailedError(RuntimeError):
    """Raised when every candidate Gemini model fails for a pipeline step."""

    def __init__(self, errors: list[tuple[str, Exception]]) -> None:
        self.errors = errors
        self.is_rate_limit = any(is_rate_limit_error(exc) for _, exc in errors)
        summary = "; ".join(f"{model}: {exc}" for model, exc in errors)
        super().__init__(f"All Gemini models failed: {summary}")


def _extract_json(text: str) -> Any:
    match = _JSON_BLOCK_RE.search(text)
    raw = match.group(1).strip() if match else text.strip()
    return json.loads(raw)


class GeminiRouter:
    """Executes batched Gemini calls (Decisions API + generative) with pacing and fallback."""

    def __init__(self, settings: Settings, db: BotDatabase) -> None:
        self.settings = settings
        self.db = db
        self.warnings: list[str] = []
        self._last_request_at: float | None = None
        timeout_ms = max(5000, int(float(settings.gemini_timeout_seconds) * 1000))
        self._client = (
            genai.Client(
                api_key=settings.google_api_key,
                http_options=types.HttpOptions(timeout=timeout_ms),
            )
            if settings.google_api_key
            else None
        )

    def _model_candidates(self, primary: str) -> list[str]:
        seen: set[str] = set()
        ordered: list[str] = []
        for name in [primary, *self.settings.gemini_fallback_models]:
            if name and name not in seen and not is_decision_model(name):
                seen.add(name)
                ordered.append(name)
        return ordered

    def _backoff_delay(self, attempt: int) -> float:
        base = max(0.1, float(self.settings.gemini_backoff_base_seconds))
        cap = max(base, float(self.settings.gemini_backoff_max_seconds))
        delay = min(cap, base * (2**attempt))
        return delay + random.uniform(0.0, min(2.0, base * 0.25))

    async def _pace_request(self) -> None:
        """Enforce minimum delay between consecutive outbound Gemini API requests."""
        delay = max(0.0, float(self.settings.gemini_request_delay_seconds))
        if delay <= 0.0 or self._last_request_at is None:
            return
        elapsed = _monotonic() - self._last_request_at
        remaining = delay - elapsed
        if remaining > 0.0:
            logger.info("Pacing Gemini request: waiting %.1fs", remaining)
            await asyncio.sleep(remaining)

    async def _call_decisions(
        self,
        model: str,
        input_payload: str,
        questions: dict[str, Any],
    ) -> Any:
        if self._client is None:
            raise RuntimeError("GOOGLE_API_KEY is not configured")

        max_attempts = min(2, max(1, int(self.settings.gemini_max_attempts)))
        last_exc: Exception | None = None

        for attempt in range(max_attempts):
            try:
                await self._pace_request()
                call_timeout = max(10.0, float(self.settings.gemini_timeout_seconds) + 5.0)
                try:
                    response = await asyncio.wait_for(
                        asyncio.to_thread(
                            self._client.decisions.create,
                            model=model,
                            input=input_payload,
                            questions=questions,
                            api_version=DECISION_API_VERSION,
                        ),
                        timeout=call_timeout,
                    )
                finally:
                    self._last_request_at = _monotonic()

                self.db.record_llm_call(model)
                usage = _answer_field(response, "usage")
                total_tokens = _answer_field(usage, "total_input_tokens")
                if total_tokens is not None:
                    logger.info(
                        "Decisions API %s ok: %d questions, %s input tokens",
                        model,
                        len(questions),
                        total_tokens,
                    )
                return response
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Gemini Decisions call failed on %s (attempt %d/%d): %s",
                    model,
                    attempt + 1,
                    max_attempts,
                    exc,
                )
                has_more = attempt + 1 < max_attempts
                if has_more and is_transient_error(exc):
                    delay = self._backoff_delay(attempt)
                    logger.info(
                        "Transient Decisions API failure on %s; retrying in %.1fs",
                        model,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    if delay >= max(0.0, float(self.settings.gemini_request_delay_seconds)):
                        self._last_request_at = None
                else:
                    break

        assert last_exc is not None
        raise last_exc

    async def _call_json(self, primary_model: str, system_prompt: str, user_prompt: str) -> tuple[Any, str]:
        if self._client is None:
            raise RuntimeError("GOOGLE_API_KEY is not configured")

        candidates = self._model_candidates(primary_model)
        max_attempts = max(1, int(self.settings.gemini_max_attempts))
        errors: list[tuple[str, Exception]] = []
        rate_limited_models: list[str] = []
        overloaded_models: list[str] = []

        for attempt in range(max_attempts):
            errors = []
            for model in candidates:
                try:
                    await self._pace_request()
                    call_timeout = max(10.0, float(self.settings.gemini_timeout_seconds) + 5.0)
                    try:
                        response = await asyncio.wait_for(
                            asyncio.to_thread(
                                self._client.models.generate_content,
                                model=model,
                                contents=user_prompt,
                                config=types.GenerateContentConfig(
                                    system_instruction=system_prompt,
                                    temperature=0.2,
                                    response_mime_type="application/json",
                                ),
                            ),
                            timeout=call_timeout,
                        )
                    finally:
                        self._last_request_at = _monotonic()

                    self.db.record_llm_call(model)
                    text = response.text or ""
                    parsed = _extract_json(text)
                    for failed_model in rate_limited_models:
                        if failed_model != model:
                            self.warnings.append(
                                f"{failed_model}: упор в лимит (429), использован fallback -> {model}"
                            )
                    for failed_model in overloaded_models:
                        if failed_model != model and failed_model not in rate_limited_models:
                            self.warnings.append(
                                f"{failed_model}: перегрузка (503/5xx), использован fallback -> {model}"
                            )
                    return parsed, model
                except Exception as exc:
                    errors.append((model, exc))
                    if is_rate_limit_error(exc) and model not in rate_limited_models:
                        rate_limited_models.append(model)
                    elif is_transient_error(exc) and model not in overloaded_models:
                        overloaded_models.append(model)
                    logger.warning(
                        "Gemini call failed on model %s (attempt %d/%d): %s",
                        model,
                        attempt + 1,
                        max_attempts,
                        exc,
                    )

            has_more_attempts = attempt + 1 < max_attempts
            if has_more_attempts and any(is_transient_error(exc) for _, exc in errors):
                delay = self._backoff_delay(attempt)
                logger.info(
                    "Transient Gemini failure across %d candidates (attempt %d/%d); retrying in %.1fs",
                    len(candidates),
                    attempt + 1,
                    max_attempts,
                    delay,
                )
                await asyncio.sleep(delay)
                if delay >= max(0.0, float(self.settings.gemini_request_delay_seconds)):
                    self._last_request_at = None
            else:
                break

        raise GeminiAllModelsFailedError(errors)

    async def _select_with_decision_model(
        self,
        decision_model: str,
        candidates: list[NewsItem],
        categories_cfg: dict[str, Any],
        top_n: int,
        recent_titles: list[str] | None = None,
        edition_focus: str = "",
    ) -> tuple[list[SelectedItem], str]:
        """Two-phase Decisions API evaluator: score all candidates, then classify & dedup shortlist."""
        active_cats = {
            cid: str(cfg.get("label") or cid)
            for cid, cfg in categories_cfg.items()
            if cfg.get("enabled", True)
        }
        if not active_cats:
            active_cats = {"ai_tech": "ИИ, роботы и технологии"}
        default_cat = next(iter(active_cats))

        compact_all = [
            {
                "id": idx,
                "src": item.source_name,
                "cat": item.category,
                "score": item.score,
                "title": item.title,
                "snippet": item.snippet[:180],
            }
            for idx, item in enumerate(candidates)
        ]
        focus_line = f"Edition focus: {edition_focus}\n" if edition_focus else ""
        phase1_input = (
            "Editorial rubric for a globally minded reader (Europe/global perspective, not Russia/CIS local):\n"
            "- Prioritize:\n"
            "  1) Major world news & global macroeconomics (geopolitics, Europe/EU, central banks, trade, energy, major market shifts).\n"
            "  2) Biology, botany, plant science, ecology, evolution, wildlife, and notable medical/neuroscience discoveries.\n"
            "  3) Space exploration, astronomy, physics, energy, and fundamental science breakthroughs.\n"
            "  4) Major AI models/agents, robotics/humanoids/physical AI, and frontier technology.\n"
            "- STRICTLY SKIP: UX/UI design, product management, digital marketing/SEO, smartphone/camera/consumer gadget reviews, "
            "local crime/accidents, celebrity/sports gossip, daily partisan political noise, and niche dev/CI/compiler tooling.\n"
            f"{focus_line}"
            f"Candidates:\n{json.dumps(compact_all, ensure_ascii=False)}"
        )
        phase1_questions = {
            f"s_{idx}": {
                "type": "score",
                "instructions": f"Rate relevance and impact of item id={idx} using the editorial rubric.",
                "criteria": list(_DECISION_SCORE_CRITERIA),
            }
            for idx in range(len(candidates))
        }

        resp1 = await self._call_decisions(decision_model, phase1_input, phase1_questions)
        answers1 = _answer_field(resp1, "answers", {}) or {}
        if not answers1:
            raise RuntimeError("Decisions API returned empty phase-1 answers")

        scored: list[tuple[float, float, int, NewsItem]] = []
        for idx, item in enumerate(candidates):
            ans = answers1.get(f"s_{idx}")
            raw_score = _answer_field(ans, "score", 0.0)
            try:
                d_score = float(raw_score)
            except (TypeError, ValueError):
                d_score = 0.0
            scored.append((d_score, float(item.rank_score), idx, item))

        scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
        shortlist_limit = min(len(scored), max(top_n * 2, top_n + 10))
        shortlist = scored[:shortlist_limit]

        # Phase 2: assign category and detect semantic duplicates across shortlist + 72h history
        shortlist_payload = [
            {
                "id": pos,
                "src": item.source_name,
                "cat": item.category,
                "title": item.title,
                "snippet": item.snippet[:180],
            }
            for pos, (_, _, _, item) in enumerate(shortlist)
        ]
        recent_slice = (recent_titles or [])[:25]
        recent_block = (
            f"Recently covered titles (last 72h):\n{json.dumps(recent_slice, ensure_ascii=False)}\n"
            if recent_slice
            else ""
        )
        phase2_input = (
            f"{recent_block}"
            f"Shortlist (ordered by editorial priority):\n"
            f"{json.dumps(shortlist_payload, ensure_ascii=False)}"
        )
        phase2_questions: dict[str, Any] = {}
        for pos in range(len(shortlist)):
            phase2_questions[f"c_{pos}"] = {
                "type": "choice",
                "instructions": f"Pick the single best category for item id={pos}.",
                "criteria": active_cats,
            }
            if pos > 0 or recent_slice:
                dup_scope = (
                    f"an earlier item (id < {pos}) in Shortlist or any title in Recently covered titles"
                    if pos > 0 and recent_slice
                    else (
                        f"an earlier item (id < {pos}) in Shortlist"
                        if pos > 0
                        else "any title in Recently covered titles"
                    )
                )
                phase2_questions[f"d_{pos}"] = {
                    "type": "noul",
                    "instructions": f"Does item id={pos} cover the exact same news event as {dup_scope}?",
                }

        resp2 = await self._call_decisions(decision_model, phase2_input, phase2_questions)
        answers2 = _answer_field(resp2, "answers", {}) or {}

        evaluated: list[tuple[float, float, NewsItem, str]] = []
        for pos, (d_score, _, _, item) in enumerate(shortlist):
            cat_ans = answers2.get(f"c_{pos}")
            chosen_cat = str(_answer_field(cat_ans, "choice", "") or item.category)
            if chosen_cat not in active_cats:
                chosen_cat = item.category if item.category in active_cats else default_cat

            dup_ans = answers2.get(f"d_{pos}")
            raw_dup = _answer_field(dup_ans, "noul", 0.0) if dup_ans is not None else 0.0
            try:
                dup_prob = float(raw_dup)
            except (TypeError, ValueError):
                dup_prob = 0.0
            evaluated.append((d_score, dup_prob, item, chosen_cat))

        non_dups = [row for row in evaluated if row[1] < DECISION_DUP_THRESHOLD]
        pool = non_dups if len(non_dups) >= min(3, len(evaluated)) else sorted(
            evaluated, key=lambda r: (r[1] >= DECISION_DUP_THRESHOLD, -r[0])
        )

        max_per_src = max(1, int(self.settings.max_items_per_source))
        cat_soft_cap = max(2, min(3, (top_n + len(active_cats) - 1) // len(active_cats)))
        selected: list[SelectedItem] = []
        selected_uids: set[str] = set()
        src_counts: dict[str, int] = defaultdict(int)
        cat_counts: dict[str, int] = defaultdict(int)

        # Pass 1: enforce both source cap and soft category balance
        for d_score, _, item, chosen_cat in pool:
            if len(selected) >= top_n:
                break
            if src_counts[item.source_name] >= max_per_src:
                continue
            if cat_counts[chosen_cat] >= cat_soft_cap:
                continue
            selected.append(
                SelectedItem(
                    uid=item.uid,
                    category=chosen_cat,
                    reason=f"decision_score={d_score:.2f}",
                )
            )
            selected_uids.add(item.uid)
            src_counts[item.source_name] += 1
            cat_counts[chosen_cat] += 1

        # Pass 2: fill any remaining slots by highest score while still respecting source cap
        if len(selected) < top_n:
            for d_score, _, item, chosen_cat in pool:
                if len(selected) >= top_n:
                    break
                if item.uid in selected_uids or src_counts[item.source_name] >= max_per_src:
                    continue
                selected.append(
                    SelectedItem(
                        uid=item.uid,
                        category=chosen_cat,
                        reason=f"decision_score={d_score:.2f}",
                    )
                )
                selected_uids.add(item.uid)
                src_counts[item.source_name] += 1

        return selected[:top_n], decision_model

    async def _select_with_generative_model(
        self,
        primary_model: str,
        candidates: list[NewsItem],
        categories_cfg: dict[str, Any],
        top_n: int,
        recent_titles: list[str] | None = None,
        edition_focus: str = "",
    ) -> tuple[list[SelectedItem], str]:
        """Generative JSON fallback selector for Step 1."""
        active_cats = [cid for cid, cfg in categories_cfg.items() if cfg.get("enabled", True)]
        default_cat = active_cats[0] if active_cats else "ai_tech"
        cat_desc = ", ".join(
            f"{cid} ({cfg['label']})"
            for cid, cfg in categories_cfg.items()
            if cfg.get("enabled", True)
        )
        compact_list = [
            {
                "uid": item.uid,
                "src": item.source_name,
                "cat": item.category,
                "score": item.score,
                "title": item.title,
                "snippet": item.snippet[:220],
            }
            for item in candidates
        ]

        system_prompt = (
            "You are a senior editor of a concise global daily news brief (global & European perspective). "
            "Select the most impactful, non-duplicate stories across four pillars: "
            "(1) major world events & macroeconomics, (2) biology, botany, plant science & nature, "
            "(3) space & fundamental science, (4) AI breakthroughs, robotics & frontier tech. "
            "STRICTLY SKIP UX/UI design, product management, digital marketing/SEO, consumer phone/camera/gadget reviews, "
            "local crime, celebrity/sports gossip, routine political bickering, and niche developer/CI/compiler internals. "
            "Merge stories about the exact same event (keep the highest-signal uid). "
            "Diversify sources (max 2 per publication) and aim for 2-3 strong stories per active category. "
            f"Active categories: {cat_desc}. "
            'Return strict JSON: {"selected": [{"uid": "...", "category": "...", "reason": "short"}]}'
        )
        recent_block = ""
        if recent_titles:
            recent_block = (
                "\nRecently covered topics (DO NOT select stories about the same events):\n"
                + json.dumps(recent_titles[:25], ensure_ascii=False)
                + "\n"
            )
        focus_block = f"Edition focus: {edition_focus}\n" if edition_focus else ""
        user_prompt = (
            f"Pick up to {top_n} best items from these {len(compact_list)} candidates:\n"
            + focus_block
            + recent_block
            + json.dumps(compact_list, ensure_ascii=False)
        )

        data, used_model = await self._call_json(primary_model, system_prompt, user_prompt)
        raw_selected = data.get("selected", []) if isinstance(data, dict) else []
        valid_uids = {item.uid for item in candidates}
        selected: list[SelectedItem] = []
        seen_uids: set[str] = set()
        for entry in raw_selected:
            uid = str(entry.get("uid", ""))
            if uid in valid_uids and uid not in seen_uids:
                seen_uids.add(uid)
                selected.append(
                    SelectedItem(
                        uid=uid,
                        category=str(entry.get("category") or default_cat),
                        reason=str(entry.get("reason") or ""),
                    )
                )
        return selected[:top_n], used_model

    async def select_top_items(
        self,
        candidates: list[NewsItem],
        categories_cfg: dict[str, Any],
        top_n: int,
        recent_titles: list[str] | None = None,
        edition_focus: str = "",
    ) -> tuple[list[SelectedItem], str]:
        """Step 1: pick top_n non-duplicate high-signal items (Decision 1 with generative fallback)."""
        if not candidates:
            return [], self.settings.gemini_filter_model

        filter_model = self.settings.gemini_filter_model
        if is_decision_model(filter_model):
            decision_candidates = [filter_model]
            for m in self.settings.gemini_fallback_models:
                if is_decision_model(m) and m not in decision_candidates:
                    decision_candidates.append(m)

            failed_decisions: list[tuple[str, Exception]] = []
            for d_model in decision_candidates:
                try:
                    selected, used_model = await self._select_with_decision_model(
                        d_model,
                        candidates,
                        categories_cfg=categories_cfg,
                        top_n=top_n,
                        recent_titles=recent_titles,
                        edition_focus=edition_focus,
                    )
                    if selected:
                        for failed_model, failed_exc in failed_decisions:
                            if is_rate_limit_error(failed_exc):
                                self.warnings.append(
                                    f"{failed_model}: упор в лимит (429), использован fallback -> {used_model}"
                                )
                            elif is_transient_error(failed_exc):
                                self.warnings.append(
                                    f"{failed_model}: перегрузка (503/5xx), использован fallback -> {used_model}"
                                )
                            else:
                                self.warnings.append(
                                    f"{failed_model}: ошибка отбора, использован fallback -> {used_model}"
                                )
                        return selected, used_model
                    raise RuntimeError("Decisions API produced empty selection")
                except Exception as exc:
                    failed_decisions.append((d_model, exc))
                    logger.warning(
                        "Decision model %s failed (%s); trying next fallback",
                        d_model,
                        exc,
                    )

            gen_candidates = [
                m for m in self.settings.gemini_fallback_models if not is_decision_model(m)
            ]
            fallback_primary = (
                gen_candidates[0] if gen_candidates else self.settings.gemini_summary_model
            )
            selected, used_model = await self._select_with_generative_model(
                fallback_primary,
                candidates,
                categories_cfg=categories_cfg,
                top_n=top_n,
                recent_titles=recent_titles,
                edition_focus=edition_focus,
            )
            last_exc = failed_decisions[-1][1]
            if is_rate_limit_error(last_exc):
                self.warnings.append(
                    f"{filter_model}: упор в лимит (429), использован fallback -> {used_model}"
                )
            elif is_transient_error(last_exc):
                self.warnings.append(
                    f"{filter_model}: перегрузка (503/5xx), использован fallback -> {used_model}"
                )
            else:
                self.warnings.append(
                    f"{filter_model}: ошибка отбора, использован fallback -> {used_model}"
                )
            return selected, used_model

        return await self._select_with_generative_model(
            filter_model,
            candidates,
            categories_cfg=categories_cfg,
            top_n=top_n,
            recent_titles=recent_titles,
            edition_focus=edition_focus,
        )

    async def summarize_digest(
        self,
        items: list[NewsItem],
    ) -> tuple[list[DigestEntry], str, str]:
        """Step 2: write crisp Russian summaries + edition TL;DR in one call."""
        payload = [
            {
                "uid": item.uid,
                "category": item.category,
                "source": item.source_name,
                "score": item.score,
                "title": item.title,
                "url": item.url,
                "discussion_url": item.discussion_url,
                "text": (item.full_text or item.snippet or item.title)[:2500],
            }
            for item in items
        ]

        system_prompt = (
            "Ты главный редактор короткого ежедневного дайджеста мировых событий, науки, биологии и технологий. "
            "Пиши на живом, ясном, плотном русском языке, без канцелярита, воды, клише и нравоучений. "
            "Верни строгий JSON:\n"
            '{"tldr": "...", "entries": [{"uid": "...", "headline": "...", "summary": "..."}]}\n'
            "Правила:\n"
            "- tldr: 1–2 коротких предложения (до 200 символов), главная картина дня.\n"
            "- headline: точный, лаконичный заголовок (до 85 символов) без кликбейта.\n"
            "- summary: максимально ёмкая выжимка в 1–2 предложения (до 220 символов) — только конкретный факт, "
            "ключевая цифра и суть, почему это важно. Никаких вступлений и «инсайтов»."
        )
        user_prompt = json.dumps(payload, ensure_ascii=False)

        data, used_model = await self._call_json(
            self.settings.gemini_summary_model, system_prompt, user_prompt
        )
        raw_entries = data.get("entries", []) if isinstance(data, dict) else []
        tldr = str(data.get("tldr") or "").strip() if isinstance(data, dict) else ""
        by_uid = {item.uid: item for item in items}

        entries: list[DigestEntry] = []
        for raw in raw_entries:
            uid = str(raw.get("uid", ""))
            item = by_uid.get(uid)
            if not item:
                continue
            source_label = (
                f"{item.source_name} ({item.score}↑)"
                if item.score > 0
                else item.source_name
            )
            entries.append(
                DigestEntry(
                    uid=uid,
                    category=item.category,
                    headline=str(raw.get("headline") or item.title).strip(),
                    summary=str(raw.get("summary") or item.snippet).strip(),
                    insight="",
                    source_label=source_label,
                    url=item.url,
                    discussion_url=item.discussion_url,
                    image_url=item.image_url,
                )
            )
        return entries, used_model, tldr

    async def summarize_weekly(
        self,
        digests_text: str,
        period_label: str,
    ) -> tuple[dict[str, Any], str]:
        """Synthesize 3-5 macro trends from the past week's saved digests."""
        system_prompt = (
            "Ты главный редактор ежедневного дайджеста мировых событий, экономики, биологии, науки и технологий. "
            "Проанализируй все выпуски за неделю и собери ёмкие «Итоги недели» на живом русском языке без воды.\n"
            "Верни строгий JSON:\n"
            "{\n"
            '  "tldr": "1–2 предложения: главная картина недели",\n'
            '  "trends": [\n'
            '    {"title": "Короткий заголовок тренда", "summary": "1–2 плотных предложения, связывающие события недели", "takeaway": "1 короткий вывод по сути"}\n'
            "  ],\n"
            '  "watch_next": "1 предложение: за чем следить на следующей неделе"\n'
            "}\n"
            "Собери от 3 до 5 сильных трендов, объединяя связанные события недели в общую картину."
        )
        user_prompt = f"Период: {period_label}\n\nМатериалы выпусков недели:\n{digests_text[:35000]}"
        data, used_model = await self._call_json(
            self.settings.gemini_summary_model, system_prompt, user_prompt
        )
        return (data if isinstance(data, dict) else {}), used_model

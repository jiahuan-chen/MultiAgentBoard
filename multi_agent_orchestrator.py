"""
Multi-Agent Blind-Review & Merge Orchestrator (MVP)
Zero-dependency Python 3.10+ implementation using ThreadPoolExecutor + stdlib.

Usage:
  1. Dry-run with built-in mock models (no API key needed):
     python multi_agent_orchestrator.py --mock

  2. Run with OpenAI-compatible APIs:
     $env:OPENAI_API_KEY="your_key"
     python multi_agent_orchestrator.py --question "如何设计高并发秒杀系统？"
"""

from __future__ import annotations

import argparse
import json
import os
import random
import string
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol


# ---------------------------------------------------------------------------
# 1. Data Structures (Single Run Table)
# ---------------------------------------------------------------------------

@dataclass
class AgentConfig:
    agent_id: str
    role: str
    model: str
    base_url: str = "https://api.openai.com/v1"
    api_key_env: str = "OPENAI_API_KEY"
    system_prompt: str = "You are a helpful, rigorous technical expert."


@dataclass
class Answer:
    answer_id: str
    agent_id: str
    content: str


@dataclass
class Review:
    reviewer_agent_id: str
    answer_id: str
    scores: dict[str, float]  # {"正确性": x, "完整性": y, "可执行性": z}
    weaknesses: list[str]
    suggestions: list[str]
    rank: int


@dataclass
class FinalResult:
    final_answer: str
    unresolved: list[str]
    confidence: float
    top2_answer_ids: list[str]
    score_board: dict[str, float]
    extra_round_triggered: bool = False


@dataclass
class Run:
    run_id: str
    question: str
    rubric: list[str]
    agents: list[AgentConfig]
    answers: list[Answer] = field(default_factory=list)
    reviews: list[Review] = field(default_factory=list)
    final: FinalResult | None = None


# ---------------------------------------------------------------------------
# 2. ModelAdapter (Unified API Layer + Mock Adapter)
# ---------------------------------------------------------------------------

class ModelAdapter(Protocol):
    def generate(
        self,
        agent: AgentConfig,
        user_prompt: str,
        json_mode: bool = False,
    ) -> str:
        ...


class OpenAICompatibleAdapter:
    """Calls any OpenAI-compatible /chat/completions endpoint using stdlib."""

    def __init__(self, timeout: int = 60) -> None:
        self.timeout = timeout

    def generate(
        self,
        agent: AgentConfig,
        user_prompt: str,
        json_mode: bool = False,
    ) -> str:
        api_key = os.getenv(agent.api_key_env, "")
        if not api_key:
            raise RuntimeError(f"Missing env var {agent.api_key_env} for {agent.agent_id}")

        url = f"{agent.base_url.rstrip('/')}/chat/completions"
        payload: dict[str, Any] = {
            "model": agent.model,
            "messages": [
                {"role": "system", "content": agent.system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.4,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]


class MockModelAdapter:
    """Deterministic/randomized mock adapter for testing the full pipeline locally."""

    def generate(
        self,
        agent: AgentConfig,
        user_prompt: str,
        json_mode: bool = False,
    ) -> str:
        time.sleep(0.05)
        if not json_mode:
            return (
                f"[{agent.role} 方案]\n"
                f"针对问题：{user_prompt[:40]}...\n"
                f"1. 核心思路：采用分层解耦与异步削峰。\n"
                f"2. 关键步骤：限流 -> 队列 -> 幂等落库。\n"
                f"3. 风险控制：熔断降级与监控告警。"
            )

        if "final_answer" in user_prompt and "unresolved" in user_prompt:
            return json.dumps(
                {
                    "final_answer": (
                        "综合 Top2 方案与全部评审意见后的最终可执行方案：\n"
                        "1. 网关层限流与本地缓存；\n"
                        "2. Redis 预扣库存 + MQ 异步削峰；\n"
                        "3. 数据库乐观锁幂等落库与对账兜底。"
                    ),
                    "unresolved": ["极端热点 Key 下的 Redis 分片倾斜处理细节"],
                    "confidence": round(random.uniform(0.78, 0.95), 2),
                },
                ensure_ascii=False,
            )

        # Blind review JSON
        return json.dumps(
            {
                "scores": {
                    "正确性": round(random.uniform(7.5, 9.5), 1),
                    "完整性": round(random.uniform(7.0, 9.2), 1),
                    "可执行性": round(random.uniform(7.2, 9.4), 1),
                },
                "weaknesses": ["缺少边界压测指标"],
                "suggestions": ["补充降级阈值与回滚策略"],
                "rank": random.randint(1, 3),
            },
            ensure_ascii=False,
        )


# ---------------------------------------------------------------------------
# 3. Anonymizer (Isolates agent_id from reviewers)
# ---------------------------------------------------------------------------

class Anonymizer:
    @staticmethod
    def anonymize(answers: list[Answer]) -> list[Answer]:
        shuffled = list(answers)
        random.shuffle(shuffled)
        labels = list(string.ascii_uppercase)
        anonymized: list[Answer] = []
        for idx, ans in enumerate(shuffled):
            anonymized.append(
                Answer(
                    answer_id=labels[idx],
                    agent_id=ans.agent_id,  # kept internally; NEVER sent to reviewers
                    content=ans.content,
                )
            )
        return anonymized


# ---------------------------------------------------------------------------
# 4. Aggregator (Trimmed Mean per Dimension)
# ---------------------------------------------------------------------------

class Aggregator:
    @staticmethod
    def _trimmed_mean(values: list[float]) -> float:
        if len(values) >= 3:
            ordered = sorted(values)[1:-1]
            return sum(ordered) / len(ordered)
        return sum(values) / len(values) if values else 0.0

    @classmethod
    def aggregate(
        cls,
        answers: list[Answer],
        reviews: list[Review],
        rubric: list[str],
    ) -> list[tuple[str, float]]:
        """Returns [(answer_id, total_score), ...] sorted descending."""
        by_answer: dict[str, dict[str, list[float]]] = {
            a.answer_id: {dim: [] for dim in rubric} for a in answers
        }
        for rev in reviews:
            if rev.answer_id not in by_answer:
                continue
            for dim in rubric:
                if dim in rev.scores:
                    by_answer[rev.answer_id][dim].append(float(rev.scores[dim]))

        totals: list[tuple[str, float]] = []
        for answer_id, dim_scores in by_answer.items():
            dim_means = [cls._trimmed_mean(vals) for vals in dim_scores.values()]
            overall = sum(dim_means) / len(dim_means) if dim_means else 0.0
            totals.append((answer_id, round(overall, 4)))

        totals.sort(key=lambda x: x[1], reverse=True)
        return totals


# ---------------------------------------------------------------------------
# 5. Deterministic Controller (State Machine)
# ---------------------------------------------------------------------------

class OrchestratorController:
    def __init__(
        self,
        adapter: ModelAdapter,
        merger_agent: AgentConfig,
        confidence_threshold: float = 0.80,
        min_gap_ratio: float = 0.05,
        max_workers: int = 8,
    ) -> None:
        self.adapter = adapter
        self.merger_agent = merger_agent
        self.confidence_threshold = confidence_threshold
        self.min_gap_ratio = min_gap_ratio
        self.max_workers = max_workers

    def _step_answer(self, run: Run, extra_context: str = "") -> list[Answer]:
        prompt = f"问题：{run.question}\n评分标准：{', '.join(run.rubric)}"
        if extra_context:
            prompt += f"\n\n请重点补充以下争议点：\n{extra_context}"

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            contents = list(
                pool.map(lambda a: self.adapter.generate(a, prompt, json_mode=False), run.agents)
            )
        raw_answers = [
            Answer(answer_id=str(i), agent_id=agent.agent_id, content=content)
            for i, (agent, content) in enumerate(zip(run.agents, contents))
        ]
        return Anonymizer.anonymize(raw_answers)

    def _step_blind_review(self, run: Run) -> list[Review]:
        def review_one(pair: tuple[AgentConfig, Answer]) -> Review:
            reviewer, target = pair
            # Strictly pass ONLY {answer_id, content, rubric}; NEVER pass agent_id
            payload = {
                "answer_id": target.answer_id,
                "content": target.content,
                "rubric": run.rubric,
            }
            prompt = (
                "请对以下匿名答案进行盲评，严格返回 JSON："
                '{"scores":{"正确性":0-10,"完整性":0-10,"可执行性":0-10},'
                '"weaknesses":[],"suggestions":[],"rank":1}\n'
                f"待评内容：{json.dumps(payload, ensure_ascii=False)}"
            )
            raw = self.adapter.generate(reviewer, prompt, json_mode=True)
            parsed = json.loads(raw)
            return Review(
                reviewer_agent_id=reviewer.agent_id,
                answer_id=target.answer_id,
                scores=parsed["scores"],
                weaknesses=parsed.get("weaknesses", []),
                suggestions=parsed.get("suggestions", []),
                rank=int(parsed.get("rank", 1)),
            )

        pairs = [
            (reviewer, ans)
            for reviewer in run.agents
            for ans in run.answers
            if ans.agent_id != reviewer.agent_id  # 禁止评自己的答案
        ]
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            return list(pool.map(review_one, pairs))

    def _step_merge(
        self,
        run: Run,
        ranked: list[tuple[str, float]],
    ) -> FinalResult:
        top2_ids = [aid for aid, _ in ranked[:2]]
        ans_map = {a.answer_id: a.content for a in run.answers}
        top2_payload = {aid: ans_map[aid] for aid in top2_ids}
        all_feedback = [
            {
                "answer_id": r.answer_id,
                "weaknesses": r.weaknesses,
                "suggestions": r.suggestions,
            }
            for r in run.reviews
        ]
        prompt = (
            "你是终审 Merger。请基于 Top2 答案与全部改进意见，逐条吸收有效建议，"
            '输出严格 JSON：{"final_answer": "...", "unresolved": ["..."], "confidence": 0.0-1.0}\n'
            f"问题：{run.question}\n"
            f"Top2 答案：{json.dumps(top2_payload, ensure_ascii=False)}\n"
            f"全部改进意见：{json.dumps(all_feedback, ensure_ascii=False)}"
        )
        raw = self.adapter.generate(self.merger_agent, prompt, json_mode=True)
        parsed = json.loads(raw)
        return FinalResult(
            final_answer=parsed["final_answer"],
            unresolved=parsed.get("unresolved", []),
            confidence=float(parsed.get("confidence", 0.0)),
            top2_answer_ids=top2_ids,
            score_board=dict(ranked),
        )

    def run(self, question: str, agents: list[AgentConfig], rubric: list[str]) -> Run:
        run_obj = Run(
            run_id=str(uuid.uuid4())[:8],
            question=question,
            rubric=rubric,
            agents=agents,
        )

        # Step 1 & 2: Concurrent Answer + Anonymize
        run_obj.answers = self._step_answer(run_obj)
        # Step 3: Concurrent Blind Review (excluding self)
        run_obj.reviews = self._step_blind_review(run_obj)
        # Step 4: Trimmed Mean Aggregation
        ranked = Aggregator.aggregate(run_obj.answers, run_obj.reviews, run_obj.rubric)
        # Step 5: Merge Top2 + Feedback
        final = self._step_merge(run_obj, ranked)

        # Step 6: Conditional Follow-up Round (< 5% gap OR low confidence)
        gap_ratio = (
            (ranked[0][1] - ranked[1][1]) / ranked[0][1]
            if len(ranked) >= 2 and ranked[0][1] > 0
            else 1.0
        )
        if (gap_ratio < self.min_gap_ratio or final.confidence < self.confidence_threshold) and final.unresolved:
            disputes = "\n".join(f"- {u}" for u in final.unresolved)
            run_obj.answers = self._step_answer(run_obj, extra_context=disputes)
            run_obj.reviews = self._step_blind_review(run_obj)
            ranked = Aggregator.aggregate(run_obj.answers, run_obj.reviews, run_obj.rubric)
            final = self._step_merge(run_obj, ranked)
            final.extra_round_triggered = True

        run_obj.final = final
        return run_obj


# ---------------------------------------------------------------------------
# 6. CLI Entrypoint
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Multi-Agent Blind Review Orchestrator")
    parser.add_argument("--question", default="如何设计一个高并发秒杀系统？")
    parser.add_argument("--mock", action="store_true", help="Use built-in mock models")
    args = parser.parse_args()

    agents = [
        AgentConfig(agent_id="agent_arch", role="架构师", model="gpt-4o-mini"),
        AgentConfig(agent_id="agent_perf", role="性能专家", model="gpt-4o-mini"),
        AgentConfig(agent_id="agent_sec", role="安全与稳定性专家", model="gpt-4o-mini"),
        AgentConfig(agent_id="agent_dba", role="数据一致性专家", model="gpt-4o-mini"),
    ]
    merger = AgentConfig(agent_id="merger", role="终审合并专家", model="gpt-4o-mini")
    rubric = ["正确性", "完整性", "可执行性"]

    adapter: ModelAdapter = MockModelAdapter() if args.mock else OpenAICompatibleAdapter()
    controller = OrchestratorController(adapter=adapter, merger_agent=merger)

    result = controller.run(question=args.question, agents=agents, rubric=rubric)
    print(json.dumps(asdict(result), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

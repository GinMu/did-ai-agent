"""进程内指标:计数器 + 直方图,直接输出 Prometheus 文本格式。

为什么不用 prometheus_client:这里只有六个指标,依赖换来的是一整套注册表与
多进程语义;而我们是单 worker(见 Dockerfile),一个带锁的字典就够,也更好测试。

指标命名与 `docs/evaluation-observability.md` 保持一致:

    agent_chat_total{status}
    agent_turn_latency_ms{phase}
    agent_llm_latency_ms
    agent_tool_latency_ms{tool}
    agent_tool_call_total{tool,kind}
    agent_guard_hit_total{type}
    agent_tokens_total{direction}
    agent_errors_total{code}
"""

from __future__ import annotations

import threading
from collections import defaultdict
from dataclasses import dataclass, field

DEFAULT_BUCKETS: tuple[float, ...] = (50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000)


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels_text(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{key}="{_escape(value)}"' for key, value in labels)
    return "{" + inner + "}"


def _number(value: float) -> str:
    return f"{value:g}"


@dataclass
class _Histogram:
    buckets: tuple[float, ...] = DEFAULT_BUCKETS
    counts: list[int] = field(default_factory=lambda: [0] * len(DEFAULT_BUCKETS))
    total: float = 0.0
    count: int = 0

    def observe(self, value: float) -> None:
        self.count += 1
        self.total += value
        # 只记"落入的第一个桶",渲染时再累加 —— 否则桶值会被算两次
        for index, bound in enumerate(self.buckets):
            if value <= bound:
                self.counts[index] += 1
                break


class Metrics:
    """线程安全的计数器/直方图集合;`render()` 输出 Prometheus 文本。"""

    def __init__(self, buckets: tuple[float, ...] = DEFAULT_BUCKETS) -> None:
        self._buckets = buckets
        self._lock = threading.Lock()
        self._counters: dict[str, dict[tuple[tuple[str, str], ...], float]] = defaultdict(dict)
        self._histograms: dict[str, dict[tuple[tuple[str, str], ...], _Histogram]] = defaultdict(
            dict
        )

    @staticmethod
    def _key(labels: dict[str, str]) -> tuple[tuple[str, str], ...]:
        return tuple(sorted((str(key), str(value)) for key, value in labels.items()))

    def inc(self, name: str, value: float = 1.0, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            series = self._counters[name]
            series[key] = series.get(key, 0.0) + value

    def observe(self, name: str, value: float, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            series = self._histograms[name]
            histogram = series.get(key)
            if histogram is None:
                histogram = _Histogram(buckets=self._buckets, counts=[0] * len(self._buckets))
                series[key] = histogram
            histogram.observe(value)

    def render(self) -> str:
        """Prometheus 文本格式;按名字排序,方便测试与人工比对。"""
        with self._lock:
            counters = {name: dict(series) for name, series in self._counters.items()}
            histograms = {
                name: {
                    key: _Histogram(
                        buckets=h.buckets, counts=list(h.counts), total=h.total, count=h.count
                    )
                    for key, h in series.items()
                }
                for name, series in self._histograms.items()
            }

        lines: list[str] = []
        for name in sorted(counters):
            lines.append(f"# TYPE {name} counter")
            for key in sorted(counters[name]):
                lines.append(f"{name}{_labels_text(key)} {_number(counters[name][key])}")
        for name in sorted(histograms):
            lines.append(f"# TYPE {name} histogram")
            for key, histogram in sorted(histograms[name].items()):
                cumulative = 0
                for bound, count in zip(histogram.buckets, histogram.counts, strict=False):
                    cumulative += count
                    lines.append(
                        f"{name}_bucket{_labels_text((*key, ('le', _number(float(bound)))))} "
                        f"{cumulative}"
                    )
                lines.append(
                    f"{name}_bucket{_labels_text((*key, ('le', '+Inf')))} {histogram.count}"
                )
                lines.append(f"{name}_sum{_labels_text(key)} {_number(histogram.total)}")
                lines.append(f"{name}_count{_labels_text(key)} {histogram.count}")
        return "\n".join(lines) + ("\n" if lines else "")

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._histograms.clear()

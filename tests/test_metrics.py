"""指标登记与 Prometheus 文本渲染(纯单元测试)。"""

from did_ai_agent.metrics import Metrics


def test_counters_render_with_sorted_labels():
    metrics = Metrics()
    metrics.inc("agent_chat_total", status="ok")
    metrics.inc("agent_chat_total", status="ok")
    metrics.inc("agent_chat_total", status="error")

    text = metrics.render()
    assert "# TYPE agent_chat_total counter" in text
    assert 'agent_chat_total{status="error"} 1' in text
    assert 'agent_chat_total{status="ok"} 2' in text


def test_histogram_buckets_are_cumulative():
    metrics = Metrics()
    for value in (10, 60, 3000):
        metrics.observe("agent_llm_latency_ms", value)

    text = metrics.render()
    assert 'agent_llm_latency_ms_bucket{le="50"} 1' in text
    assert 'agent_llm_latency_ms_bucket{le="100"} 2' in text
    assert 'agent_llm_latency_ms_bucket{le="10000"} 3' in text
    assert 'agent_llm_latency_ms_bucket{le="+Inf"} 3' in text
    assert "agent_llm_latency_ms_sum 3070" in text
    assert "agent_llm_latency_ms_count 3" in text


def test_labels_are_sorted_and_escaped():
    metrics = Metrics()
    metrics.inc("demo_total", b='q"uote', a="line\nbreak")
    assert 'demo_total{a="line\\nbreak",b="q\\"uote"} 1' in metrics.render()


def test_reset_clears_everything():
    metrics = Metrics()
    metrics.inc("agent_errors_total", code="internal")
    metrics.observe("agent_tool_latency_ms", 12, tool="list_credentials")
    metrics.reset()
    assert metrics.render() == ""

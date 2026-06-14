from __future__ import annotations

import os
import json
import re
from pathlib import Path


def test_event_strict_search_words_levels(monkeypatch) -> None:
    from workflow import event_analysis_pipeline as p

    monkeypatch.setenv("SONA_EVENT_QUERY_STRICT_MODE", "true")
    user_query = "12306回应家长和孩子相隔14个车厢事件"
    base_words = ["12306回应家长和孩子相隔14个车厢事件", "高铁", "回应"]

    w1, level1 = p._pick_search_words_for_round(base_words=base_words, user_query=user_query, round_idx=1)
    assert level1 == "core"
    assert "铁路12306" in w1
    assert any("相隔" in x and "车厢" in x for x in w1)

    w2, level2 = p._pick_search_words_for_round(base_words=base_words, user_query=user_query, round_idx=2)
    assert level2 in {"extended", "core"}
    assert len(w2) >= len(w1)

    w3, level3 = p._pick_search_words_for_round(base_words=base_words, user_query=user_query, round_idx=3)
    assert level3 == "broad"
    assert len(w3) >= len(w2)


def test_topic_relevance_composite_has_phrase_signal() -> None:
    from workflow import event_analysis_pipeline as p

    relevance = p._topic_relevance_metrics(
        user_query="12306回应家长孩子相隔14车厢",
        search_words=["铁路12306", "家长孩子相隔14车厢"],
        top_keywords=["铁路12306", "相隔14车厢", "回应", "安置", "乘务员"],
    )
    assert relevance["coverage"] >= 0.0
    assert relevance["coverage_phrase"] > 0.0
    assert relevance["composite"] > 0.0
    assert any("12306" in x for x in relevance.get("phrase_hits", []))


def test_topic_relevance_flags_generic_keyword_pollution() -> None:
    from workflow import event_analysis_pipeline as p

    relevance = p._topic_relevance_metrics(
        user_query="广州长隆大熊猫家和婷仔健康状况",
        search_words=["广州长隆", "大熊猫家和", "大熊猫婷仔", "健康状况"],
        top_keywords=[
            "中国",
            "国家",
            "发展",
            "工作",
            "生活",
            "社会",
            "全球",
            "世界",
            "家和万事兴",
            "市场",
            "大熊猫",
            "长隆",
        ],
    )
    assert relevance["generic_pollution_suspected"] is True
    assert relevance["generic_top_ratio"] >= 0.5
    assert "家和万事兴" in relevance["generic_top_terms"]


def test_report_template_strips_collaboration_meta_language() -> None:
    from tools import report_html_template as r

    text = "根据用户补充研判：需要尽快发布完整通报。过程文件显示，微博超话讨论仍在升温。"
    polished = r._polish_report_prose(text)

    assert "用户补充" not in polished
    assert "过程文件" not in polished
    assert "需要尽快发布完整通报" in polished
    assert "监测数据" in polished


def test_morandi_report_template_has_pdf_and_image_export_controls() -> None:
    template = (
        Path(__file__).resolve().parents[2]
        / "prompt"
        / "report_html_morandi_template.html"
    ).read_text(encoding="utf-8")

    assert "html2canvas.min.js" in template
    assert "jspdf.umd.min.js" in template
    assert "exportReportPDF(event)" in template
    assert "exportReportImage(event)" in template
    assert "report-export-toolbar" in template
    assert "@media print" in template
    assert "setChartToolboxVisible(false)" in template


def test_runtime_harness_scores_generic_keyword_pollution(tmp_path: Path) -> None:
    from workflow.runtime_harness import RuntimeHarness

    harness = RuntimeHarness(task_id="case", process_dir=tmp_path, user_query="广州长隆大熊猫家和婷仔健康状况")
    harness.record(
        "topic_relevance_quality",
        {
            "coverage": 0.3,
            "composite": 0.3,
            "min_coverage": 0.08,
            "overlap_count": 2,
            "generic_top_ratio": 0.55,
            "generic_pollution_suspected": True,
        },
    )
    check = harness._score_topic_relevance()
    assert check["status"] == "warning"
    assert check["reason"] == "topic_keywords_generic_pollution"


def test_core_entity_recall_guard_fails_when_person_missing(tmp_path: Path) -> None:
    from workflow import event_analysis_pipeline as p
    from workflow.runtime_harness import RuntimeHarness

    csv_path = tmp_path / "sample.csv"
    csv_path.write_text(
        "标题,内容,平台\n"
        "北京交通大学雄安校区工程招标,北京交通大学发布工程监理服务信息,新闻网站\n"
        "北京交通大学物流专家观点,北京交通大学专家谈航空货运发展,新闻网站\n",
        encoding="utf-8",
    )

    metrics = p._core_entity_recall_metrics(
        csv_path=str(csv_path),
        user_query="帮我分析北京交通大学校长余祖俊舆情及研判",
        search_words=["北京交通大学", "余祖俊", "北交大校长", "北京交大"],
    )

    assert metrics["required"] is True
    assert metrics["terms"] == ["余祖俊"]
    assert metrics["hit_rows"] == 0
    assert metrics["status"] == "failed"

    harness = RuntimeHarness(task_id="case", process_dir=tmp_path, user_query="帮我分析北京交通大学校长余祖俊舆情及研判")
    harness.record("core_entity_recall_quality", metrics)
    check = harness._score_core_entity_recall()
    assert check["status"] == "fail"
    assert check["reason"] == "core_entity_missing_or_sparse"


def test_evidence_guard_lock_builds_insufficient_report() -> None:
    from tools.report_html import _build_evidence_insufficient_html, _extract_evidence_guard_lock

    guard = {
        "locked_report": True,
        "reason": "core_entity_missing_or_sparse",
        "report_lock_message": "核心实体在采集语料中缺失或命中过低，禁止生成常规研判报告。",
        "search_words": ["北京交通大学", "余祖俊", "北交大校长"],
        "core_entity_recall": {
            "terms": ["余祖俊"],
            "missing_terms": ["余祖俊"],
            "term_counts": {"余祖俊": 0},
            "total_rows": 1855,
            "hit_rows": 0,
            "hit_rate": 0.0,
        },
    }

    assert _extract_evidence_guard_lock([{"filename": "evidence_guard.json", "content": guard}]) == guard
    html = _build_evidence_insufficient_html(event_introduction="北京交通大学校长余祖俊相关舆情", guard=guard)
    assert "舆情分析报告（证据不足锁定）" in html
    assert "余祖俊" in html
    assert "命中率约 <strong>0.0000%</strong>" in html
    assert "停止套用阶段判断、情绪研判和处置建议模板" in html
    assert "规则执行争议" not in html


def test_count_channels_from_csv_platform_column(tmp_path: Path) -> None:
    from workflow import event_analysis_pipeline as p

    csv_path = tmp_path / "sample.csv"
    csv_path.write_text(
        "平台,内容\n微博,a\n微博,b\n小红书,c\n",
        encoding="utf-8",
    )
    counts = p._count_channels_from_csv(str(csv_path))
    assert counts.get("微博") == 2
    assert counts.get("小红书") == 1


def test_cap_search_matrix_total_preserves_keywords_under_cap() -> None:
    from workflow import event_analysis_pipeline as p

    capped, original_total = p._cap_search_matrix_total({"视频": 8926}, 1500)

    assert original_total == 8926
    assert capped == {"视频": 1500}


def test_cap_search_matrix_total_can_be_disabled() -> None:
    from workflow import event_analysis_pipeline as p

    capped, original_total = p._cap_search_matrix_total({"微博": 100, "视频": 8926}, 0)

    assert original_total == 9026
    assert capped == {"微博": 100, "视频": 8926}


def test_timeout_tool_invocation_preserves_task_context() -> None:
    from workflow import event_analysis_pipeline as p
    from utils.task_context import get_task_id, set_task_id

    class DummyTool:
        def invoke(self, payload):
            return json.dumps({"task_id": get_task_id(), "payload": payload}, ensure_ascii=False)

    set_task_id("ctx-test-001")
    try:
        result = p._invoke_tool_to_json_with_timeout(
            DummyTool(),
            {"hello": "world"},
            timeout_sec=30,
            tool_name="dummy",
        )
    finally:
        set_task_id(None)

    assert result["task_id"] == "ctx-test-001"
    assert result["payload"] == {"hello": "world"}


def test_timeline_event_relevance_filters_unrelated_rows() -> None:
    # Keep this test pure (no model calls): validate the relevance pre-filter
    import importlib

    tl = importlib.import_module("tools.analysis_timeline")

    rows = [
        {"内容": "粤超足球比赛今晚开赛，门票热卖", "发布时间": "2026-04-23 10:00:00"},
        {"内容": "12306回应：家长孩子相隔14车厢将优化安排", "发布时间": "2026-04-23 11:00:00"},
        {"内容": "铁路12306客服：会协助调换座位", "发布时间": "2026-04-23 12:00:00"},
    ]
    filtered = tl._filter_by_event_relevance(rows, "内容", "12306 家长孩子 相隔14车厢", min_hits=1)
    assert len(filtered) == 2
    assert all("12306" in r["内容"] for r in filtered)


def test_golden_case_12306_report_harness_passed() -> None:
    case_dir = (
        Path(__file__).resolve().parents[2]
        / "eval_results"
        / "golden_cases"
        / "event_analysis_12306_14cars_20260426"
    )
    scorecard_path = case_dir / "runtime_harness_scorecard.json"
    report_meta_path = case_dir / "report_meta.json"
    report_html_path = case_dir / "report.html"

    assert scorecard_path.exists()
    assert report_meta_path.exists()
    assert report_html_path.exists()

    scorecard = json.loads(scorecard_path.read_text(encoding="utf-8"))
    assert scorecard.get("status") == "passed"
    checks = scorecard.get("checks") if isinstance(scorecard.get("checks"), list) else []
    assert any(c.get("name") == "topic_relevance_quality" and c.get("status") == "pass" for c in checks)
    assert any(c.get("name") == "reference_recall_quality" and c.get("status") == "pass" for c in checks)

    meta = json.loads(report_meta_path.read_text(encoding="utf-8"))
    assert meta.get("has_summary") is True
    assert meta.get("has_timeline") is True
    assert meta.get("has_recommendations") is True
    frameworks = meta.get("theory_frameworks") if isinstance(meta.get("theory_frameworks"), list) else []
    assert "议程设置" in frameworks


def test_golden_case_regular_train_smoking_report_charts_and_footer() -> None:
    case_dir = (
        Path(__file__).resolve().parents[2]
        / "eval_results"
        / "golden_cases"
        / "event_analysis_regular_train_smoking_ban_20260527"
    )
    report_html_path = case_dir / "report.html"
    report_meta_path = case_dir / "report_meta.json"
    scorecard_path = case_dir / "runtime_harness_scorecard.json"
    weibo_ref_path = case_dir / "weibo_aisearch_reference.json"

    assert report_html_path.exists()
    assert report_meta_path.exists()
    assert scorecard_path.exists()
    assert weibo_ref_path.exists()

    html = report_html_path.read_text(encoding="utf-8")
    for chart_id in [
        "sentimentChart",
        "channelChart",
        "volumeChart",
        "regionChart",
        "authorChart",
        "radarChart",
        "lifecycleChart",
        "keywordCloud",
    ]:
        assert f'id="{chart_id}"' in html

    assert "const REPORT_DATA" in html
    assert "function initAll()" in html
    assert "document.addEventListener('DOMContentLoaded', initAll)" in html
    assert "timelineMarkPoints" in html
    assert "toolbox: baseToolbox()" in html
    assert "series: [{ type: 'radar', data: [{ name: '五维评估'" not in html
    assert "SONA舆情｜基于知识图谱与大模型的舆情洞见" in html
    assert "北京交通大学智能传播与数字治理创新研究中心" in html

    meta = json.loads(report_meta_path.read_text(encoding="utf-8"))
    assert meta.get("has_summary") is True
    assert meta.get("has_timeline") is True
    assert meta.get("has_recommendations") is True
    assert meta.get("has_theory_analysis") is True
    assert meta.get("has_analogous_cases") is True

    weibo_ref = json.loads(weibo_ref_path.read_text(encoding="utf-8"))
    assert int(weibo_ref.get("count") or 0) == 0
    assert weibo_ref.get("error")

    scorecard = json.loads(scorecard_path.read_text(encoding="utf-8"))
    checks = scorecard.get("checks") if isinstance(scorecard.get("checks"), list) else []
    assert any(
        c.get("name") == "weibo_aisearch_health" and c.get("status") == "warning"
        for c in checks
    )


def test_golden_case_goose_leg_aunt_report_absorbs_reference_without_process_leakage() -> None:
    case_dir = (
        Path(__file__).resolve().parents[2]
        / "eval_results"
        / "golden_cases"
        / "event_analysis_goose_leg_aunt_duck_leg_20260613"
    )
    report_html_path = case_dir / "report.html"
    scorecard_path = case_dir / "runtime_harness_scorecard.json"
    comparison_path = case_dir / "comparison_notes.json"

    assert report_html_path.exists()
    assert scorecard_path.exists()
    assert comparison_path.exists()

    html = report_html_path.read_text(encoding="utf-8")
    assert "目前阶段</div><div class=\"kpi-value\">衰退期</div>" in html
    assert "对鹅腿阿姨及家属" in html
    assert "对市场监管部门" in html
    assert "对北大等高校主体" in html
    assert "事实链与责任链观察" in html

    for forbidden in [
        "智搜摘要显示",
        "智搜摘要还显示",
        "智搜聚合信息",
        "智搜聚合出的",
        "用户提供",
        "过程文件",
        "数据来源",
        "根据用户补充",
    ]:
        assert forbidden not in html

    timeline_match = re.search(r'"timeline":(\[.*?\])};', html)
    assert timeline_match is not None
    timeline = json.loads(timeline_match.group(1))
    assert [item.get("time") for item in timeline] == [
        "2026-06-05",
        "2026-06-09",
        "2026-06-10",
        "2026-06-11",
        "2026-06-12",
    ]
    assert any("国贸新增送货点" in item.get("event", "") for item in timeline)
    assert any("团购群公告承认" in item.get("event", "") for item in timeline)
    assert any("微信账号受限" in item.get("event", "") for item in timeline)

    scorecard = json.loads(scorecard_path.read_text(encoding="utf-8"))
    assert scorecard.get("status") == "passed"


def test_golden_case_disney_channel_mapping_and_volume_series() -> None:
    from tools import report_html_template as r

    case_dir = (
        Path(__file__).resolve().parents[2]
        / "eval_results"
        / "golden_cases"
        / "event_analysis_disney_smoking_20260427"
    )
    channel_obj = json.loads((case_dir / "process_channel_distribution.json").read_text(encoding="utf-8"))
    pie = r._build_channel_pie_data(channel_obj)
    assert pie
    assert pie[0]["name"] == "微博"
    assert all(x["name"] != "total_count" for x in pie)

    vol_obj = json.loads((case_dir / "process_volume_stats.json").read_text(encoding="utf-8"))
    dates, post_counts, heat_norm, _raw = r._extract_volume_series(vol_obj)
    assert len(dates) == len(post_counts) == len(heat_norm)
    assert max(post_counts) >= 1000  # 2026-04-25 单日破千
    assert 0 <= max(heat_norm) <= 100  # 热度已标准化

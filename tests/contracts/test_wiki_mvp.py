from __future__ import annotations

from pathlib import Path

import pytest

from utils.path import get_opinion_analysis_kb_root
from workflow.wiki_cli import answer_wiki_query


def test_wiki_answer_contract_minimal() -> None:
    root = Path(__file__).resolve().parents[2]
    out = answer_wiki_query("什么是舆情反转？", topk=4, style="teach", project_root=root)
    assert isinstance(out, dict)
    assert "answer" in out
    assert "sources" in out
    assert isinstance(out["answer"], str)
    assert isinstance(out["sources"], list)
    if out["sources"]:
        first = out["sources"][0]
        assert "title" in first
        assert "path" in first
        assert "snippet" in first
        assert "score" in first


def test_wiki_meme_query_avoids_concept_teach_boilerplate() -> None:
    """「什么梗」类问题不得套用概念课三句模板。"""
    root = Path(__file__).resolve().parents[2]
    wiki_root = get_opinion_analysis_kb_root(root) / "references" / "wiki"
    if not wiki_root.is_dir():
        pytest.skip("wiki corpus not present")
    out = answer_wiki_query(
        "粉底液将军是什么梗？",
        topk=6,
        style="teach",
        project_root=root,
    )
    assert "可先把它理解为一个可验证的概念问题" not in str(out.get("answer", ""))


def test_wiki_event_overview_avoids_concept_teach_boilerplate() -> None:
    """事件梗概类问题不应套用「可验证的概念问题」模板（见 wiki_event_overview_004）。"""
    root = Path(__file__).resolve().parents[2]
    wiki_root = get_opinion_analysis_kb_root(root) / "references" / "wiki"
    if not wiki_root.is_dir():
        pytest.skip("wiki corpus not present")
    out = answer_wiki_query(
        "粉底液将军是什么事件？",
        topk=6,
        style="teach",
        project_root=root,
    )
    ans = str(out.get("answer", ""))
    assert "可先把它理解为一个可验证的概念问题" not in ans
    assert "立善志" not in ans and "行善业" not in ans


def test_panda_graph_wiki_query_detection() -> None:
    from tools.neo4j_qa import is_panda_graph_wiki_query

    assert is_panda_graph_wiki_query("大熊猫主要栖息地在哪里？")
    assert is_panda_graph_wiki_query("滚滚平时吃什么？")
    assert not is_panda_graph_wiki_query("什么是舆情反转？")


def test_panda_local_wiki_rumor_answer_is_focused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neo4j 降级时，熊猫事实题应给出总结答案，并过滤弱相关领域种子页。"""
    monkeypatch.setenv("SONA_WIKI_NEO4J_PRIORITY", "0")
    monkeypatch.setenv("SONA_WIKI_USE_LLM", "0")
    root = Path(__file__).resolve().parents[2]
    out = answer_wiki_query(
        "大熊猫电击取精是虐待吗",
        topk=6,
        style="teach",
        project_root=root,
    )
    ans = str(out.get("answer", ""))
    assert "结论：" in ans
    assert "全身麻醉" in ans
    assert "专业兽医" in ans
    assert "偷换概念" in ans
    assert "基于当前检索证据，建议按" not in ans

    sources = out.get("sources") or []
    assert sources
    assert sources[0]["path"].endswith("大熊猫谣言与辟谣：全面知识库.md")
    assert all("生存环境" not in s.get("path", "") for s in sources)
    assert all("行为特点" not in s.get("path", "") for s in sources)

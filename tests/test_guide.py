"""render_guide must fill {prefix} without choking on literal braces in the text.

Regression: 0.3.0 added a `{"project": "[[X]]"}` example and rendered via
str.format(), which parsed the literal braces as a format field -> KeyError.
"""

from __future__ import annotations

from mcp_server_logseq.guide import render_guide


def test_render_guide_does_not_raise_and_fills_prefix() -> None:
    out = render_guide("byAgent")
    assert "byAgent/" in out
    assert "{prefix}" not in out  # every placeholder substituted


def test_render_guide_preserves_literal_braces() -> None:
    # a literal {"project": ...} example must survive verbatim (the 0.3.0 regression)
    out = render_guide("byAgent")
    assert '{"project"' in out


def test_render_guide_custom_prefix() -> None:
    out = render_guide("agentX")
    assert "agentX/" in out


def test_render_guide_empty_prefix_defaults() -> None:
    out = render_guide("")
    assert "byAgent/" in out


# --- topics (0.23: the guide is split so one call costs what the caller needs) ---

import asyncio

import pytest

from mcp_server_logseq import server
from mcp_server_logseq.config import load_config
from mcp_server_logseq.guide import ALL_TOPICS, GUIDE


def test_the_core_names_every_topic_and_leaves_them_out() -> None:
    core = render_guide("byAgent")
    for t in ALL_TOPICS:
        assert f"`{t}`" in core
    assert "## Datalog facts" not in core and "## Worklog" not in core


def test_each_topic_is_one_part_of_the_whole_guide() -> None:
    for t in ("memory", "queries", "tasks", "worklog"):
        part = render_guide("byAgent", t)
        assert part and part in GUIDE.replace("{prefix}", "byAgent")


def test_an_unknown_topic_names_the_real_ones() -> None:
    with pytest.raises(ValueError, match="memory, queries, tasks, worklog, setup"):
        render_guide("byAgent", "memory-palace")


def test_no_topic_mentions_a_removed_tool() -> None:
    gone = ("list_custom_queries", "list_work_projects", "get_worklog_setup_template", "edit_block(")
    for text in [render_guide("byAgent")] + [render_guide("byAgent", t) for t in ("queries", "tasks", "worklog")]:
        for name in gone:
            assert name not in text


def test_the_setup_topic_is_the_worklog_template(tmp_path) -> None:
    cfg_file = tmp_path / "c.toml"
    cfg_file.write_text("[worklog]\nenabled = true\n")
    server.app_config = load_config(cfg_file)
    res = asyncio.run(server.get_logseq_guide("setup"))
    assert res["topic"] == "setup"
    assert "## Logseq worklog" in res["template"] and "list_agents" in res["how_to"]

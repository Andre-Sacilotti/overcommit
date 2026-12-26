import json

from scheduler import (
    inject_tool_prompt,
    normalize_miro_payload,
    parse_miro_tool_content,
    miro_sse_stream,
)

PROMPT = "TOOL CALL FORMAT: use <tool_call> and never <use_mcp_tool>."
TOOLS = [{"type": "function", "function": {"name": "search_web"}}]


def test_no_tools_is_unchanged():
    body = {"model": "researcher", "messages": [{"role": "user", "content": "oi"}]}
    assert inject_tool_prompt(body, PROMPT) is body


def test_prompt_is_not_added_without_prompt():
    body = {"model": "researcher", "messages": [], "tools": TOOLS}
    assert inject_tool_prompt(body, "") is body


def test_existing_system_is_appended_without_mutating_input():
    body = {
        "model": "researcher",
        "messages": [{"role": "system", "content": "Voce e Miro."}],
        "tools": TOOLS,
    }
    out = inject_tool_prompt(body, PROMPT)
    assert out is not body
    assert out["messages"][0]["content"].startswith("Voce e Miro.")
    assert out["messages"][0]["content"].endswith(PROMPT)
    assert body["messages"][0]["content"] == "Voce e Miro."


def test_missing_system_is_inserted_first():
    body = {
        "model": "researcher",
        "messages": [{"role": "user", "content": "oi"}],
        "tools": TOOLS,
    }
    out = inject_tool_prompt(body, PROMPT)
    assert out["messages"][0] == {"role": "system", "content": PROMPT}
    assert out["messages"][1]["role"] == "user"


def test_list_content_gets_a_text_part():
    body = {
        "model": "researcher",
        "messages": [
            {"role": "system", "content": [{"type": "text", "text": "Voce e Miro."}]}
        ],
        "tools": TOOLS,
    }
    out = inject_tool_prompt(body, PROMPT)
    assert out["messages"][0]["content"][-1] == {"type": "text", "text": PROMPT}


def test_prompt_is_not_duplicated():
    body = {
        "model": "researcher",
        "messages": [{"role": "system", "content": f"Voce e Miro.\n\n{PROMPT}"}],
        "tools": TOOLS,
    }
    out = inject_tool_prompt(body, PROMPT)
    assert out["messages"][0]["content"].count(PROMPT) == 1


MIRO_TOOLS = [{
    "type": "function",
    "function": {
        "name": "search_web",
        "parameters": {
            "type": "object",
            "properties": {
                "objective": {"type": "string"},
                "search_queries": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
}]
WEBUI_SEARCH = [{
    "type": "function",
    "function": {
        "name": "search_web",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "count": {"type": "integer"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}]

def test_parse_miro_use_mcp_tool():
    content = """<use_mcp_tool>
<server_name>search_and_scrape_webpage</server_name>
<tool_name>google_search</tool_name>
<arguments>
{"q": "sandbox agents", "num": 5}
</arguments>
</use_mcp_tool>"""
    cleaned, calls = parse_miro_tool_content(content, MIRO_TOOLS)
    assert cleaned == ""
    assert calls[0]["function"]["name"] == "search_web"
    assert '"objective": "sandbox agents"' in calls[0]["function"]["arguments"]


def test_parse_malformed_tools_json():
    content = '<tools>\n{"type": "function", "function": {"name": "search_web", "arguments": {"objective": "x", "search_queries": ["y"]}}}\n</tool_call>'
    cleaned, calls = parse_miro_tool_content(content, MIRO_TOOLS)
    assert cleaned == ""
    assert calls[0]["function"]["name"] == "search_web"


def test_normalize_payload_sets_finish_reason():
    payload = {"model": "served", "choices": [{"finish_reason": "stop", "message": {
        "role": "assistant",
        "content": '<use_mcp_tool><server_name>s</server_name><tool_name>search_web</tool_name><arguments>{"objective":"x","search_queries":["y"]}</arguments></use_mcp_tool>',
    }}]}
    out = normalize_miro_payload(payload, MIRO_TOOLS, "researcher")
    assert out["model"] == "researcher"
    assert out["choices"][0]["finish_reason"] == "tool_calls"
    assert out["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "search_web"


def test_miro_sse_contains_tool_calls():
    payload = normalize_miro_payload({"choices": [{"message": {"role": "assistant", "content": '<use_mcp_tool><server_name>s</server_name><tool_name>search_web</tool_name><arguments>{"objective":"x","search_queries":["y"]}</arguments></use_mcp_tool>'}}]}, MIRO_TOOLS, "researcher")
    response = miro_sse_stream(payload, "researcher")
    assert response.media_type == "text/event-stream"


def test_parse_malformed_tools_parameters_shape():
    content = '<tools>\n{"type": "function", "function": {"name": "search_web", "description": "x", "parameters": {"type": "object", "properties": {"objective": "sandbox", "search_queries": ["q"]}}}}}\n</tools>'
    cleaned, calls = parse_miro_tool_content(content, MIRO_TOOLS)
    assert cleaned == ""
    assert calls[0]["function"]["name"] == "search_web"
    assert json.loads(calls[0]["function"]["arguments"])["objective"] == "sandbox"


def test_parse_mismatched_closing_tag_and_query_key():
    content = """<use_mcp_tool>
<server_name>search_web</server_name>
<tool_name>search_web</tool_name>
<arguments>
{"query": "oh-my-pi sandbox"}
</tool_call>"""
    cleaned, calls = parse_miro_tool_content(content, MIRO_TOOLS)
    assert cleaned == ""
    assert calls[0]["function"]["name"] == "search_web"
    args = json.loads(calls[0]["function"]["arguments"])
    assert args["objective"] == "oh-my-pi sandbox"
    assert args["search_queries"] == ["oh-my-pi sandbox"]


def test_parse_truncated_use_mcp_tool():
    content = '<use_mcp_tool><server_name>search_web</server_name><tool_name>search_web</tool_name><arguments>{"query": "x"}'
    cleaned, calls = parse_miro_tool_content(content, MIRO_TOOLS)
    assert calls and calls[0]["function"]["name"] == "search_web"
    assert "x" in calls[0]["function"]["arguments"]


def test_schema_query_tool_gets_query_from_objective():
    content = '<tool_call>{"name": "search_web", "arguments": {"objective": "sandbox tools", "search_queries": ["sandbox tools"]}}</tool_call>'
    cleaned, calls = parse_miro_tool_content(content, WEBUI_SEARCH)
    args = json.loads(calls[0]["function"]["arguments"])
    assert args == {"query": "sandbox tools"}


def test_schema_objective_tool_gets_objective_from_query():
    content = '<tool_call>{"name": "search_web", "arguments": {"query": "sandbox tools"}}</tool_call>'
    cleaned, calls = parse_miro_tool_content(content, MIRO_TOOLS)
    args = json.loads(calls[0]["function"]["arguments"])
    assert args["objective"] == "sandbox tools"
    assert args["search_queries"] == ["sandbox tools"]


# ---------- nome da tool escrito de forma diferente (opencode, 22/11) ----------

OPENCODE_TOOLS = [
    {"type": "function", "function": {"name": n, "parameters": {
        "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}}
    for n in ("academicsearch", "websearch", "webfetch", "searxng_search")
]
PASTED = ('<use_mcp_tool>\n<server_name>academicsearch</server_name>\n<tool_name>academic_search</tool_name>\n'
          '<arguments>\n{"query": "games reinforcement learning large language models LLM coding agent behavior"}\n'
          '</tool_call>')


def _call(content, tools=OPENCODE_TOOLS):
    cleaned, calls = parse_miro_tool_content(content, tools)
    return cleaned, [(c["function"]["name"], json.loads(c["function"]["arguments"])) for c in calls]


def test_pasted_case_resolves_through_server_name_and_underscores():
    # texto real do Miro: `server_name` ja e a tool; `tool_name` esta inventado e fecha com </tool_call>
    cleaned, calls = _call(PASTED)
    assert calls == [("academicsearch", {"query": "games reinforcement learning large language models LLM coding agent behavior"})]
    assert cleaned == ""


def test_tool_name_with_underscores_or_case_matches_squashed_name():
    for written in ("academic_search", "Academic-Search", "ACADEMICSEARCH", "web_search"):
        text = f'<use_mcp_tool><server_name>x</server_name><tool_name>{written}</tool_name><arguments>{{"query":"q"}}</arguments></use_mcp_tool>'
        _, calls = _call(text)
        assert calls and calls[0][0] == written.replace("_", "").replace("-", "").lower(), written


def test_server_plus_tool_combines_into_the_flat_name():
    text = '<use_mcp_tool><server_name>searxng</server_name><tool_name>search</tool_name><arguments>{"query":"q"}</arguments></use_mcp_tool>'
    assert _call(text)[1] == [("searxng_search", {"query": "q"})]


def test_invented_names_still_do_not_resolve():
    # `models` / server `opencode` nao existe: segue sem call, para o retry do scheduler assumir
    text = ('<use_mcp_tool>\n<server_name>opencode</server_name>\n<tool_name>models</tool_name>\n<arguments>\n'
            '{"query": "reinforcement learning"}\n</tool_call>')
    cleaned, calls = _call(text)
    assert calls == [] and cleaned == text


def test_exact_tool_name_still_wins_over_squashed_match():
    tools = [{"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}}
             for n in ("web_search", "websearch")]
    text = '<tool_call>{"name": "web_search", "arguments": {"query": "q"}}</tool_call>'
    assert _call(text, tools)[1][0][0] == "web_search"

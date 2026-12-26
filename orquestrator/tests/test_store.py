"""Testes do store de telemetria (SQLite, sem GPU)."""
import time

import psutil

from orq.store import DEFAULT_CHAT_TITLE, Store, chat_title
from orq.telemetry import RequestTrace, pct, tail_lines


def test_request_roundtrip_and_summary(tmp_path):
    s = Store(tmp_path / "orq.db")
    try:
        tr = RequestTrace(model="coder", aux=False, stream=True,
                          t_enqueue=100.0, t_grant=101.0, t_first_token=101.5, t_end=105.0)
        tr.usage = {"prompt_tokens": 100, "completion_tokens": 50,
                    "cache_read_input_tokens": 20}
        tr.timings = {"prompt_per_second": 1000.0, "predicted_per_second": 50.0}
        s.record_request(tr)

        row = s.recent_requests(1)[0]
        assert row["model"] == "coder"
        assert row["stream"] == 1 and row["aux"] == 0
        assert abs(row["queue_s"] - 1.0) < 1e-6
        assert abs(row["ttft_s"] - 0.5) < 1e-6
        assert abs(row["total_s"] - 5.0) < 1e-6
        assert row["prompt_tokens"] == 100 and row["completion_tokens"] == 50
        assert row["cache_read_tokens"] == 20
        assert row["decode_tps"] == 50.0 and row["prefill_tps"] == 1000.0

        summary = s.summary(3600)
        m = summary["models"]["coder"]
        assert m["requests"] == 1 and m["errors"] == 0
        assert m["ttft_p50"] == 0.5 and m["decode_p50"] == 50.0
        assert summary["totals"]["requests"] == 1
        assert summary["totals"]["prompt_tokens"] == 100
    finally:
        s.close()


def test_summary_residence_and_swap(tmp_path):
    s = Store(tmp_path / "orq.db")
    try:
        now = time.time()
        s.record_timeline("orchestrator", "starting", ts=now - 30)
        s.record_timeline("orchestrator", "ready", ts=now - 20)
        s.record_swap(None, "orchestrator", stop_s=2.0, start_s=3.0, ts=now - 25)
        tr = RequestTrace(model="orchestrator", t_enqueue=10.0, t_grant=10.1,
                          t_first_token=10.2, t_end=11.0)
        s.record_request(tr)
        summary = s.summary(3600)
        res = summary["residence"]["orchestrator"]
        assert res["ready_s"] > 5 and res["loading_s"] > 5
        assert summary["swaps"]["count"] == 1
        assert summary["swaps"]["seconds"] >= 5
    finally:
        s.close()


def test_consultants_seed_and_toggle(tmp_path):
    s = Store(tmp_path / "orq.db")
    try:
        s.seed_consultants({"opus": {"enabled": False}, "deepseek": {"enabled": True}},
                           {"deepseek": {"enabled": True}})
        states = {(c["kind"], c["consultant"]): c["enabled"] for c in s.consultants()}
        assert states == {("planner", "opus"): 0, ("planner", "deepseek"): 1,
                          ("reviewer", "deepseek"): 1}
        assert s.is_consultant_enabled("planner", "opus") is False
        s.set_consultant("planner", "opus", True)
        assert s.is_consultant_enabled("planner", "opus") is True
        # re-seed nao sobrescreve o que o usuario mudou
        s.seed_consultants({"opus": {"enabled": False}}, {})
        assert s.is_consultant_enabled("planner", "opus") is True
    finally:
        s.close()


def test_consults_ledger(tmp_path):
    s = Store(tmp_path / "orq.db")
    try:
        now = time.time()
        s.create_consult({"id": "orq-1", "kind": "reviewer", "consultant": "deepseek",
                          "harness": "opencode", "model": "deepseek#max",
                          "status": "running", "started_ts": now})
        assert s.get_consult("orq-1")["status"] == "running"
        s.update_consult("orq-1", status="done", ended_ts=now + 5, duration_s=5.0,
                         completion_tokens=42)
        rec = s.get_consult("orq-1")
        assert rec["status"] == "done" and rec["completion_tokens"] == 42
        assert s.list_consults(kind="reviewer")[0]["id"] == "orq-1"
        s.create_consult({"id": "orq-2", "kind": "planner", "consultant": "local",
                          "status": "running", "started_ts": now})
        s.mark_stale_consults()
        assert s.get_consult("orq-2")["status"] == "interrupted"
        assert s.get_consult("orq-1")["status"] == "done"
    finally:
        s.close()


def test_samples_latest(tmp_path):
    s = Store(tmp_path / "orq.db")
    try:
        now = time.time()
        s.record_samples(now, [{"gpu_index": 0, "gpu_name": "RTX", "vram_used_mib": 100,
                                "vram_total_mib": 12000, "util_pct": 50,
                                "temp_c": 60, "power_w": 120}], psutil.virtual_memory())
        sample = s.latest_samples()[0]
        assert sample["gpu_index"] == 0 and sample["vram_used_mib"] == 100
        assert sample["ram_total_mib"] > 0
        s.record_samples(now + 1, [], psutil.virtual_memory())
        assert s.latest_samples()[0]["gpu_index"] == -1
    finally:
        s.close()


def test_tail_lines(tmp_path):
    p = tmp_path / "events.jsonl"
    p.write_text("".join(f'{{"n":{i}}}\n' for i in range(5)))
    assert tail_lines(p, 2) == ['{"n":3}', '{"n":4}']
    assert tail_lines(tmp_path / "nao-existe", 2) == []


def test_pct():
    assert pct([], 50) is None
    assert pct([1, 2, 3, 4], 50) == 2.0
    assert pct([1, 2, 3, 4], 95) == 4.0


def test_cache_summary_and_samples(tmp_path):
    s = Store(tmp_path / "orq.db")
    try:
        for cached in (0, 56):
            tr = RequestTrace(model="planner", t_enqueue=100.0, t_grant=101.0,
                              t_first_token=101.2, t_end=102.0)
            tr.usage = {"prompt_tokens": 60, "completion_tokens": 32,
                        "prompt_tokens_details": {"cached_tokens": cached}}
            tr.timings = {"prompt_n": 60 - cached, "cache_n": cached,
                          "predicted_per_second": 19.5}
            s.record_request(tr)
        m = s.summary(3600)["models"]["planner"]
        assert m["cache_read_tokens"] == 56
        assert m["cache_prompt_tokens"] == 120
        assert m["cache_new_tokens"] == 64
        assert m["cache_hit_requests"] == 1
        assert m["cache_hit_rate"] == 46.7
        t = s.summary(3600)["totals"]
        assert t["cache_read_tokens"] == 56 and t["cache_new_tokens"] == 64
        assert t["cache_hit_rate"] == 46.7

        now = time.time()
        s.record_cache_sample(now, "planner", {
            "id": 0, "n_ctx": 131072, "n_prompt_tokens": 1047,
            "n_prompt_tokens_processed": 4, "n_prompt_tokens_cache": 1043,
            "n_decoded": 213, "is_processing": False,
            "next_token": [{"n_remain": -1}],
        })
        latest = s.latest_cache_samples()
        assert latest[0]["n_ctx"] == 131072
        assert latest[0]["n_prompt_tokens"] == 1047
        assert latest[0]["n_remain"] == -1
        assert s.cache_samples_since(now - 10)
        s.record_cache_sample(now + 1, "planner", {"id": 1, "n_ctx": 131072,
                                                   "n_prompt_tokens": 10})
        assert len(s.latest_cache_samples()) == 1
        s.purge(samples_before=now + 100, history_before=now + 100)
        assert s.cache_samples_since(now - 10) == []
    finally:
        s.close()


def test_chat_crud_messages_and_cascade(tmp_path):
    s = Store(tmp_path / "orq.db")
    try:
        chat = s.create_chat(model="orchestrator")
        cid = chat["id"]
        assert chat["title"] == DEFAULT_CHAT_TITLE and chat["message_count"] == 0
        assert chat["model"] == "orchestrator"
        assert chat["created_ts"] == chat["updated_ts"]

        long_text = "  " + "palavra " * 20
        user = s.add_chat_message(cid, "user", long_text, model="orchestrator")
        assert user["role"] == "user" and user["tool_calls"] == []
        assert user["tokens"] is None and user["reasoning"] is None
        auto = s.get_chat(cid)
        assert auto["title"].startswith("palavra palavra")
        assert len(auto["title"]) <= 60 and auto["title"].endswith("…")
        assert auto["updated_ts"] >= chat["updated_ts"]
        assert auto["message_count"] == 1

        assistant = s.add_chat_message(
            cid, "assistant", "resposta", model="orchestrator", reasoning="pensei",
            tool_calls=["task", "read_file"],
            tokens={"prompt_tokens": 10, "completion_tokens": 7})
        assert assistant["tool_calls"] == ["task", "read_file"]
        assert assistant["tokens"]["completion_tokens"] == 7
        msgs = s.list_chat_messages(cid)
        assert [m["role"] for m in msgs] == ["user", "assistant"]
        assert s.count_chat_messages(cid) == 2
        assert s.count_chat_messages(cid, "assistant") == 1

        # segunda mensagem do usuario nao reescreve o titulo
        title = s.get_chat(cid)["title"]
        s.add_chat_message(cid, "user", "outra pergunta")
        assert s.get_chat(cid)["title"] == title

        updated = s.update_chat(cid, title="Meu chat", model="coder")
        assert updated["title"] == "Meu chat" and updated["model"] == "coder"
        assert s.update_chat("nao-existe", title="x") is None

        assert s.delete_chat(cid) is True
        assert s.get_chat(cid) is None
        assert s.list_chat_messages(cid) == []
        assert s.count_chat_messages(cid) == 0
        row = s.conn.execute("SELECT COUNT(*) FROM chat_messages WHERE chat_id=?",
                             (cid,)).fetchone()
        assert row[0] == 0, "mensagens nao foram apagadas em cascata"
        assert s.delete_chat(cid) is False
    finally:
        s.close()


def test_chat_ordering_touch_and_nonexistent(tmp_path):
    s = Store(tmp_path / "orq.db")
    try:
        a = s.create_chat(ts=100.0)
        b = s.create_chat(ts=101.0)
        assert [c["id"] for c in s.list_chats()] == [b["id"], a["id"]]
        s.add_chat_message(a["id"], "user", "primeira", ts=102.0)
        assert s.list_chats()[0]["id"] == a["id"]
        assert s.touch_chat(b["id"], ts=103.0) is True
        assert s.list_chats()[0]["id"] == b["id"]
        assert s.touch_chat("nao-existe", ts=104.0) is False

        assert s.add_chat_message("nao-existe", "user", "oi") is None
        try:
            s.add_chat_message(a["id"], "tool", "x")
        except ValueError:
            pass
        else:
            raise AssertionError("role invalido deveria falhar")

        # titulo customizado nunca e sobrescrito pela primeira mensagem
        custom = s.create_chat(title="Custom")
        s.add_chat_message(custom["id"], "user", "mensagem inicial")
        assert s.get_chat(custom["id"])["title"] == "Custom"

        assert chat_title("  a\n b   c  ") == "a b c"
        assert chat_title("x" * 80) == "x" * 59 + "…"
        assert len(chat_title("x" * 80)) == 60
    finally:
        s.close()

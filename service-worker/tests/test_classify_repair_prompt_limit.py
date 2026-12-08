"""Stored Unknown summaries are capped at 500 characters. The repair prompt is not.

The repair call restates the invalid model output so the next attempt can fix it.
Slicing that prompt with the storage cap would drop everything after the 500th
character before the model sees it.
"""

from unittest.mock import patch

import worker_app.langgraph_flow as lg

_PREFIX = "n" * 500
_TAIL = "DOC_MARKER_repair_prompt_tail"
_RAW = _PREFIX + _TAIL
_KEPT = "DOC_MARKER_repair_prompt_kept"


def test_classify_repair_prompt_includes_invalid_output_past_500_chars():
    assert len(_PREFIX) == 500
    assert _TAIL not in _PREFIX
    assert _RAW[:500] == _PREFIX
    assert len(_RAW) > 500

    prompts: list[str] = []
    kwargs_seen: list[dict] = []

    def fake_generate(prompt: str, **kwargs: object) -> str:
        prompts.append(prompt)
        kwargs_seen.append(kwargs)
        if len(prompts) == 1:
            return _RAW
        return (
            '{"classification": "Legal", "summary": "' + _KEPT + '"}'
        )

    state = {
        "document_text": "DOC_MARKER_repair_prompt_doc",
        "attempts": 0,
        "job_id": "job-repair-prompt-limit",
        "s3_key": "reports/repair-prompt-limit.txt",
    }
    with patch.object(lg, "_ollama_generate", side_effect=fake_generate):
        out = lg.classify_node(state)

    assert len(prompts) == 2
    first, repair = prompts
    assert _TAIL not in first
    assert _RAW not in first

    assert kwargs_seen[1]["stage"] == "worker.classify_json_repair"
    assert kwargs_seen[1]["attempts"] == 0
    assert kwargs_seen[1]["job_id"] == "job-repair-prompt-limit"
    assert _RAW in repair
    assert _TAIL in repair
    assert repair.index(_TAIL) > repair.index("Previous output:")

    assert out["classification"] == "Legal"
    assert out["summary"] == _KEPT
    assert _TAIL not in out["summary"]
    assert out["summary"] != _RAW[:500]
    assert out["attempts"] == 1
    assert out["job_id"] == "job-repair-prompt-limit"
    assert out["s3_key"] == "reports/repair-prompt-limit.txt"
    assert out["document_text"] == "DOC_MARKER_repair_prompt_doc"

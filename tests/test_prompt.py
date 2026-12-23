"""A prompt given as content blocks: the list reaches the agent as the caller gave it."""

from copy import deepcopy


def test_a_list_of_blocks_reaches_the_agent_unchanged(fake):
    blocks = [
        {"type": "text", "text": "first"},
        {"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"},
        {"type": "resource_link", "uri": "file:///work/notes.txt", "name": "notes.txt",
         "unknownField": {"nested": [1, "two", None]}},
        {"type": "unknown_kind", "payload": "value"},
        {"type": "text", "text": "last"},
    ]
    expected = deepcopy(blocks)
    agent = fake("claude", {"session/prompt": {"result": {"stopReason": "end_turn"}}})
    session = agent.new_session("/work", model="small", effort="low")

    session.prompt(blocks)

    assert [r["params"]["prompt"] for r in agent.requests() if r["method"] == "session/prompt"] == [expected]

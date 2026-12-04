"""Shared guidance reaches ordinary question/approval continuations, not only work_propose wakes."""
import pytest

from test_explicit_progress_only import plugin, fresh_intent, paired, pushed, homes


@pytest.mark.parametrize('surface', ['turn_context', 'tool_description', 'progress_parameter'])
def test_reaction_policy_is_explicit_on_each_model_facing_surface(surface, pushed, paired):
    if surface == 'turn_context':
        result = plugin._pre_llm_call(session_id='reaction-parent', turn_id='reaction-turn')
        text = result['context']
    elif surface == 'tool_description':
        text = plugin.notify_tool.SCHEMA['description']
    else:
        text = plugin.notify_tool.SCHEMA['parameters']['properties']['progress_only']['description']
    for reaction in ('dismissals', 'approvals', 'declines', 'choices', 'written answers'):
        assert reaction in text
    assert 'question or approval/blocker reactions' in text
    assert 'same acknowledgement in chat' in text
    assert 'work will continue' in text
    assert 'completed' in text and 'uncertain' in text
    assert plugin.notify_tool.SCHEMA['parameters']['required'] == ['title', 'body']
    assert plugin.notify_tool.SCHEMA['parameters']['properties']['progress_only']['type'] == 'boolean'

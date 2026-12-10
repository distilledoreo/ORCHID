"""An unavailable tool attempt is replanned before either HTTP mode can expose it."""
import copy
import json
import sys
import threading
import types

import pytest

from memory_gateway.specprefill.native import NativeResources
from memory_gateway.specprefill.service import Cancelled
from memory_gateway.specprefill.tool_repair import (
    repair_request,
    source_request,
    source_urls,
    unavailable_tools,
    unverified_fetch_urls,
)

TOOLS = [{'type': 'function', 'function': {'name': 'web_search', 'parameters': {
    'type': 'object', 'properties': {'query': {'type': 'string'}}}}}]
BAD = ('Let me look at your workspace files.\n\n<tool_call>\n<function=list_files>\n'
       '<parameter=path>\n.\n</parameter>\n</function>\n</tool_call>')


def completion(content, calls=None):
    message = {'role': 'assistant', 'content': content}
    if calls:
        message['tool_calls'] = calls
    return {'choices': [{'message': message, 'finish_reason': 'tool_calls' if calls else 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120}}


@pytest.fixture
def native(monkeypatch):
    server = types.ModuleType('serve.server')
    server.tool_choice_of = lambda value: ('none' if value == 'none' else 'auto', None)
    serve = types.ModuleType('serve')
    serve.server = server
    monkeypatch.setitem(sys.modules, 'serve', serve)
    monkeypatch.setitem(sys.modules, 'serve.server', server)
    resource = object.__new__(NativeResources)
    resource._native = types.SimpleNamespace(model='m')
    return resource


def responses(native, results, cancel_after_first=None):
    seen = []

    def attempt(svc, req, on_text, cancel):
        seen.append(copy.deepcopy(req))
        result = copy.deepcopy(results[len(seen) - 1])
        if on_text and result['choices'][0]['message'].get('content'):
            on_text(result['choices'][0]['message']['content'])
        if len(seen) == 1 and cancel_after_first is not None:
            cancel_after_first.set()
        return result

    native._native_attempt = attempt
    return seen


def request(**extra):
    return {'messages': [{'role': 'user', 'content': 'I am chairman for the midweek meeting tonight.'}],
            'tools': copy.deepcopy(TOOLS), **extra}


@pytest.mark.parametrize('streamed', [False, True])
def test_exact_incident_replans_without_ever_showing_markup(native, streamed):
    call = {'id': 'call_search', 'type': 'function',
            'function': {'name': 'web_search', 'arguments': '{"query":"meeting program"}'}}
    seen = responses(native, [completion(BAD, [call]), completion('I can help you prepare.')])
    emitted = []
    payload = request()
    original = copy.deepcopy(payload)
    result = native.native(payload, (lambda *text: emitted.append(text)) if streamed else None)
    assert result['choices'][0]['message']['content'] == 'I can help you prepare.'
    assert result['choices'][0]['message'].get('tool_calls') is None
    assert result['orchid_tool_repair']['discarded_usage'] == [completion(BAD)['usage']]
    assert len(seen) == 2
    assert 'list_files' in seen[1]['messages'][0]['content']
    assert seen[1]['tools'] == payload['tools'] and payload == original
    # Streaming shows the text before the attempted call; the markup never reaches the client.
    assert emitted == [('Let me look at your workspace files.\n\n',), ('\n\nI can help you prepare.',)] if streamed else emitted == []


def test_repaired_reply_may_use_a_declared_tool(native):
    call = {'id': 'valid', 'function': {'name': 'web_search', 'arguments': '{"query":"program"}'}}
    seen = responses(native, [completion(BAD), completion('I will search.', [call])])
    emitted = []
    result = native.native(request(), lambda *value: emitted.append(value))
    assert result['choices'][0]['message']['tool_calls'] == [call]
    assert result['choices'][0]['finish_reason'] == 'tool_calls'
    assert emitted == [('Let me look at your workspace files.\n\n',), ('\n\nI will search.',)] and len(seen) == 2


def test_repeat_failure_is_bounded_and_never_streams_markup(native):
    seen = responses(native, [completion(BAD), completion(BAD), completion(BAD)])
    emitted = []
    with pytest.raises(RuntimeError, match='after one repair'):
        native.native(request(), lambda *value: emitted.append(value))
    assert len(seen) == 3 and emitted == [('Let me look at your workspace files.\n\n',)]


def test_second_invalid_draft_answers_without_tools(native):
    seen = responses(native, [completion(BAD), completion(BAD), completion('Here is what I found.')])
    emitted = []
    result = native.native(request(), lambda *value: emitted.append(value))
    assert result['choices'][0]['message']['content'] == 'Here is what I found.'
    assert seen[2]['tool_choice'] == 'none' and 'Nothing else can be looked up' in seen[2]['messages'][0]['content']
    assert result['orchid_tool_repair']['attempts'] == 3 and len(result['orchid_tool_repair']['discarded_usage']) == 2
    assert all('<tool_call>' not in ''.join(v[0] for v in emitted) for _ in [0])


def test_tool_free_answer_may_not_call_even_a_declared_tool(native):
    call = [{'id': 'c', 'type': 'function', 'function': {'name': 'web_search', 'arguments': '{"query": "x"}'}}]
    seen = responses(native, [completion(BAD), completion(BAD), completion(None, call)])
    with pytest.raises(RuntimeError, match='tool-free answer'):
        native.native(request())
    assert len(seen) == 3


def test_cancellation_prevents_repair_inference(native):
    cancel = threading.Event()
    seen = responses(native, [completion(BAD)], cancel_after_first=cancel)
    with pytest.raises(Cancelled):
        native.native(request(), cancel=cancel)
    assert len(seen) == 1


@pytest.mark.parametrize('options', [{'tools': []}, {'tool_choice': 'none'}])
def test_no_tools_and_disabled_tools_keep_unbuffered_text(native, options):
    seen = responses(native, [completion('Example: ' + BAD)])
    emitted = []
    result = native.native(request(**options), lambda *value: emitted.append(value))
    assert emitted == [('Example: ' + BAD,)]
    assert len(seen) == 1 and 'orchid_tool_repair' not in result


@pytest.mark.parametrize('text', [
    '```xml\n' + BAD + '\n```',
    '~~~xml\n' + BAD + '\n~~~',
    '`' + BAD + '`',
    '\n'.join('> ' + line for line in BAD.splitlines()),
])
def test_documentation_and_quoted_markup_are_not_actions(text):
    assert unavailable_tools({'content': text}, TOOLS) == []


def test_unknown_structured_calls_are_also_rejected_and_namespace_aliases_allowed():
    assert unavailable_tools({'tool_calls': [{'function': {'name': 'list_files'}}]}, TOOLS) == ['list_files']
    tools = [{'type': 'function', 'function': {'name': 'browser.search'}}]
    assert unavailable_tools({'tool_calls': [{'function': {'name': 'browser__search'}}]}, tools) == []


@pytest.mark.parametrize('content', ['Existing instructions.', [{'type': 'text', 'text': 'Instructions.'}]])
def test_retry_preserves_existing_system_content_and_history(content):
    payload = {'messages': [{'role': 'system', 'content': content}, {'role': 'user', 'content': 'Hi'}],
               'tools': TOOLS, 'max_tokens': 512}
    original = copy.deepcopy(payload)
    repaired = repair_request(payload, ['list_files'])
    assert payload == original
    assert repaired['messages'][1:] == payload['messages'][1:]
    assert repaired['tools'] == TOOLS and repaired['max_tokens'] == 512
    first = repaired['messages'][0]['content']
    assert first.startswith(content) if isinstance(content, str) else first[:-1] == content


FETCH = {'type': 'function', 'function': {'name': 'fetch_page', 'parameters': {
    'type': 'object', 'properties': {'url': {'type': 'string'}}}}}
SOURCE = 'https://wol.jw.org/en/wol/h/r1/lp-e'
INVENTED = 'https://wol.jw.org/en/wol/d/r1/lp/102024453'


def fetch_call(url):
    return {'id': 'fetch', 'type': 'function',
            'function': {'name': 'fetch_page', 'arguments': json.dumps({'url': url})}}


def researched_request():
    return request(tools=TOOLS + [FETCH], messages=[
        {'role': 'user', 'content': 'Find the meeting program.'},
        {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'search', 'function': {'name': 'web_search', 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': 'search', 'content': json.dumps({
            'evidence': [{'url': SOURCE, 'status': 'snippet_only'}]})}])


@pytest.mark.parametrize('streamed', [False, True])
def test_invented_article_url_is_replanned_to_an_exact_search_link(native, streamed):
    seen = responses(native, [completion(None, [fetch_call(INVENTED)]),
                              completion(None, [fetch_call(SOURCE)])])
    emitted = []
    result = native.native(researched_request(), (lambda *value: emitted.append(value)) if streamed else None)
    assert result['choices'][0]['message']['tool_calls'] == [fetch_call(SOURCE)]
    assert len(seen) == 2 and emitted == []
    notice = seen[1]['messages'][0]['content']
    assert INVENTED in notice and SOURCE in notice and 'Never invent an article address' in notice


def test_without_any_source_link_repair_requests_search_first(native):
    call = {'id': 'search', 'function': {'name': 'web_search', 'arguments': '{"query":"meeting program"}'}}
    seen = responses(native, [completion(None, [fetch_call(INVENTED)]), completion(None, [call])])
    result = native.native(request(tools=TOOLS + [FETCH]))
    assert result['choices'][0]['message']['tool_calls'] == [call]
    assert 'use web_search first' in seen[1]['messages'][0]['content']


def test_explicit_user_urls_are_allowed_even_when_they_may_return_404():
    payload = request(messages=[{'role': 'user', 'content': 'Please fetch ' + INVENTED}])
    assert unverified_fetch_urls({'tool_calls': [fetch_call(INVENTED)]}, payload) == []


def test_assistant_guesses_and_failed_tool_messages_are_not_sources():
    payload = request(messages=[
        {'role': 'assistant', 'content': 'Try ' + INVENTED, 'tool_calls': [fetch_call(INVENTED)]},
        {'role': 'tool', 'tool_call_id': 'fetch', 'content': json.dumps({
            'error': 'Page not found', 'requested_url': INVENTED})}])
    assert source_urls(payload) == []
    assert unverified_fetch_urls({'tool_calls': [fetch_call(INVENTED)]}, payload) == [INVENTED]


def test_url_fragment_does_not_change_the_page_but_path_and_query_do():
    payload = researched_request()
    assert unverified_fetch_urls({'tool_calls': [fetch_call(SOURCE + '#section')]}, payload) == []
    for altered in [SOURCE + '/different', SOURCE + '?different=1']:
        assert unverified_fetch_urls({'tool_calls': [fetch_call(altered)]}, payload) == [altered]


def test_repeated_guessed_urls_answer_from_the_search_results(native):
    seen = responses(native, [completion(None, [fetch_call(INVENTED)])] * 2 + [completion('From the search results: ...')])
    result = native.native(researched_request())
    assert len(seen) == 3 and seen[2]['tool_choice'] == 'none'
    assert result['choices'][0]['message']['content'].startswith('From the search results')
    assert not result['choices'][0]['message'].get('tool_calls')


def test_page_source_instruction_is_present_before_first_attempt_and_keeps_history(native):
    payload = researched_request()
    original = copy.deepcopy(payload)
    seen = responses(native, [completion(None, [fetch_call(SOURCE)])])
    native.native(payload)
    assert 'use web_search first' in seen[0]['messages'][0]['content']
    assert seen[0]['messages'][1:] == original['messages']
    assert payload == original
    assert source_request(request())['messages'] == request()['messages']


def test_links_returned_by_a_successful_page_are_followable_sources():
    target = 'https://wol.jw.org/en/wol/d/r1/lp-e/202026280'
    payload = request(messages=[
        {'role': 'assistant', 'tool_calls': [fetch_call(SOURCE)]},
        {'role': 'tool', 'tool_call_id': 'fetch', 'content': json.dumps({
            'status': 'retrieved', 'url': SOURCE, 'links': [{'url': target, 'text': 'Meeting week'}]})}])
    assert target in source_urls(payload)
    assert unverified_fetch_urls({'tool_calls': [fetch_call(target)]}, payload) == []


def test_tool_reply_text_streams_before_the_check_finishes():
    """Text and reasoning reach the client as generated; only a marker and what follows wait."""
    from memory_gateway.specprefill.native import HeldText
    emitted = []
    held = HeldText(lambda *value: emitted.append(value))
    for piece in ['Searching', ' now. <tool', '_call>\n<function=web_search>']:
        held.feed(piece)
    held.feed('thinking...', 'reasoning')
    assert emitted == [('Searching',), (' now. ',), ('thinking...', 'reasoning')]
    held.finish('Searching now.')
    assert held.sent == 'Searching now. '


def test_a_partial_marker_is_released_once_it_cannot_be_one():
    from memory_gateway.specprefill.native import HeldText
    emitted = []
    held = HeldText(lambda *value: emitted.append(value[0]))
    held.feed('Use a <')
    held.feed('b>bold</b> tag.')
    held.finish('Use a <b>bold</b> tag.')
    assert ''.join(emitted) == 'Use a <b>bold</b> tag.'


def test_answer_after_a_valid_call_streams_whole(native):
    call = {'id': 'valid', 'type': 'function', 'function': {'name': 'web_search', 'arguments': '{"query":"x"}'}}
    responses(native, [completion('Checking the program.', [call])])
    emitted = []
    result = native.native(request(), lambda *value: emitted.append(value))
    assert result['choices'][0]['message']['tool_calls'] == [call]
    assert ''.join(v[0] for v in emitted) == 'Checking the program.'


def test_tool_free_answer_sees_tool_history_as_plain_text():
    from memory_gateway.specprefill.tool_repair import answer_request
    req = researched_request()
    req['messages'].insert(0, {'role': 'system', 'content': 'You are FRIDAY.'})
    out = answer_request(req)
    assert out['tool_choice'] == 'none' and 'tools' not in out
    assert all(m['role'] != 'tool' and not m.get('tool_calls') for m in out['messages'])
    text = json.dumps(out['messages'])
    assert 'Information found by web_search' in text and 'Used tools' not in text
    assert out['messages'][0]['content'].startswith('You are FRIDAY.') and 'Nothing else can be looked up' in out['messages'][0]['content']

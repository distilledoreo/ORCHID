"""Bounded recovery for model attempts to call tools a request did not declare."""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit, urlunsplit

from .tools import functions

_OPENER = re.compile(r'<tool_call>\s*<function=([^>\n]{1,128})>')
_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})')
_TICKS = re.compile(r'`+')
_URL = re.compile(r'https://[^\s<>"\'`\\]+', re.I)


def _outside_code(text):
    """Mask Markdown code and block quotes, retaining positions and newlines."""
    output, fence, inline = [], None, None
    for line in text.splitlines(keepends=True):
        marker = _FENCE.match(line)
        if fence is not None:
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not line[marker.end():].strip()):
                fence = None
            output.append('\n' if line.endswith('\n') else '')
            continue
        if marker and inline is None:
            fence = marker[1]
            output.append('\n' if line.endswith('\n') else '')
            continue
        if line.lstrip().startswith('>'):
            output.append('\n' if line.endswith('\n') else '')
            continue
        start = 0
        for match in _TICKS.finditer(line):
            if inline is None:
                output.append(line[start:match.start()])
                inline = len(match[0])
            elif len(match[0]) == inline:
                inline = None
            start = match.end()
        output.append(line[start:] if inline is None else ('\n' if line.endswith('\n') else ''))
    return ''.join(output)


def unavailable_tools(message, tools):
    """Find action-shaped undeclared calls, preserving quoted documentation as text."""
    allowed = {tool['name'] for tool in functions(tools)}
    allowed |= {name.replace('.', '__', 1) for name in allowed if '.' in name}
    names = {call.get('function', {}).get('name') for call in message.get('tool_calls') or []}
    names.update(match[1].strip() for match in _OPENER.finditer(
        _outside_code(message.get('content') or '')))
    return sorted(name for name in names if isinstance(name, str) and name not in allowed)


def _canonical_url(url):
    try:
        parts = urlsplit(url)
        if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password:
            return None
        port = parts.port
        host = parts.hostname.lower() + (f':{port}' if port not in (None, 443) else '')
        return urlunsplit(('https', host, parts.path or '/', parts.query, ''))
    except (ValueError, TypeError):
        return None


def _urls(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _urls(item)
    elif isinstance(value, list):
        for item in value:
            yield from _urls(item)
    elif isinstance(value, str):
        if value.lstrip().startswith(('{', '[')):
            try:
                yield from _urls(json.loads(value))
                return
            except ValueError:
                pass
        for match in _URL.finditer(value):
            yield match[0].rstrip('.,;!?)]}')


def source_urls(request):
    """Links supplied by the user or by completed search/page tools, newest sources first.

    This tracks provenance for URL selection, not permission or website truth.
    The page broker still performs its own DNS, redirect, TLS and size checks.
    Assistant prose and failed tool results are not discovery evidence.
    """
    messages = request.get('messages') or []
    calls = {call.get('id'): call.get('function', {}).get('name')
             for message in messages for call in message.get('tool_calls') or []}
    found, seen = [], set()
    for message in reversed(messages):
        content = message.get('content') or ''
        if message.get('role') == 'user':
            value = content if isinstance(content, str) else [
                part.get('text', '') for part in content if part.get('type') == 'text']
        elif message.get('role') == 'tool' and calls.get(message.get('tool_call_id')) in ('web_search', 'fetch_page'):
            try:
                value = json.loads(content)
            except (ValueError, TypeError):
                # Plain error strings are not sources; plain search output can carry links.
                if not isinstance(content, str) or re.match(r'(?i)^\s*(error|HTTP\s*\d|\d{3}:)', content):
                    continue
                value = content
            if isinstance(value, dict) and (value.get('error') or value.get('detail') and
                    not any(key in value for key in ('evidence', 'results', 'passages'))):
                continue
            if calls.get(message.get('tool_call_id')) == 'fetch_page' and (
                    not isinstance(value, dict) or value.get('status') != 'retrieved'):
                continue
        else:
            continue
        for url in _urls(value):
            canonical = _canonical_url(url)
            if canonical and canonical not in seen:
                seen.add(canonical)
                found.append(url)
                if len(found) >= 128:
                    return found
    return found


def unverified_fetch_urls(message, request):
    """A model-created page address must come from user input or tool evidence."""
    allowed = {_canonical_url(url) for url in source_urls(request)}
    rejected = []
    for call in message.get('tool_calls') or []:
        function = call.get('function') or {}
        if function.get('name') != 'fetch_page':
            continue
        arguments = function.get('arguments') or {}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                continue  # The tool's argument validation reports malformed JSON.
        url = arguments.get('url') if isinstance(arguments, dict) else None
        if isinstance(url, str) and _canonical_url(url) not in allowed and url not in rejected:
            rejected.append(url)
    return rejected


def _instruct(request, notice):
    messages = [dict(message) for message in request['messages']]
    if messages and messages[0]['role'] == 'system':
        content = messages[0].get('content') or ''
        messages[0]['content'] = (content + '\n\n' + notice if isinstance(content, str) else
                                  [*content, {'type': 'text', 'text': notice}])
    else:
        messages.insert(0, {'role': 'system', 'content': notice})
    return {**request, 'messages': messages}


def source_request(request):
    """Tell the model the URL rule before it drafts its first tool call."""
    if not any(tool.get('name') == 'fetch_page' for tool in functions(request.get('tools'))):
        return request
    return _instruct(request,
        'For fetch_page, copy the page URL exactly from user input or completed web_search/page '
        'results. Never invent article paths or document IDs. If no suitable URL has been supplied '
        'or discovered, use web_search first if it is available. A page returning 404 means that '
        'specific address was not found; it does not establish a website outage.')


def _plain_history(messages):
    """The conversation with tool calls dropped and results kept as plain text, so a tool-free reply has no call
    format (or note about one) to copy."""
    names, out = {}, []
    for message in messages:
        role = message.get('role')
        if role == 'assistant' and message.get('tool_calls'):
            for call in message['tool_calls']:
                names[call.get('id')] = (call.get('function') or {}).get('name', 'tool')
            text = (message.get('content') or '').strip()
            if text:
                out.append({'role': 'assistant', 'content': text})
        elif role == 'tool':
            content = message.get('content')
            content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            out.append({'role': 'user', 'content': f"Information found by {names.get(message.get('tool_call_id'), 'a lookup')}:\n{content}"})
        else:
            out.append(dict(message))
    return out


def answer_request(request):
    """The last resort after two invalid drafts: the same history as text, no tools, an answer from what is there."""
    notice = ('Final reply: two drafts requested tools or page addresses that cannot run; neither was shown and nothing '
              'from them was executed. Nothing else can be looked up or opened now. Write your final answer to the user '
              'in plain words from the conversation and the information already found above, and say plainly what is '
              'still unverified. Do not say you will check, try, look up or open anything else.')
    plain = {**request, 'messages': _plain_history(request.get('messages') or [])}
    plain.pop('tools', None)
    return {**_instruct(plain, notice), 'tool_choice': 'none'}


def repair_request(request, names=(), urls=()):
    """A new prompt, leaving the client's history and declared tool set untouched."""
    problem = ('A rejected draft attempted unavailable tool name(s) '
               f'{json.dumps(names, ensure_ascii=False)}. ' if names else '')
    if urls:
        known, length = [], 0
        for url in source_urls(request):
            if len(known) >= 8 or length + len(url) > 4096:
                break
            known.append(url)
            length += len(url)
        problem += (
            'A rejected draft attempted fetch_page with page addresses not supplied by the user '
            f'or returned by tools: {json.dumps(urls, ensure_ascii=False)}. '
            'Never invent an article address or document ID. Copy an exact URL from user input '
            'or search/page results. If no suitable source link is present, use web_search first '
            'if it is available. Do not describe a nonexistent guessed page as a website outage. '
            f'Recent supplied source links: {json.dumps(known, ensure_ascii=False)}. '
        )
    notice = (
        'Tool request correction: ' + problem +
        'That draft was not shown and no tool from it was executed. '
        'Produce a fresh reply to the user. Use only the functions actually '
        'declared in the tools section, with their declared parameters; do not invent or rename '
        'functions. If the user is simply chatting or no available function supports the task, '
        'answer conversationally without a call. Do not print attempted tool-call markup as prose.'
    )
    return _instruct(request, notice)

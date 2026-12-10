"""Lazy local-model resources for the gateway. Never touches a running service."""
import json
import os
import sys
import threading
from pathlib import Path

from .cached_student import CachedStudent
from .compacting_session import CompactingSession
from .compaction_adapters import AdaptiveSelector, NativeSummarizer, NativeTarget
from .core import compatible_ids
from .student import Student


def _add_strata_paths(root: Path):
    for candidate in (root / 'terminal' / 'tools', root / 'terminal', root / 'tools', root):
        s = str(candidate)
        if candidate.is_dir() and s not in sys.path:
            sys.path.insert(0, s)


def _load_strata_tokenizer(st, directory: Path):
    vocab = json.loads((directory / 'vocab.json').read_text(encoding='utf-8'))
    tokens = [None] * len(vocab)
    for text, index in vocab.items():
        tokens[index] = text
    merges = (directory / 'merges.txt').read_text(encoding='utf-8').split('\n')
    types = json.loads((directory / 'token_type.json').read_text(encoding='utf-8'))
    tcfg = {}
    tjson = directory / 'tokenizer.json'
    if tjson.is_file():
        try:
            tcfg = json.loads(tjson.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            tcfg = {}
    try:
        tok = st.Tokenizer(tokens, merges, types, tcfg.get('pre') or 'qwen35', tcfg.get('special_ids') or None)
    except TypeError:
        tok = st.Tokenizer(tokens, merges, types)
    return tok, vocab


def _load_student_strata_tokenizer(st, student_path):
    """Build a fast strata_tokenizer.Tokenizer directly from a HF Qwen3.5 student tokenizer.json."""
    desc = json.loads((Path(student_path) / 'tokenizer.json').read_text(encoding='utf-8'))
    base = desc['model']['vocab']
    added = desc.get('added_tokens') or []
    size = max(max(base.values()) if base else -1, max((int(a['id']) for a in added), default=-1)) + 1
    tokens = [None] * size
    types = [1] * size
    for text, idx in base.items():
        tokens[int(idx)] = text
    for a in added:
        aid = int(a['id'])
        tokens[aid] = a['content']
        types[aid] = 3 if a.get('special') else 4
    for i, t in enumerate(tokens):
        if t is None:
            tokens[i] = f'<|unused_{i}|>'
    merges = [m if isinstance(m, str) else ' '.join(m) for m in desc['model']['merges']]
    try:
        tok = st.Tokenizer(tokens, merges, types, 'qwen35', None)
    except TypeError:
        tok = st.Tokenizer(tokens, merges, types)
    allowed = {int(idx) for idx in base.values()} | {int(a['id']) for a in added}
    return tok, allowed


class NativeResources:
    def __init__(self, config_path, student_path, limits, log_path, *, archive_cache_bytes=8 * 1024**2,
                 lean=False, vram_reserve_mib=4096, sparse_keys=None, sparse_rows=None, kv=None,
                 target_park_mib=0, restore_floor_mib=1024, elastic=None, native_only=False,
                 native_window=262144, native_reserve_mib=700):
        self.archive_cache_bytes = archive_cache_bytes
        # Elastic engine (a Strata build with VRAM <mib> under --kv-grow): Flash-Next keeps whole agent
        # conversations in a 256K elastic K/V and hands the student its VRAM only when a lean turn needs it.
        # {'exe', 'window', 'prefill', 'student_mib', 'base_mib'}; None: the fixed lean configuration.
        self.elastic = elastic
        self.student_on_gpu = True
        self.lean = lean
        cfg = json.loads(Path(config_path).read_text())
        root = Path(cfg['cwd'])
        _add_strata_paths(root)
        import strata_tokenizer as st
        from serve.server import StrataEngine, child_env
        directory = Path(cfg['tokenizer'])
        self.tok, vocab = _load_strata_tokenizer(st, directory)
        self.student_tok = self.tok
        template = directory / 'chat_template.jinja'
        if not template.exists():
            for cand in (root / 'terminal' / 'serve' / 'chat_template.jinja', root / 'serve' / 'chat_template.jinja'):
                if cand.exists():
                    template = cand
                    break
        self.template_path = template
        self.model_name = cfg.get('model_name', 'qwen3.8-flash-next')
        self.is_inkling = (cfg.get('arch') == 'inkling2_loop'
                           or Path(str(cfg.get('exe', ''))).name.lower().startswith('strata-inkling'))
        self._native = None
        self.is_qwen4 = cfg.get('arch') == 'qwen4exp_q4_lite'
        if self.is_qwen4:
            from serve.server import Vision, engine_args, vision_env

            # The standalone runtime owns its tiers and reuses the active prefix.
            # Flash-Next's VRAM and session-file protocol does not apply here.
            self.elastic = None
            env = child_env(cfg)
            self.vision = None
            self.has_vision = False
            args = list(engine_args(cfg, cfg['exe']))
            if cfg.get('vision'):
                vcfg = {k: (os.path.abspath(os.path.join(cfg['cwd'], v))
                            if k in ('exe', 'mmproj', 'model') and isinstance(v, str) and not os.path.isabs(v) else v)
                        for k, v in cfg['vision'].items()}
                self.vision = Vision(vcfg, log=open(log_path, 'a', encoding='utf-8'), env=vision_env(cfg, env))
                self.has_vision = True
                if '--vision' not in args:
                    args.append('--vision')
            self.engine = StrataEngine(cfg['exe'], args,
                                       cwd=cfg['cwd'], log=str(log_path), env=env)
            self.student = self.selector = self.target = self.summarize = None
            if native_only:
                return
            try:
                descriptor = json.loads((Path(student_path) / 'tokenizer.json').read_text())
                allowed = compatible_ids(vocab, descriptor)
                if not allowed:
                    raise ValueError('Qwen4 and the SpecPrefill student have no shared token IDs')
                self.student = CachedStudent(Student(student_path, allowed), block=2048 if lean else 1024,
                                             sparse_keys=sparse_keys if lean else None,
                                             sparse_rows=sparse_rows if lean else None)
                self.selector = self.student if lean else AdaptiveSelector(self.student)
                self.target = NativeTarget(self.engine, stop_ids=(248044, 248046))
                self.summarize = NativeSummarizer(self.target, self.tok, context_limit=limits.target_context)
            except BaseException:
                self.engine.close()
                raise
            return
        if self.is_inkling:
            # Inkling-2-Mini runs on its own dedicated shape engine (strata-inkling) with in-process Vision
            # and DFlash 2. The student stays on GPU 0 (parent CUDA_VISIBLE_DEVICES) while strata-inkling
            # runs on GPU 1 (cfg['env']), so no elastic VRAM sharing is needed.
            self.elastic = None
            elastic = None
            args = list(cfg['args'])
            self.has_vision = '--vision' in args
            env = child_env(cfg)
            self.vision = None
            self.engine = StrataEngine(cfg['exe'], args, cwd=cfg['cwd'], log=str(log_path), env=env)
            if native_only:
                self.student = self.selector = self.target = self.summarize = None
                return
            try:
                self.student_tok, allowed = _load_student_strata_tokenizer(st, student_path)
                self.student = CachedStudent(Student(student_path, allowed), block=2048 if lean else 1024,
                                             sparse_keys=sparse_keys if lean else None,
                                             sparse_rows=sparse_rows if lean else None)
                self.selector = self.student if lean else AdaptiveSelector(self.student)
                self.target = NativeTarget(self.engine, stop_ids=(200006, 199999))
                self.summarize = NativeSummarizer(self.target, self.tok, context_limit=limits.target_context)
            except BaseException:
                self.engine.close()
                raise
            return

        self.has_vision = False
        args = [a for a in cfg['args'] if a not in ('--selected-prefill', '--selected-prefix-cache')]
        # Native only (SpecPrefill off): plain Flash-Next with its whole window, no student.
        window = native_window if native_only else elastic['window'] if elastic else limits.target_context
        if native_only:
            elastic, vram_reserve_mib = None, native_reserve_mib
        for flag, value in (('--max-context', window), ('--kv-resident', 0 if elastic else window),
                            # Elastic: the cache starts at its full size (it can't grow past it later)
                            # and frees the student's VRAM right after the engine is up.
                            ('--vram-reserve-mib', elastic['base_mib'] if elastic else vram_reserve_mib),
                            *((('--prefill', elastic['prefill']),) if elastic else ()),
                            ('--prompt-cache', 6),
                            # Parked conversations: a thread switch keeps the other thread's
                            # Flash-Next K/V in RAM instead of re-reading its prompt.
                            ('--conversation-cache-mib', target_park_mib if lean else 0),
                            *((('--conversation-cache-slots', 4), ('--conversation-cache-min-tokens', 4096))
                              if lean and target_park_mib else ()),
                            ('--turn-token', 248045),
                            # RAM kept free when saving or restoring a session file (Strata's
                            # default 2560 refuses restores on a 62 GB machine running 47 GB of experts).
                            ('--conversation-cache-min-free-mib', restore_floor_mib),
                            *((('--kv', kv),) if kv else ())):
            if flag in args:
                args[args.index(flag)+1] = str(value)
            else:
                args.extend((flag, str(value)))
        if elastic and '--kv-grow' not in args:
            args.append('--kv-grow')
        env = child_env(cfg)
        env.update(STRATA_ROUTE_TAIL_SKIP='0', STRATA_PREFILL_CPU_SHARE='0')
        # Images (native turns): Strata's image encoder, started before the engine as Strata's own
        # server does, so the engine's automatic expert cache sizes itself around the encoder's VRAM.
        self.vision = None
        if cfg.get('vision'):
            from serve.server import Vision, vision_env
            vcfg = {k: (os.path.abspath(os.path.join(cfg['cwd'], v))
                        if k in ('exe', 'mmproj', 'model') and isinstance(v, str) and not os.path.isabs(v) else v)
                    for k, v in cfg['vision'].items()}
            self.vision = Vision(vcfg, log=open(log_path, 'a', encoding='utf-8'), env=vision_env(cfg, env))
        self.engine = StrataEngine(elastic['exe'] if elastic else cfg['exe'], args, cwd=cfg['cwd'],
                                   log=str(log_path), env=env)
        if native_only:
            self.student = self.selector = self.target = self.summarize = None
            return
        try:
            if elastic:
                self.vram(elastic['student_mib'])
            allowed = compatible_ids(vocab, json.loads((Path(student_path) / 'tokenizer.json').read_text()))
            self.student = CachedStudent(Student(student_path, allowed), block=2048 if lean else 1024,
                                         sparse_keys=sparse_keys if lean else None,
                                         sparse_rows=sparse_rows if lean else None)
            self.selector = self.student if lean else AdaptiveSelector(self.student)
            self.target = NativeTarget(self.engine)
            self.summarize = NativeSummarizer(self.target, self.tok, context_limit=limits.target_context)
        except BaseException:
            self.engine.close()
            raise

    def session(self, path, system, limits):
        if getattr(self, "lean", False):
            from .spec_session import SpecSession
            if self.is_inkling:
                if Path(path).exists() or Path(path).with_suffix('.json').exists():
                    return SpecSession.restore(path, self.student_tok, self.student, self.target,
                                               target_tok=self.tok, dialect='inkling')
                return SpecSession(self.student_tok, self.student, self.target, system=system, limits=limits,
                                   checkpoint=path, target_tok=self.tok, dialect='inkling')
            dialect = 'qwen4' if self.is_qwen4 else 'qwen'
            if Path(path).exists() or Path(path).with_suffix('.json').exists():
                return SpecSession.restore(path, self.tok, self.student, self.target, dialect=dialect)
            return SpecSession(self.tok, self.student, self.target, system=system, limits=limits,
                               checkpoint=path, dialect=dialect)
        if Path(path).exists() or Path(path).with_suffix('.archive.sqlite3').exists():
            return CompactingSession.restore(path, self.tok, self.selector, self.target, self.summarize,
                                             archive_cache_bytes=self.archive_cache_bytes)
        return CompactingSession(self.tok, self.selector, self.target, self.summarize,
                                 system=system, limits=limits, checkpoint=path,
                                 archive_cache_bytes=self.archive_cache_bytes)

    def vram(self, reserve_mib, drop=False, timeout=120.0):
        """Elastic engine: keep `reserve_mib` of VRAM free (`drop`: the live conversation goes too)."""
        import queue
        import time

        from serve.server import EngineDied
        engine = self.engine
        if not engine.alive():
            raise EngineDied('the engine is not running')
        engine.proc.stdin.write(f'VRAM {int(reserve_mib)}' + (' drop' if drop else '') + '\n')
        engine.proc.stdin.flush()
        deadline = time.time() + timeout
        while True:
            try:
                line = engine.lines.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                raise EngineDied('the engine did not answer the VRAM command') from None
            if line is None:
                raise EngineDied('the engine ended')
            line = line.strip()
            if line.startswith('ERR'):
                raise ValueError(line[4:].strip() or 'the engine refused the VRAM command')
            if line.startswith('VRAM '):
                return dict(kv.partition('=')[::2] for kv in line.split()[1:])
            if time.time() > deadline:
                raise EngineDied('the engine did not answer the VRAM command')

    def student_device(self, device):
        """Move the student's weights (its cache is parked by the caller first)."""
        model = self.student.student.model
        model.to(device)
        self.student_on_gpu = device == 'cuda'
        if device != 'cuda':
            import torch
            torch.cuda.empty_cache()

    def save_target(self, path):
        """Write the engine's current conversation (a thread's Flash-Next K/V) to a session file."""
        if self.is_qwen4 or getattr(self, 'is_inkling', False):
            return None
        from serve.server import EngineDied, SessionRefused
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        try:
            return self.engine.session_file('save', str(path))
        except SessionRefused as error:
            print(f'orchid: session save of {Path(path).name[:12]} refused ({error.kind}: {error})', file=sys.stderr)
            return None
        except (EngineDied, OSError):
            return None  # Not saved: this thread's prompt is read again when it returns.

    def restore_target(self, path):
        """Load a thread's saved Flash-Next K/V, so its next prompt is read from where it stopped."""
        if self.is_qwen4 or getattr(self, 'is_inkling', False):
            return None
        from serve.server import EngineDied, SessionRefused
        if not Path(path).exists():
            return None
        try:
            return self.engine.session_file('restore', str(path))
        except EngineDied:
            return None  # The next request restarts the engine and reads the prompt.
        except SessionRefused as error:
            print(f'orchid: session restore of {Path(path).name[:12]} refused ({error.kind}: {error})', file=sys.stderr)
            if error.kind == 'invalid':
                Path(path).unlink(missing_ok=True)  # Another engine version or a damaged file.
            return None  # Memory, storage or I/O: the file stays for a later try.
        except OSError:
            return None

    def native(self, payload, on_text=None, cancel=None):
        """One plain Flash-Next chat completion through Strata's own OpenAI path.

        Same engine and prompt cache as the lean route, and the same template,
        tool, stop and sampling handling as Strata's native server. A prompt
        that does not fit the engine's window raises ValueError.
        """
        from serve import server as strata
        if self._native is None:
            from serve.frontend import ChatTemplate
            # fit_max_tokens=False: a max_tokens past the window is refused, as the gateway was built and
            # measured with (Strata 0.2 turned it on by default, trimming it instead).
            self._native = strata.Service(self.engine, self.tok, ChatTemplate(self.template_path),
                                          model_name=self.model_name, vision=self.vision, fit_max_tokens=False)
            if self.is_qwen4:
                self._native.model_arch = 'qwen4exp_q4_lite'
                self._native.set_family('qwen4')
                self._native.config_effort = 'off'
        svc = self._native
        req = {**payload, 'model': svc.model}
        cancel = cancel if cancel is not None else threading.Event()
        # Tool-enabled replies are checked before the reply ends. Strata 0.2 returns undeclared tool
        # attempts as prose, so text from the first tool-call marker on is held until the check passes;
        # reasoning and the text before any marker stream as they come, as without tools.
        guarded = bool(req.get('tools')) and strata.tool_choice_of(req.get('tool_choice'))[0] != 'none'
        if not guarded:
            return self._native_attempt(svc, req, on_text, cancel)
        from .service import Cancelled
        from .tool_repair import (
            answer_request,
            repair_request,
            source_request,
            unavailable_tools,
            unverified_fetch_urls,
        )
        req = source_request(req)
        discarded_usage = []
        shown = ''  # Text the client already has from a discarded attempt.
        # Attempt 0 as asked, 1 after a correction, 2 without tools: a second invalid draft (usually a guessed
        # page address after a good search) answers from what the conversation already holds rather than
        # failing the whole turn.
        for attempt in range(3):
            if cancel.is_set():
                raise Cancelled('The request was cancelled before generation')
            # A repaired attempt is not streamed: its reply is delivered whole, after what was shown.
            held = HeldText(on_text) if on_text and attempt == 0 else None
            result = self._native_attempt(svc, req, held.feed if held else None, cancel)
            message = result['choices'][0]['message']
            # The tool-free answer may not call or print any tool, declared or not.
            unavailable = unavailable_tools(message, req.get('tools') if attempt < 2 else [])
            unverified = unverified_fetch_urls(message, req) if attempt < 2 else []
            if not unavailable and not unverified:
                if cancel.is_set():
                    raise Cancelled('The request was cancelled before the reply was delivered')
                if discarded_usage:
                    result['orchid_tool_repair'] = {'attempts': attempt + 1,
                                                   'discarded_usage': discarded_usage}
                if held:
                    held.finish(message.get('content') or '')
                elif on_text and message.get('content'):
                    content = message['content']
                    rest = content[len(shown):] if content.startswith(shown) else ('\n\n' if shown else '') + content
                    if rest:
                        on_text(rest)
                return result
            if held:
                shown = held.sent
            if attempt == 0:
                discarded_usage.append(result.get('usage', {}))
                req = repair_request(req, unavailable, unverified)
                print('orchid: repairing a native reply with an unavailable tool or undiscovered page URL', file=sys.stderr)
            elif attempt == 1:
                discarded_usage.append(result.get('usage', {}))
                req = answer_request(req)
                print('orchid: invalid tool request again; answering without tools', file=sys.stderr)
        print('orchid: tool-free answer still requested a tool: ' + json.dumps(
            {'content': (message.get('content') or '')[:300], 'tool_calls': message.get('tool_calls')})[:600], file=sys.stderr)
        raise RuntimeError('Model repeated an invalid tool request after one repair and a tool-free answer')

    @staticmethod
    def _native_attempt(svc, req, on_text, cancel):
        from serve import server as strata
        messages, tools, kwargs = strata.openai_to_messages(req)
        if strata.tool_choice_of(req.get('tool_choice'))[0] == 'none':
            tools = None
        force = strata.forced_call(req.get('tool_choice'), tools)
        messages, validator = strata.prepare_format(req.get('response_format'), messages)
        strata.stop_strings(req)
        strata.check_request_sampling(req)
        maximum = int(req.get('max_completion_tokens') or req.get('max_tokens') or 0)
        ids, thinking, maximum = svc.prepare(messages, tools, kwargs, maximum, force=force, req=req)
        chunks = strata.openai_chunks(svc, req, ids, thinking, tools, maximum, cancel,
                                      force=force)
        if validator is not None:
            chunks = strata.structured_chunks(chunks, validator)

        def relay():
            for chunk in chunks:
                if chunk and on_text and chunk.get('choices'):
                    delta = chunk['choices'][0].get('delta') or {}
                    if delta.get('reasoning_content'):
                        on_text(delta['reasoning_content'], 'reasoning')
                    if delta.get('content'):
                        on_text(delta['content'])
                yield chunk
        return strata.openai_collect(relay())

    def close(self):
        if getattr(self, 'vision', None) is not None:
            self.vision.close()
            self.vision = None
        if self.selector is None:  # Native only: no student was loaded.
            self.engine.close()
            return
        self.selector.reset()
        self.engine.close()
        # Release the student's VRAM even if a session still references it, so a
        # restarted service in this process gets the same expert cache.
        model = self.student.student.model
        self.student = self.selector = None
        model.to('meta')
        import gc
        gc.collect()
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except ImportError:
            pass


class HeldText:
    """Streams a tool-enabled reply's text while holding back anything that may be a tool-call
    attempt written as prose (Strata 0.2 returns undeclared tools that way), so a repaired reply
    never shows the client that XML. Reasoning passes straight through."""
    MARKERS = ('<tool_call', '<function=')

    def __init__(self, emit):
        self.emit = emit
        self.sent = ''      # content the client has
        self.pending = ''   # content held back
        self.blocked = False

    def feed(self, value, kind='content'):
        if kind != 'content':
            self.emit(value, kind)
            return
        self.pending += value
        if self.blocked:
            return
        cut = min((i for i in (self.pending.find(m) for m in self.MARKERS) if i >= 0), default=-1)
        if cut >= 0:
            self.blocked = True
        else:
            # Keep a tail that could still grow into a marker.
            cut = len(self.pending)
            for marker in self.MARKERS:
                for size in range(min(len(marker) - 1, len(self.pending)), 0, -1):
                    if self.pending.endswith(marker[:size]):
                        cut = min(cut, len(self.pending) - size)
                        break
        self._send(self.pending[:cut])
        self.pending = self.pending[cut:]

    def finish(self, content):
        """After the check passed: deliver the rest of the reply's final text."""
        if content.startswith(self.sent):
            self._send(content[len(self.sent):])
        elif not self.blocked:
            self._send(self.pending)
        self.pending = ''

    def _send(self, text):
        if text:
            self.sent += text
            self.emit(text)

"""Unit test for cross-tokenizer ORCHID SpecSession targeting Inkling-2-Mini."""
from pathlib import Path
import tempfile
import unittest

from memory_gateway.specprefill.spec_session import SpecLimits, SpecSession
from memory_gateway.specprefill.service import SpecPrefillService


class FakeByteTokenizer:
    """Deterministic byte-level tokenizer with a configurable ID offset to simulate mismatched vocabs."""
    SPECIALS = (
        '<|im_start|>', '<|im_end|>', '<think>', '</think>',
        '<|message_system|>', '<|message_user|>', '<|message_model|>',
        '<|content_text|>', '<|content_thinking|>', '<|end_message|>',
        '<|content_model_end_sampling|>', '<|endoftext|>',
    )

    def __init__(self, offset=0):
        self.offset = offset
        self._s2id = {s: offset + 1000 + i for i, s in enumerate(self.SPECIALS)}
        self._id2b = {offset + b: bytes([b]) for b in range(256)}
        for s, i in self._s2id.items():
            self._id2b[i] = s.encode()

    def encode(self, text, parse_special=False):
        out = []
        i = 0
        while i < len(text):
            matched = None
            if parse_special:
                for s in self.SPECIALS:
                    if text.startswith(s, i):
                        matched = s
                        break
            if matched:
                out.append(self._s2id[matched])
                i += len(matched)
            else:
                for b in text[i].encode():
                    out.append(self.offset + b)
                i += 1
        return out

    def token_bytes(self, tid):
        return self._id2b[tid]

    def decode(self, ids):
        return b''.join(self._id2b[t] for t in ids).decode('utf-8', errors='replace')


class FakeStudent:
    def __init__(self):
        self.seen = []

    def trace(self, ids, keep_ratio=1.0):
        self.seen.append(list(ids))
        # Assign higher importance to tokens later in the source to test selection.
        return {'scores': [float(i + 1) for i in range(len(ids))]}

    def reset(self):
        pass


class FakeInklingTarget:
    stop_ids = (200006, 199999)

    def __init__(self, target_tok):
        self.tok = target_tok
        self.prompts = []
        self.on_token = None
        self.cancel = None

    def __call__(self, ids, maximum):
        self.prompts.append(self.tok.decode(ids))
        reply = self.tok.encode(
            '<|content_thinking|>checking the excerpt<|end_message|>'
            '<|message_model|><|content_text|>The secret code is DELTA-9.<|end_message|>'
            '<|content_model_end_sampling|>',
            parse_special=True,
        )
        return reply[:maximum]


class InklingSpecSessionTests(unittest.TestCase):
    def test_cross_tokenizer_selection_and_restore(self):
        student_tok = FakeByteTokenizer(offset=0)
        target_tok = FakeByteTokenizer(offset=5000)
        student = FakeStudent()
        target = FakeInklingTarget(target_tok)
        with tempfile.TemporaryDirectory() as tmp:
            ckpt = Path(tmp) / 'sess.sqlite3'
            limits = SpecLimits(student_context=8192, target_context=4096, answer_tokens=512,
                                chunk_tokens=32, new_rate=0.5, recall_tokens=64, patch_tokens=0)
            sess = SpecSession(student_tok, student, target, system='You are FRIDAY.',
                               limits=limits, checkpoint=ckpt, target_tok=target_tok, dialect='inkling')
            sess.add_source('notes.txt', 1, 'Line one filler text.\nSecret code: DELTA-9.\nLine three filler.\n')
            out = sess.answer('What is the secret code?', maximum=256, thinking=False)
            self.assertEqual(len(target.prompts), 1)
            prompt = target.prompts[0]
            # Target prompt must use Inkling channel framing, NEVER Qwen <|im_start|>.
            self.assertIn('<|message_system|><|content_text|>You are FRIDAY.<|end_message|>', prompt)
            self.assertIn('Thinking effort level: 0', prompt)
            self.assertIn('DELTA-9', prompt)
            self.assertNotIn('<|im_start|>', prompt)
            # Student IDs must stay exclusively within student_tok's vocabulary (< 5000).
            self.assertTrue(all(t < 5000 for t in sess.student_ids))
            # Target IDs must stay exclusively within target_tok's vocabulary (>= 5000).
            self.assertTrue(all(t >= 5000 for t in sess.target_ids))
            # Inkling output splits cleanly into reasoning + answer.
            reasoning, answer = SpecPrefillService._split_inkling(target_tok.decode(out))
            self.assertEqual(reasoning, 'checking the excerpt')
            self.assertEqual(answer, 'The secret code is DELTA-9.')
            sess.close()

            # Restore from SQLite checkpoint preserves dialect and both histories.
            restored = SpecSession.restore(ckpt, student_tok, student, target,
                                           target_tok=target_tok, dialect='inkling')
            self.assertEqual(restored.dialect, 'inkling')
            self.assertEqual(len(restored.target_history), 1)
            restored.close()


if __name__ == '__main__':
    unittest.main()

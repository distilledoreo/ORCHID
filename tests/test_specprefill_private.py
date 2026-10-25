"""Private turns (x-memory-private: incognito chats and one-shot helpers) leave nothing on disk."""
from test_specprefill_gateway_auto import Resources


class SessionFiles(Resources):
    """An engine that writes and reads session files, logging which (by name)."""
    def __init__(self):
        super().__init__()
        self.log = []

    def save_target(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'x' * 1000)
        self.log.append(('save', path.stem))
        return {'tokens': 1}

    def restore_target(self, path):
        found = path.exists()
        self.log.append(('restore', path.stem, found))
        return {'tokens': 1} if found else None


def test_private_turns_are_never_saved_or_recorded(tmp_path):
    from test_specprefill_gateway_auto import TOOL, chat, service
    r = SessionFiles()
    s, _ = service(tmp_path)
    s.resources_factory = lambda: r
    a = [('user', 'Agent A: fix the parser.')]
    s.complete(None, None, None, chat(*a, logprobs=True))
    # A private turn (incognito or a helper), even a long one that would otherwise take the lean engine.
    private = s.complete(None, None, 'r1', chat(('user', TOOL + '\n\nReturn KEYA')), private=True)
    assert private['orchid']['engine'] == 'native' and private['orchid']['reason'] == 'private'
    native = [entry for entry in r.log if entry[1].endswith('-native')]
    assert native[-1][0] == 'save'  # The conversation it displaced was saved first ...
    assert s.native_owner is None  # ... and the private turn never became one to save.
    assert s.db.execute('SELECT COUNT(*) FROM completions WHERE rid=?', ('r1',)).fetchone()[0] == 0
    assert s.db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0] == 0
    before = len(r.log)
    s.complete(None, None, None, chat(*a, logprobs=True))  # The next ordinary turn saves nothing private.
    assert all(entry[0] != 'save' for entry in r.log[before:])
    s.close()

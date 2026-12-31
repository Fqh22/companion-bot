"""[infra] Portable text snapshots for trusted file-backed extensions."""
from pathlib import Path
from uuid import uuid4


class TextState:
    """Export managed text only. Import into an empty store, never overwrite local changes."""

    def __init__(self, root, patterns, sanitize, refresh=None, *, on_invalid=None):
        self.root = root.resolve()
        self.patterns = patterns
        self.sanitize = sanitize
        self.refresh = refresh
        self.on_invalid = on_invalid

    def _path(self, name):
        part = Path(name)
        if (not name or "\\" in name or ":" in name or part.is_absolute()
                or part.as_posix() != name or ".." in part.parts
                or not any(len(Path(p).parts) == len(part.parts) and part.match(p) for p in self.patterns)):
            raise ValueError("invalid state entry")
        path = self.root / part
        if path.resolve() != path:
            raise ValueError("state links are not supported")
        return path

    def _files(self, *, reconcile=False):
        for pattern in self.patterns:
            for path in sorted(self.root.glob(pattern)):
                name = path.relative_to(self.root).as_posix()
                try:
                    raw = self._path(name).read_text(encoding="utf-8")
                except (OSError, ValueError) as exc:
                    if not reconcile or self.on_invalid is None:
                        raise ValueError("invalid state file") from exc
                    self.on_invalid(path)
                    continue
                yield name, raw

    def export(self):
        return {"version": 1, "files": {name: clean for name, raw in self._files()
                                        if (clean := self.sanitize(name, raw))}}

    def restore(self, snapshot):
        if snapshot.get("version") != 1:
            raise ValueError("unsupported snapshot")
        pending = {}
        for name, raw in snapshot["files"].items():
            path = self._path(name)
            clean = self.sanitize(name, raw)
            if path.exists():
                if path.read_text(encoding="utf-8") != clean:
                    raise FileExistsError(name)
            elif clean:
                pending[path] = clean
        for path, clean in pending.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(clean)
        if self.refresh:
            self.refresh()

    def reconcile(self):
        changed = False
        for name, raw in self._files(reconcile=True):
            try:
                clean = self.sanitize(name, raw)
            except ValueError:
                if self.on_invalid is None:
                    raise
                self.on_invalid(self.root / name)
                continue
            if clean == raw:
                continue
            path = self._path(name)
            if clean:
                temp = path.with_suffix("." + uuid4().hex + ".tmp")
                temp.write_text(clean, encoding="utf-8", newline="\n")
                temp.replace(path)
            else:
                path.unlink()
            changed = True
        if self.refresh and changed:
            self.refresh()

    def forget(self, record):
        if record["tier"] != "mute":
            self.reconcile()

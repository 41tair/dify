from collections.abc import Generator


class FakeStorage:
    objects: dict[str, bytes]
    scan_supported: bool

    def __init__(self, *, scan_supported: bool = True) -> None:
        self.objects = {}
        self.scan_supported = scan_supported

    def save(self, filename: str, data: bytes) -> None:
        self.objects[filename] = data

    def load_once(self, filename: str) -> bytes:
        try:
            return self.objects[filename]
        except KeyError as exc:
            raise FileNotFoundError("missing") from exc

    def load_stream(self, filename: str) -> Generator[bytes]:
        yield self.load_once(filename)

    def exists(self, filename: str) -> bool:
        return filename in self.objects

    def delete(self, filename: str) -> None:
        self.objects.pop(filename, None)

    def scan(self, path: str, files: bool = True, directories: bool = False) -> list[str]:
        del files, directories
        if not self.scan_supported:
            raise NotImplementedError("scan unsupported")
        return sorted(key for key in self.objects if key.startswith(path))

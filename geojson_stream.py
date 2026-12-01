"""Read a standard FeatureCollection with bounded per-Feature JSON decoding."""
import json


class JsonStream:
    def __init__(self, source):
        self.source, self.buffer, self.position, self.eof = source, "", 0, False
        self.decoder = json.JSONDecoder()

    def fill(self):
        chunk = self.source.read(64 * 1024)
        self.buffer += chunk
        self.eof = not chunk
        return bool(chunk)

    def peek(self):
        while True:
            while self.position < len(self.buffer) and self.buffer[self.position].isspace():
                self.position += 1
            if self.position < len(self.buffer):
                return self.buffer[self.position]
            if self.eof or not self.fill():
                return ""

    def expect(self, token):
        if self.peek() != token:
            raise ValueError(f"Expected JSON token {token}")
        self.position += 1

    def value(self):
        self.peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.position)
                if end == len(self.buffer) and not self.eof and self.fill():
                    continue
                self.buffer, self.position = self.buffer[end:], 0
                return value
            except json.JSONDecodeError:
                if self.eof or not self.fill():
                    raise


def features(path):
    with open(path, encoding="utf-8") as source:
        reader = JsonStream(source)
        reader.expect("{")
        found, found_type = False, False
        while reader.peek() != "}":
            key = reader.value()
            if not isinstance(key, str):
                raise ValueError("JSON object keys must be strings")
            reader.expect(":")
            if key == "features":
                if found:
                    raise ValueError("Duplicate features member")
                found = True
                reader.expect("[")
                while reader.peek() != "]":
                    feature = reader.value()
                    if not isinstance(feature, dict) or feature.get("type") != "Feature":
                        raise ValueError("Expected GeoJSON Feature")
                    yield feature
                    if reader.peek() == "]":
                        break
                    reader.expect(",")
                    if reader.peek() == "]":
                        raise ValueError("Trailing comma in features")
                reader.expect("]")
            else:
                value = reader.value()
                if key == "type" and value != "FeatureCollection":
                    raise ValueError("Expected FeatureCollection")
                if key == "type":
                    found_type = True
            if reader.peek() == "}":
                break
            reader.expect(",")
            if reader.peek() == "}":
                raise ValueError("Trailing comma in collection")
        reader.expect("}")
        if not found or not found_type or reader.peek():
            raise ValueError("Missing features or trailing JSON data")

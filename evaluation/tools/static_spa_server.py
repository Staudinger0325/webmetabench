#!/usr/bin/env python3
from __future__ import annotations

import argparse
import io
import json
import os
import re
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse


INCLUDE_RE = re.compile(r'<!--#include\s+virtual=["\']([^"\']+)["\']\s*-->')


class SpaHandler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _strip_template_prefix(self, request_path: str) -> str:
        for prefix in (
            "/{{BASE_PATH}}",
            "/%7B%7BBASE_PATH%7D%7D",
            "/{{.BaseURL}}",
            "/%7B%7B.BaseURL%7D%7D",
            "/%7B%7B.BASEURL%7D%7D",
        ):
            if request_path == prefix:
                return "/"
            if request_path.startswith(prefix + "/"):
                return request_path[len(prefix) :]
        return request_path

    def translate_path(self, path):
        request_path = unquote(urlparse(path).path)
        path = self._strip_template_prefix(request_path)
        translated = Path(super().translate_path(path))
        if translated.exists():
            return str(translated)
        request_path = self._strip_template_prefix(unquote(urlparse(path).path))
        if Path(request_path).suffix:
            return str(translated)
        root = Path(self.directory)
        index = root / "index.html"
        if index.exists():
            return str(index)
        return str(translated)

    def _read_html_with_includes(self, path: Path, seen: set[Path]) -> str:
        root = Path(self.directory)
        resolved = path.resolve()
        if resolved in seen:
            return ""
        seen.add(resolved)
        text = path.read_text(encoding="utf-8", errors="replace")

        def replace(match: re.Match[str]) -> str:
            include_path = match.group(1)
            if include_path.startswith("/"):
                target = root / include_path.lstrip("/")
            else:
                target = path.parent / include_path
            target = target.resolve()
            try:
                target.relative_to(root)
            except ValueError:
                return ""
            if not target.exists() or not target.is_file():
                return ""
            if target.suffix.lower() == ".html":
                return self._read_html_with_includes(target, seen)
            return target.read_text(encoding="utf-8", errors="replace")

        return INCLUDE_RE.sub(replace, text)

    def _load_api_stubs(self) -> dict:
        stubs_path = Path(self.directory) / "api_stubs.json"
        if not stubs_path.exists():
            return {}
        try:
            return json.loads(stubs_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}

    def _send_json(self, status: int, body) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_request_body(self) -> tuple[str, object | None]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return "", None
        raw = self.rfile.read(length)
        text = raw.decode("utf-8", errors="replace")
        try:
            return text, json.loads(text)
        except json.JSONDecodeError:
            return text, None

    def _json_path(self, data: object, path: str):
        current = data
        for part in path.split("."):
            if isinstance(current, list):
                try:
                    current = current[int(part)]
                except (ValueError, IndexError):
                    return None
            elif isinstance(current, dict):
                current = current.get(part)
            else:
                return None
        return current

    def _select_stub_spec(self, spec: dict, request_text: str, request_json: object | None) -> dict:
        for case in spec.get("cases", []):
            if "contains" in case and case["contains"] not in request_text:
                continue
            if "json_field" in case:
                if request_json is None:
                    continue
                if self._json_path(request_json, case["json_field"]) != case.get("equals"):
                    continue
            return case
        default = spec.get("default")
        if isinstance(default, dict):
            return default
        return spec

    def _try_api_stub(self) -> bool:
        request_path = self._strip_template_prefix(unquote(urlparse(self.path).path))
        stubs = self._load_api_stubs()
        spec = stubs.get(f"{self.command} {request_path}") or stubs.get(request_path)
        if spec is None:
            return False
        request_text = ""
        request_json = None
        if self.command in {"POST", "PUT", "PATCH", "DELETE"}:
            request_text, request_json = self._read_request_body()
        if isinstance(spec, dict) and spec.get("cases"):
            spec = self._select_stub_spec(spec, request_text, request_json)
        is_response_spec = isinstance(spec, dict) and bool(
            {"body", "cases", "default"} & set(spec.keys())
        )
        if (
            not is_response_spec
            and isinstance(spec, dict)
            and isinstance(spec.get("status"), (int, str))
        ):
            is_response_spec = True
        status = int(spec.get("status", 200)) if is_response_spec else 200
        body = spec.get("body", {}) if is_response_spec else spec
        self._send_json(status, body)
        return True

    def do_GET(self):
        if self._try_api_stub():
            return
        return super().do_GET()

    def do_POST(self):
        if self._try_api_stub():
            return
        self.send_error(501, "Unsupported method")

    def do_PUT(self):
        if self._try_api_stub():
            return
        self.send_error(501, "Unsupported method")

    def do_PATCH(self):
        if self._try_api_stub():
            return
        self.send_error(501, "Unsupported method")

    def do_DELETE(self):
        if self._try_api_stub():
            return
        self.send_error(501, "Unsupported method")

    def send_head(self):
        translated = Path(self.translate_path(self.path))
        if translated.exists() and translated.is_dir():
            index = translated / "index.html"
            if index.exists():
                translated = index
        if translated.exists() and translated.is_file() and translated.suffix.lower() == ".html":
            data = self._read_html_with_includes(translated, set()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Last-Modified", self.date_time_string(translated.stat().st_mtime))
            self.end_headers()
            return io.BytesIO(data)
        return super().send_head()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    args = parser.parse_args()

    root = Path(args.root).resolve()
    if not root.exists():
        raise SystemExit(f"static root does not exist: {root}")
    handler = partial(SpaHandler, directory=str(root))
    server = ThreadingHTTPServer((args.host, args.port), handler)
    print(f"Serving {root} at http://{args.host}:{args.port}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

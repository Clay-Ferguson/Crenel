"""protocol.py: the request the window sends and how replies are read."""

from __future__ import annotations

import json

from crenel import helper
from crenel.config import Settings
from crenel.protocol import build_request, encode_request, parse_reply
from crenel.shares import Change


def test_build_and_encode(projects):
    root, share = projects
    protected = (".git", "# off for now", ".envrc")
    settings = Settings(share_dir=share, protected=protected)
    changes = [
        Change("ABC", "read", "folder", root + "/ABC"),
        Change("\udcff", "write", "folder", "/x/\udcff"),
        Change("A.md", "read", "file", "/elsewhere/A.md"),
        Change("old", "hidden"),
    ]
    request = build_request(settings, changes, True)
    assert "root" not in request and request["share"] == share
    assert request["force"] is True and request["protected"] == [".git", ".envrc"]
    assert request["protocol"] == helper.PROTOCOL
    data = encode_request(request)
    assert data.isascii()
    assert json.loads(data)["changes"][1]["name"] == "\udcff"
    assert [c["kind"] for c in request["changes"]] == ["folder", "folder", "file", "folder"]
    assert [c["path"] for c in request["changes"]] == [
        root + "/ABC", "/x/\udcff", "/elsewhere/A.md", None
    ]
    assert json.loads(data)["changes"][1]["path"] == "/x/\udcff"


def test_results():
    payload = {"results": [
        {"name": "A", "ok": True, "busy": False, "error": "", "warning": "left"},
        {"name": "B", "ok": False, "busy": True, "error": "in use", "warning": ""},
        {"name": "C", "ok": False, "busy": False, "error": "nope", "warning": ""},
    ]}
    reply = parse_reply(0, json.dumps(payload).encode(), b"")
    assert reply.error == ""
    assert reply.busy == ["B"]
    assert [f["name"] for f in reply.failures] == ["C"]
    assert reply.warnings == ["left"]


def test_errors():
    assert "cancelled" in parse_reply(126, b"", b"").error
    assert "not authorized" in parse_reply(127, b"", b"Error executing command").error
    assert parse_reply(2, b'{"error": "bad name"}', b"").error == "bad name"
    crashed = parse_reply(1, b"", b"Traceback...\nKeyError: x")
    assert "exit code 1" in crashed.error and "KeyError" in crashed.error

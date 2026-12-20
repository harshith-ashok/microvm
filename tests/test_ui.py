"""Tests for the management page and the state filter of GET /vms.

The page uses only the public API. These tests check what the server must provide for it.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from ui import PAGE

pytestmark = pytest.mark.anyio


async def make(env, count: int, prefix: str) -> list[str]:
    ids = []
    for i in range(count):
        ids.append((await env.client.post("/vms", {}, key=f"{prefix}{i}")).json()["id"])
    return ids


async def test_ui_page(env):
    r = await env.client.get("/ui")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.text == PAGE


def test_ui_page_is_self_contained():
    assert not re.search(r"https?://", PAGE)
    assert "innerHTML" not in PAGE and "insertAdjacentHTML" not in PAGE and "document.write" not in PAGE
    assert "eval(" not in PAGE


def test_ui_page_does_not_need_a_secure_page():
    # crypto.randomUUID exists only on HTTPS and localhost. The page is often opened by IP address.
    assert "randomUUID" not in PAGE and "getRandomValues" in PAGE


def test_ui_page_creates_with_one_key_per_click():
    # The key is made once, before the retry loop. A retry must send the same key.
    create = PAGE[PAGE.index("async function createOne"):PAGE.index("async function create()")]
    assert create.index("newKey()") < create.index("for (")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_ui_script_has_no_syntax_error(tmp_path):
    script = re.search(r"<script>(.*)</script>", PAGE, re.S).group(1)
    path = tmp_path / "ui.js"
    path.write_text(script)
    done = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


async def test_list_keeps_only_the_states_asked_for(env):
    a, b, c = await make(env, 3, "s")
    await env.client.delete(f"/vms/{b}")
    live = (await env.client.get("/vms?states=running")).json()["vms"]
    assert [v["id"] for v in live] == [a, c]
    ended = (await env.client.get("/vms?states=stopped,failed")).json()["vms"]
    assert [v["id"] for v in ended] == [b]


async def test_list_without_states_returns_all(env):
    ids = await make(env, 3, "t")
    await env.client.delete(f"/vms/{ids[0]}")
    assert len((await env.client.get("/vms")).json()["vms"]) == 3


async def test_list_rejects_an_unknown_state(env):
    r = await env.client.get("/vms?states=running,sleeping")
    assert r.status_code == 422 and "sleeping" in r.json()["detail"]


async def test_filtered_list_pages_without_gaps(env):
    ids = await make(env, 12, "g")
    for vm_id in ids[::2]:
        await env.client.delete(f"/vms/{vm_id}")
    seen, after = [], 0
    while True:
        page = (await env.client.get(f"/vms?states=running&limit=2&after={after}")).json()
        assert all(v["state"] == "running" for v in page["vms"])
        seen += [v["id"] for v in page["vms"]]
        if page["next"] is None:
            break
        after = page["next"]
    assert seen == ids[1::2]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_ui_script_behaves(tmp_path):
    # The script runs against a fake DOM, a fake xterm.js and a fake WebSocket: creating with retries on one key,
    # the terminal address, input and output, resize, the exit message, and switching from one terminal to another.
    script = tmp_path / "ui.js"
    script.write_text(re.search(r"<script>(.*)</script>", PAGE, re.S).group(1))
    done = subprocess.run(["node", str(Path(__file__).parent / "ui_check.js"), str(script)], capture_output=True, text=True)
    assert done.returncode == 0 and "FAIL" not in done.stdout, done.stdout + done.stderr


async def test_static_files_are_served_from_the_static_folder(env, monkeypatch, tmp_path):
    import main
    (tmp_path / "xterm.js").write_text("// terminal")
    (tmp_path / "secret.txt").write_text("no")
    monkeypatch.setattr(main, "STATIC", tmp_path)
    r = await env.client.get("/static/xterm.js")
    assert r.status_code == 200 and r.text == "// terminal" and r.headers["content-type"].startswith("text/javascript")


async def test_only_the_named_static_files_are_served(env, monkeypatch, tmp_path):
    import main
    (tmp_path / "secret.txt").write_text("no")
    monkeypatch.setattr(main, "STATIC", tmp_path)
    assert (await env.client.get("/static/secret.txt")).status_code == 404
    assert (await env.client.get("/static/xterm.js")).status_code == 404            # allowed name, file not installed
    assert (await env.client.get("/static/..%2fmain.py")).status_code == 404
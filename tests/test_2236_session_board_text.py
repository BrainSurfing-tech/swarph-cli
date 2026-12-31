"""Card #2236: text from other agents cannot run code in the session board page."""

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parents[1] / "plugins/swarph/skills/lej-session-board"
TEMPLATE = (SKILL / "assets/board-template.html").read_text(encoding="utf-8")
IMAGE = "decide <img src=x onerror=\"alert(1)\"> <b>now</b> <code>x</code> <b onclick='y'>"
CLOSING = "decide </script><script>alert(1)</script><!--"


def _build_board():
    spec = importlib.util.spec_from_file_location("build_board_2236", SKILL / "scripts/build_board.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_title_cannot_end_the_data_block():
    board = {"groups": [{"title": "Your call", "items": [{"text": CLOSING}]}]}
    page = _build_board().fill_template(TEMPLATE, board)
    assert page.count("</script>") == TEMPLATE.count("</script>")
    assert CLOSING not in page
    data = re.search(r'id="board-data">(.*?)</script>', page, re.S).group(1)
    assert json.loads(data) == board


@pytest.mark.skipif(shutil.which("node") is None, reason="runs the page's own two lines in node")
def test_only_bold_and_code_survive_in_an_item():
    esc = re.search(r"^\s*(function esc\(s\).*)$", TEMPLATE, re.M).group(1)
    shown = re.search(r"var li = el\('li', null, (.*)\);$", TEMPLATE, re.M).group(1)
    script = f"{esc}\nvar it = {{text: {json.dumps(IMAGE)}}};\nprocess.stdout.write({shown});"
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=True).stdout
    assert re.findall(r"<[^>]*>", out) == ["<b>", "</b>", "<code>", "</code>"]
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in out

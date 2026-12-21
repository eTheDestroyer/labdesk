"""Running-config peek: hover a router, see its latest running-config next to the hover card."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from labdesk_app.facts import ConfigFacts, Fact, NodeFacts  # noqa: E402
from labdesk_app.ui.config_peek import ConfigPeekModel, status_line  # noqa: E402

CONFIG = "\n".join(["!", "version 15.9", "hostname R1", "!"] +
                   [f"interface GigabitEthernet0/{i}\n ip address 10.0.{i}.1 255.255.255.0\n!" for i in range(40)] +
                   ["end", ""])


@pytest.fixture(scope="module")
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_status_line_says_age_and_reading():
    assert status_line(ConfigPeekModel("k", "R1 running-config", CONFIG, 12.0, "fresh")) == "read 12 s ago"
    assert status_line(ConfigPeekModel("k", "t", CONFIG, 300.0, "reading")) == "read 5 min ago · reading latest…"
    assert status_line(ConfigPeekModel("k", "t", None, None, "reading")) == "reading…"
    assert status_line(ConfigPeekModel("k", "t", None, None, "unavailable")) == "router not read yet"


def test_want_config_asks_for_a_read_only_when_the_copy_is_old():
    from test_telemetry_engine import FakeClient
    from labdesk_app.telemetry import TelemetryEngine, _Sched
    t = [1000.0]
    eng = TelemetryEngine(FakeClient(), now=lambda: t[0], autostart=False)
    assert eng.want_config("cml:r1") == "unavailable"                 # not being read at all
    s = eng.sched["cml:r1"] = _Sched()
    assert eng.want_config("cml:r1") == "unavailable"                 # not learned yet
    s.learned, s.config_wanted, s.next_config = True, False, t[0] + 600
    nf = eng.facts["cml:r1"] = NodeFacts("cml:r1", "R1")
    nf.config = Fact(ConfigFacts(CONFIG), t[0] - 5)
    assert eng.want_config("cml:r1") == "fresh" and not s.config_wanted   # recent copy: no extra read
    t[0] += 120
    assert eng.want_config("cml:r1") == "reading"
    assert s.config_wanted and s.next_config <= t[0]                  # the scheduler reads it next
    eng.shutdown()


def test_peek_scrolls_clamps_and_sits_beside_the_card(app):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QWidget
    from labdesk_app.ui.config_peek import ConfigPeek
    from labdesk_app.ui.hovercard import HoverCard
    from labdesk_app.ui.hovercard_model import CardModel
    canvas = QWidget()
    canvas.resize(1400, 800)
    canvas.show()
    card = HoverCard(canvas)
    card.show_card(CardModel("cml:r1", "R1", "IOSv · CML", "cisco", "CML: Booted", "up", "up"), None, QPoint(200, 100))
    peek = ConfigPeek(canvas)
    peek.set_model(ConfigPeekModel("cml:r1", "R1 running-config", CONFIG, 8.0, "fresh"))
    peek.show_beside(card)
    assert peek.isVisible() and peek.geometry().left() > card.geometry().left()   # right of the card
    body = peek.geometry().adjusted(peek.SH, peek.SH, -peek.SH, -peek.SH)    # the card, without its shadow
    assert body.top() >= 0 and body.bottom() <= canvas.height()
    n = len(peek.lines)
    assert n == len([x for x in CONFIG.split("\n") if x.strip() not in ("", "!")]) and peek.top == 0
    assert "!" not in peek.lines                                      # the separators are left out
    peek.scroll_lines(10_000)
    assert peek.top == n - peek.visible_lines()                       # last page, never past the end
    peek.scroll_lines(-10_000)
    assert peek.top == 0
    peek.scroll_lines(5)
    peek.set_model(ConfigPeekModel("cml:r1", "R1 running-config", CONFIG + "\n", 0.0, "fresh"))
    assert peek.top == 5                                              # a newer copy keeps the place
    peek.set_model(ConfigPeekModel("cml:r2", "R2 running-config", CONFIG, 0.0, "fresh"))
    assert peek.top == 0                                              # another router starts at the top
    peek.grab()
    # a card near the right edge: the peek goes to its left
    card.show_card(CardModel("cml:r1", "R1", "", "cisco", "CML: Booted", "up", "up"), None, QPoint(1300, 100))
    peek.show_beside(card)
    assert peek.geometry().right() < card.geometry().right()
    peek.dismiss()
    assert not peek.isVisible() and peek.model is None
    canvas.deleteLater()


def test_compact_drops_only_the_separators():
    from labdesk_app.ui.config_peek import compact
    assert compact(["!", "! Last configuration change at 11:01", "", "hostname R5", " !", "interface Lo0",
                    " ip address 5.5.5.5 255.255.255.255", "!"]) == \
        ["! Last configuration change at 11:01", "hostname R5", "interface Lo0", " ip address 5.5.5.5 255.255.255.255"]


def test_sent_block_sits_on_top_of_the_config(app):
    from labdesk_app.sent_log import Sent
    from labdesk_app.ui.config_peek import SENT_MAX, ConfigPeek, sent_rows
    from PySide6.QtWidgets import QWidget
    t = 1_000_000.0
    last = Sent("Template Loopback apply", ["interface Loopback0", " ip address 5.5.5.5 255.255.255.255"], t,
                "done", "configured, saved")
    rows = sent_rows(last, now=t + 60)
    assert rows[0][0] == "sent_head" and "Template Loopback apply" in rows[0][1] and rows[0][1].endswith("went in")
    assert [r[1] for r in rows if r[0] == "sent"] == last.lines and rows[-1] == ("gap", "")
    failed = sent_rows(Sent("Template P2P apply", ["x"] * (SENT_MAX + 3), t, "failed", "% Invalid input"), now=t)
    assert failed[0][1].endswith("failed") and ("sent_err", "% Invalid input") in failed
    assert failed[-2] == ("sent_more", "… 3 more lines")
    reset = sent_rows(Sent("Factory reset", [], t, "done", "config erased, login kept"), now=t)
    assert ("sent_more", "config erased, login kept") in reset
    assert sent_rows(None) == []
    canvas = QWidget()
    canvas.resize(900, 700)
    peek = ConfigPeek(canvas)
    peek.set_model(ConfigPeekModel("cml:r5", "R5 running-config", CONFIG, 8.0, "fresh", last))
    assert peek.kinds[0] == "sent_head" and peek.lines[1] == "interface Loopback0"
    assert peek.kinds.count("cfg") == peek.n_cfg and peek.lines[peek.kinds.index("cfg")] == "version 15.9"
    peek.resize(520, 500)
    peek.grab()                                                       # paints the block without errors
    canvas.deleteLater()


@pytest.mark.parametrize("width,anchor_x", [(850, 640), (850, 150), (1400, 700), (700, 500)])
def test_peek_never_covers_the_card(app, width, anchor_x):
    """The screenshot case: an 850 px canvas, the card near the middle - card and peek side by side."""
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QWidget
    from labdesk_app.ui.config_peek import ConfigPeek
    from labdesk_app.ui.hovercard import HoverCard
    from labdesk_app.ui.hovercard_model import CardModel
    canvas = QWidget()
    canvas.resize(width, 760)
    canvas.show()
    card = HoverCard(canvas)
    card.show_card(CardModel("cml:r5", "R5", "IOSv · CML", "cisco", "CML: Booted", "up", "up"), None,
                   QPoint(anchor_x, 300))
    peek = ConfigPeek(canvas)
    peek.set_model(ConfigPeekModel("cml:r5", "R5 running-config", CONFIG, 8.0, "fresh"))
    peek.show_beside(card)
    c = card.geometry().adjusted(card.SH, card.SH, -card.SH, -card.SH)
    k = peek.geometry().adjusted(peek.SH, peek.SH, -peek.SH, -peek.SH)
    assert not c.intersects(k)                                        # next to each other, never on top
    assert k.width() >= ConfigPeek.MIN_W and k.left() >= 0 and k.right() <= width
    assert c.left() >= 0 and c.right() <= width
    canvas.deleteLater()

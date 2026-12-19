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
    assert n == len(CONFIG.strip().split("\n")) and peek.top == 0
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

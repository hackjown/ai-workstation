"""v4.0.3: engine chat went blank while a reply ran (content scrolled above the visible area)."""
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]

def test_engine_chat_not_lazy():
    ev = (ROOT / "apps/ios/Sources/EngineView.swift").read_text()
    body = ev[ev.index("var body: some View {\n        ScrollViewReader"):]
    first = body[:body.index("reportsScrollMetrics")]
    assert "LazyVStack" not in first and "VStack(alignment: .leading, spacing: 12)" in first

def test_bottom_pin_recovers_when_nothing_visible():
    hv = (ROOT / "apps/ios/Sources/HomeV2.swift").read_text()
    m = hv[hv.index("func metrics(_ mm: ScrollMetrics"):]
    m = m[:m.index("func composer(")]
    assert "mm.endY < min(bottom * 0.3, 160)" in m and "pinned = true" in m
    assert "timeIntervalSince(lastFix) > 1.0 { fixes = 0 }" in m

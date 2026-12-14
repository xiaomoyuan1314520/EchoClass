"""本机模式守卫测试：手机局域网同屏已下线，工作台只在本机提供服务。

保留窄窗口自适应三页签（纯 CSS 布局，电脑窗口拉窄时使用）。
"""
from __future__ import annotations

import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.settings import Endpoint, Settings  # noqa: E402
from app.store import LessonStore  # noqa: E402
from app.web import create_app  # noqa: E402


def test_lan_info_route_is_gone() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = LessonStore(Path(tmp) / "local.db")
        settings = Settings(
            profile="mixed",
            llm=Endpoint("https://unit.invalid/v1", "unit-llm", "k", None),
            asr=Endpoint("http://unit.invalid/v1", "unit-asr", "EMPTY", None),
        )
        app = create_app(settings, store_path=store._path)
        paths = {getattr(route, "path", "") for route in app.routes}
        assert "/api/lan-info" not in paths, "手机同屏接口已下线，不应再注册 /api/lan-info"


def test_frontend_has_no_phone_sync_but_keeps_narrow_layout() -> None:
    web_dir = ROOT / "web"
    html = (web_dir / "index.html").read_text(encoding="utf-8")
    js = (web_dir / "app.js").read_text(encoding="utf-8")
    for marker in ("phoneModal", "btnPhoneSync", "manifest.json"):
        assert marker not in html, f"index.html 仍残留手机同屏标记: {marker}"
    assert "/api/lan-info" not in js, "app.js 仍在请求已下线的 /api/lan-info"
    assert 'id="mobileTabBar"' in html, "窄窗口三页签布局应保留"
    assert 'id="btnStartSystem"' in html, "工作台应保留系统内录按钮"
    assert 'id="btnSuggestGlossary"' in html, "工作台应保留按课名生成术语按钮"
    assert 'id="wavFileInput"' not in html, "已移除前端导入 WAV 试跑入口"
    assert "getDisplayMedia" in js, "app.js 应支持浏览器系统内录"
    assert not (web_dir / "manifest.json").exists()


def test_launchers_bind_loopback_only() -> None:
    assert not (ROOT / "scripts" / "net_utils.py").exists()
    for name in ("desktop_app.py", "run_server.py"):
        text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "0.0.0.0" not in text, f"{name} 不应再绑定全部网卡"
        assert "--lan" not in text and "--https" not in text, f"{name} 仍残留局域网参数"


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    failures = 0
    for name, fn in tests:
        try:
            fn()
        except Exception:  # noqa: BLE001
            failures += 1
            print(f"FAIL {name}")
            traceback.print_exc()
        else:
            print(f"ok   {name}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

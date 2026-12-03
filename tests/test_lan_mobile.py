"""局域网协同、二维码接口、自签 HTTPS 证书与移动端 PWA 资源测试。"""
from __future__ import annotations

import json
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
for _p in (str(ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import net_utils  # noqa: E402
from app.settings import Endpoint, Settings  # noqa: E402
from app.store import LessonStore  # noqa: E402
from app.web import create_app  # noqa: E402


def _route_map(app) -> dict[tuple[str, str], object]:
    mapping: dict[tuple[str, str], object] = {}
    for route in app.routes:
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        endpoint = getattr(route, "endpoint", None)
        if methods and path and endpoint:
            for method in methods:
                mapping[(method, path)] = endpoint
    return mapping


def test_net_utils_lan_info_and_self_signed_cert() -> None:
    local_only = net_utils.build_lan_info("127.0.0.1", 8080, https=False)
    assert local_only["lan_enabled"] is False
    assert local_only["primary_url"] == "http://127.0.0.1:8080/"

    lan = net_utils.build_lan_info("0.0.0.0", 8080, https=False)
    assert lan["lan_enabled"] is True
    assert lan["primary_url"].startswith("http://")
    assert len(lan["urls"]) >= 1

    specific = net_utils.build_lan_info("192.168.12.34", 9000, https=True)
    assert specific["lan_enabled"] is True
    assert specific["https"] is True
    assert specific["primary_url"] == "https://192.168.12.34:9000/"

    ips = net_utils.detect_lan_ips()
    for ip in ips:
        assert not ip.startswith("127."), f"detect_lan_ips 不应返回回环地址: {ip}"
        assert not ip.startswith("198.18."), f"detect_lan_ips 不应返回代理 TUN 地址: {ip}"

    sample_ipconfig = """
Unknown adapter Meta:
   IPv4 Address. . . . . . . . . . . : 198.18.0.1
Ethernet adapter VMware Network Adapter VMnet1:
   IPv4 Address. . . . . . . . . . . : 192.168.17.1
Wireless LAN adapter WLAN:
   IPv4 Address. . . . . . . . . . . : 10.152.40.182
Ethernet adapter vEthernet (WSL):
   IPv4 Address. . . . . . . . . . . : 172.22.96.1
"""
    parsed = net_utils.parse_windows_ipconfig(sample_ipconfig)
    assert parsed == ["10.152.40.182"], f"期望仅选中真实物理 WLAN IP，实际 {parsed}"

    with tempfile.TemporaryDirectory() as tmp:
        cert_dir = Path(tmp) / "certs"
        cert1, key1 = net_utils.ensure_self_signed_cert(cert_dir, ips=["192.168.1.50"])
        assert cert1.exists() and key1.exists()
        assert "BEGIN CERTIFICATE" in cert1.read_text(encoding="utf-8")
        assert "BEGIN RSA PRIVATE KEY" in key1.read_text(encoding="utf-8")
        # 第二次调用直接复用已有证书
        cert2, key2 = net_utils.ensure_self_signed_cert(cert_dir)
        assert cert1 == cert2 and key1 == key2


def test_api_lan_info_returns_qr_svg_and_rejects_unlisted_url() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = LessonStore(Path(tmp) / "lan.db")
        settings = Settings(
            profile="mixed",
            llm=Endpoint("https://unit.invalid/v1", "unit-llm", "k", None),
            asr=Endpoint("http://127.0.0.1:8000/v1", "paraformer-zh", "EMPTY", None),
        )
        injected = {
            "lan_enabled": True,
            "https": False,
            "port": 8080,
            "primary_url": "http://192.168.10.2:8080/",
            "urls": ["http://192.168.10.2:8080/", "http://10.0.0.5:8080/"],
        }
        app = create_app(settings, store_path=store._path, lan_info=injected)
        routes = _route_map(app)

        res1 = routes[("GET", "/api/lan-info")]()
        assert res1["lan_enabled"] is True
        assert res1["selected_url"] == "http://192.168.10.2:8080/"
        assert "<svg" in res1["qr_svg"]

        res2 = routes[("GET", "/api/lan-info")](url="http://10.0.0.5:8080/")
        assert res2["selected_url"] == "http://10.0.0.5:8080/"
        assert "<svg" in res2["qr_svg"]

        res_evil = routes[("GET", "/api/lan-info")](url="https://evil.example/phish")
        assert res_evil["selected_url"] == "http://192.168.10.2:8080/", "未在白名单内的 URL 不得回填进二维码"


def test_pwa_assets_and_mobile_markup_exist() -> None:
    web_dir = ROOT / "web"
    manifest = json.loads((web_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["display"] == "standalone"
    assert manifest["icons"][0]["src"] == "/icon.svg"
    assert (web_dir / "icon.svg").exists()

    html = (web_dir / "index.html").read_text(encoding="utf-8")
    for marker in ('href="/manifest.json"', 'id="mobileTabBar"', 'id="phoneModal"', 'id="btnPhoneSync"'):
        assert marker in html, f"index.html 缺少移动端/PWA 标记: {marker}"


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
